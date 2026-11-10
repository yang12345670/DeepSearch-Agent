"""Parse the existing answer protocol."""
import re
import logging
from typing import List, Tuple
logger = logging.getLogger(__name__)

_RE_TRACE = re.compile(
    r"\[DEBUG_TRACE_START\]\s*\n?(.*?)\n?\s*\[DEBUG_TRACE_END\]",
    re.DOTALL,
)
_RE_ANSWER = re.compile(
    r"\[FINAL_ANSWER\]\s*\n?(.*?)\n?\s*\[/FINAL_ANSWER\]",
    re.DOTALL,
)
_RE_EVIDENCE = re.compile(
    r"\[EVIDENCE_USED\]\s*\n?(.*?)\n?\s*\[/EVIDENCE_USED\]",
    re.DOTALL,
)


_PARSE_FALLBACK = "系统已生成中间步骤，但最终答案解析失败。"


def parse_llm_response(raw: str) -> Tuple[str, str, List[str]]:
    """Extract (debug_trace, final_answer, evidence_used) from LLM output.

    Guarantees:
      - final_answer is NEVER empty.  Three-tier fallback:
        1. [FINAL_ANSWER] tag content
        2. Raw text after stripping trace/evidence blocks
        3. Hard-coded sentinel: "系统已生成中间步骤，但最终答案解析失败。"
    """
    logger.debug("parse_llm_response raw input (%d chars):\n%s", len(raw), raw)

    trace_match = _RE_TRACE.search(raw)
    answer_match = _RE_ANSWER.search(raw)
    evidence_match = _RE_EVIDENCE.search(raw)

    # --- debug_trace ---
    debug_trace = trace_match.group(1).strip() if trace_match else ""

    # --- final_answer: 3-tier fallback ---
    if answer_match:
        final_answer = answer_match.group(1).strip()
    else:
        # Tier 2: strip known blocks, use remaining text
        cleaned = raw
        for pattern in (_RE_TRACE, _RE_EVIDENCE):
            cleaned = pattern.sub("", cleaned)
        final_answer = cleaned.strip()

    if not final_answer:
        # Tier 3: guaranteed non-empty sentinel
        final_answer = _PARSE_FALLBACK
        logger.warning(
            "FINAL_ANSWER empty after parsing. debug_trace present=%s. "
            "Raw output (%d chars): %.200s",
            bool(debug_trace), len(raw), raw,
        )

    # --- evidence_used ---
    if evidence_match:
        evidence_used = [
            line.lstrip("- ").strip()
            for line in evidence_match.group(1).strip().splitlines()
            if line.strip() and line.strip() != "-"
        ]
    else:
        evidence_used = []

    logger.debug(
        "parse_llm_response result: trace=%d chars, answer=%d chars, evidence=%d items",
        len(debug_trace), len(final_answer), len(evidence_used),
    )
    return debug_trace, final_answer, evidence_used
