"""Build bounded model context; evidence remains owned by the workflow."""
from __future__ import annotations
import logging
from dataclasses import dataclass
from typing import List, Optional
from app.config import settings
from app.harness.budgets import ContextBudgetPolicy
logger = logging.getLogger(__name__)

_tokenizer = None
_tokenizer_attempted = False


def _get_tokenizer():
    """Lazy-load tiktoken encoder. Fallback to char-based estimation."""
    global _tokenizer, _tokenizer_attempted
    if _tokenizer_attempted:
        return _tokenizer
    _tokenizer_attempted = True
    try:
        import tiktoken
        _tokenizer = tiktoken.encoding_for_model(settings.tokenizer_model_name)
        logger.info("Token counter: using tiktoken for %s", settings.tokenizer_model_name)
    except Exception:
        _tokenizer = None
        logger.info("Token counter: tiktoken unavailable, using configured character estimation")
    return _tokenizer


def count_tokens(text: str) -> int:
    """Count tokens in text. Uses tiktoken if available, else configured character estimation."""
    if not text:
        return 0
    enc = _get_tokenizer()
    if enc is not None:
        return len(enc.encode(text, disallowed_special=()))
    # UTF-8 bytes upper-bound byte-level tokens, including Chinese and emoji.
    # Conservative fallback prevents under-budgeting when the tokenizer is absent.
    return len(text.encode("utf-8"))


# ---------------------------------------------------------------------------
# Structured result
# ---------------------------------------------------------------------------

@dataclass
class TokenBudget:
    """Token budget allocation for context assembly."""
    total: int
    system_prompt: int
    user_question: int
    evidence: int
    history: int
    memory: int


def compute_token_budget(
    query: str,
    *,
    output_reserve: Optional[int] = None,
) -> TokenBudget:
    """Compute token budget allocation based on model context window.

    Priority order: P0 system > P1 query > P2 evidence > P3 history > P4 memory
    """
    policy_reserve = ContextBudgetPolicy(settings).output_reserve(structured=False)
    output_reserve = max(policy_reserve, output_reserve or 0)
    context_window = settings.context_window_tokens
    system_tokens = count_tokens(settings.rag_system_prompt)
    query_tokens = (count_tokens(query) + count_tokens(settings.rag_answer_instructions)
                    + settings.token_query_overhead)

    # Available budget after fixed allocations + output reserve
    available = context_window - output_reserve - system_tokens - query_tokens
    available = max(0, available)

    # Distribute remaining budget by configured ratios
    evidence_budget = int(available * settings.token_budget_evidence_ratio)
    history_budget = int(available * settings.token_budget_history_ratio)
    memory_budget = available - evidence_budget - history_budget  # remainder to memory

    return TokenBudget(
        total=context_window,
        system_prompt=system_tokens,
        user_question=query_tokens,
        evidence=evidence_budget,
        history=history_budget,
        memory=memory_budget,
    )


# ---------------------------------------------------------------------------
# Budget-aware section builders
# ---------------------------------------------------------------------------

def _truncate_evidence_by_budget(
    evidence_texts: List[str],
    budget_tokens: int,
) -> List[str]:
    """Fill evidence into budget, prioritizing higher-ranked (earlier) items.

    Strategy:
      - Top-1 always gets full text
      - Subsequent items added in full if budget allows
      - If an item doesn't fit in full, keep first + last paragraph (head-tail)
      - If even head-tail doesn't fit, skip
    """
    if not evidence_texts or budget_tokens <= 0:
        return []

    result: List[str] = []
    used = 0
    header_overhead = settings.token_evidence_header_overhead

    for i, text in enumerate(evidence_texts):
        item_tokens = count_tokens(text) + header_overhead

        if used + item_tokens <= budget_tokens:
            # Fits in full
            result.append(text)
            used += item_tokens
        else:
            remaining = budget_tokens - used
            if remaining < settings.token_min_evidence_tokens:
                break  # Not enough space for meaningful content

            # Head-tail truncation: keep first and last paragraph
            paragraphs = [p.strip() for p in text.split("\n") if p.strip()]
            if len(paragraphs) >= 3:
                head = paragraphs[0]
                tail = paragraphs[-1]
                compressed = head + "\n...\n" + tail
            else:
                # Single paragraph: character-level truncation
                # Estimate chars from remaining tokens
                char_limit = int(remaining * settings.token_estimate_chars_per_token)
                compressed = text[:char_limit] + "..."

            comp_tokens = count_tokens(compressed) + header_overhead
            if used + comp_tokens <= budget_tokens:
                result.append(compressed)
                used += comp_tokens
            # else: skip this evidence entirely

    logger.info(
        "Evidence budget: %d tokens, used %d tokens, kept %d/%d items",
        budget_tokens, used, len(result), len(evidence_texts),
    )
    return result


def _truncate_history_by_budget(history_text: str, budget_tokens: int) -> str:
    """Harness already compacted history; never silently summarize it a second time."""
    if count_tokens(history_text) > budget_tokens:
        from app.harness.memory.compaction import ContextOverflowError
        raise ContextOverflowError("对话历史超过 RAG 上下文预算，请调整模型窗口或记忆预算；历史未删除。")
    return history_text


def _truncate_memory_by_budget(
    memory_text: str,
    budget_tokens: int,
) -> str:
    """Truncate long-term memory to fit budget.

    Strategy: memory items are already ranked by recall score,
    so just truncate from the end.
    """
    if not memory_text.strip() or budget_tokens <= 0:
        return ""

    if count_tokens(memory_text) <= budget_tokens:
        return memory_text

    # Split by memory items (lines starting with "- ")
    lines = memory_text.strip().split("\n")
    result_lines: List[str] = []
    used = 0

    for line in lines:
        line_tokens = count_tokens(line) + 1  # +1 for newline
        if used + line_tokens <= budget_tokens:
            result_lines.append(line)
            used += line_tokens
        else:
            break

    return "\n".join(result_lines)


# ---------------------------------------------------------------------------
# Evidence filtering
# ---------------------------------------------------------------------------

def build_final_context(
    *,
    query: str,
    evidence_texts: List[str],
    long_term_memory: str = "",
    short_term_memory: str = "",
) -> str:
    """Assemble the user message for the LLM with token budget management.

    Each section is compressed to fit within its allocated budget.
    Priority: evidence > history > memory.
    """
    budget = compute_token_budget(query)
    logger.info(
        "Token budget: total=%d, system=%d, query=%d, evidence=%d, history=%d, memory=%d",
        budget.total, budget.system_prompt, budget.user_question,
        budget.evidence, budget.history, budget.memory,
    )

    sections: List[str] = []

    # P4: Long-term memory (lowest priority)
    if long_term_memory.strip():
        compressed_memory = _truncate_memory_by_budget(long_term_memory.strip(), budget.memory)
        if compressed_memory:
            sections.append("## 长期记忆\n" + compressed_memory)

    # P3: Conversation history
    if short_term_memory.strip():
        compressed_history = _truncate_history_by_budget(short_term_memory.strip(), budget.history)
        if compressed_history:
            sections.append("## 对话历史\n" + compressed_history)

    # P2: Evidence (highest variable-priority)
    if evidence_texts:
        compressed_evidence = _truncate_evidence_by_budget(evidence_texts, budget.evidence)
        if compressed_evidence:
            evidence_block = "\n\n".join(
                "[证据" + str(i + 1) + "] " + text.strip()
                for i, text in enumerate(compressed_evidence)
            )
            sections.append("## 参考证据\n" + evidence_block)
        else:
            sections.append("## 参考证据\n无相关证据")
    else:
        sections.append("## 参考证据\n无相关证据")

    # P1: User question (fixed)
    sections.append("## 用户问题\n" + query.strip())

    sections.append(settings.rag_answer_instructions)

    final_context = "\n\n".join(sections)

    # Log actual usage
    actual_tokens = count_tokens(final_context)
    logger.info(
        "Context assembled: %d tokens (budget available: %d)",
        actual_tokens, budget.evidence + budget.history + budget.memory,
    )

    return final_context


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------
