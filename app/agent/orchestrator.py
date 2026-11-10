# -*- coding: utf-8 -*-
"""Agent Orchestrator — three-stage multi-agent coordination.

  Stage 1: Planner Agent   → classify mode + rewrite queries
  Stage 2: RAG Agent       → stateless retrieval + generation (with verify + refine)
  Stage 3: Summarizer      → merge sub-answers (only for parallel/sequential)

Orchestrator = dispatcher. It does not understand questions, retrieve docs,
or generate answers. It only reads Planner output, calls RAG Agent, and
collects results.

Flow by mode:
  single:     1 query  → RAG Agent → done
  parallel:   N queries → each RAG Agent independently → Summarizer → done
  sequential: N queries → RAG Agent chained (prior answer injected) → Summarizer → done
"""

from __future__ import annotations

import logging
import re
from typing import Dict, List

from app.contracts.evidence import RAGResult, Citation
from app.contracts import RunControlError
from app.agent.planner import Planner

from app.config import settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Summarizer prompt
# ---------------------------------------------------------------------------

_CHAT_ONLY_SYSTEM_PROMPT = settings.chat_only_system_prompt


_SUMMARIZER_SYSTEM_PROMPT = settings.summarizer_system_prompt


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

class AgentOrchestrator:
    """Dispatcher: Planner → RAG Agent → Summarizer."""

    def __init__(self, llm, rag_agent) -> None:
        self.llm = llm
        self.planner = Planner(llm_client=llm)
        self.rag_agent = rag_agent

    def run(self, query: str, *, long_term_context: str = "",
            short_term_context: str = "", use_rag: bool = True) -> RAGResult:
        """Plan and generate a result. Harness owns all session/memory persistence."""
        if not use_rag:
            return self._run_chat_only(query, long_term_context, short_term_context)
        plan = self.planner.make_plan(query)
        queries = plan.get("rewritten_queries") or [query]
        mode = plan.get("mode", "single")
        if mode == "single" or len(queries) <= 1:
            result = self.rag_agent.run(queries[0], long_term_memory=long_term_context,
                                        short_term_memory=short_term_context)
            result.validation["requirements"] = [query, *([queries[0]] if queries[0] != query else [])]
            return result
        if mode == "sequential":
            return self._execute_sequential(query, queries, long_term_context, short_term_context)
        return self._execute_parallel(query, queries, long_term_context, short_term_context)

    # ------------------------------------------------------------------
    # Chat-only: no retrieval, just LLM with memory
    # ------------------------------------------------------------------

    def _run_chat_only(
        self,
        query: str,
        long_term_context: str,
        short_term_context: str,
    ) -> RAGResult:
        parts: List[str] = []
        if long_term_context.strip():
            parts.append("## 长期记忆\n" + long_term_context.strip())
        if short_term_context.strip():
            parts.append("## 对话历史\n" + short_term_context.strip())
        parts.append("## 用户问题\n" + query.strip())
        user_message = "\n\n".join(parts)

        try:
            answer = self.llm.generate_with_context(
                system_prompt=settings.chat_only_system_prompt,
                user_message=user_message,
            ).strip()
        except RunControlError:
            raise
        except Exception as e:
            logger.error("Chat-only generation failed: %s", e)
            answer = "抱歉，我现在没法回答这个问题，请稍后再试。"

        return RAGResult(
            answer=answer,
            debug_trace="chat-only mode (RAG disabled)",
            evidence_used=[],
            citations=[],
        )

    # ------------------------------------------------------------------
    # Parallel: each sub-question → independent RAG Agent call
    # ------------------------------------------------------------------

    def _execute_parallel(
        self,
        original_query: str,
        rewritten_queries: List[str],
        long_term_context: str,
        short_term_context: str,
    ) -> RAGResult:
        sub_answers: List[str] = []
        all_citations: List[Citation] = []
        all_evidence: List[str] = []
        validations: List[dict] = []

        for i, rq in enumerate(rewritten_queries):
            logger.info("Parallel [%d/%d]: %s", i + 1, len(rewritten_queries), rq)
            sub_result = self.rag_agent.run(
                rq,
                long_term_memory=long_term_context if i == 0 else "",
                short_term_memory=short_term_context if i == 0 else "",
            )
            validation = dict(sub_result.validation)
            validation["requirements"] = [rq]
            validations.append(validation)
            sub_answers.append(sub_result.answer)
            all_citations.extend(sub_result.citations)
            all_evidence.extend(sub_result.evidence_used)

        final_answer, debug_trace = self._summarize(
            original_query, rewritten_queries, sub_answers,
        )
        return RAGResult(
            answer=final_answer,
            debug_trace=debug_trace,
            evidence_used=all_evidence,
            citations=self._dedup_citations(all_citations),
            validation=self._merge_validation(original_query, rewritten_queries, validations),
        )

    # ------------------------------------------------------------------
    # Sequential: chained RAG Agent calls, prior answer → next query
    # ------------------------------------------------------------------

    def _execute_sequential(
        self,
        original_query: str,
        rewritten_queries: List[str],
        long_term_context: str,
        short_term_context: str,
    ) -> RAGResult:
        sub_answers: List[str] = []
        all_citations: List[Citation] = []
        all_evidence: List[str] = []
        validations: List[dict] = []
        chain_context = ""
        used_chunks: set = set()  # accumulate chunk IDs across steps

        for i, rq in enumerate(rewritten_queries):
            if chain_context:
                augmented_query = f"{rq}\n\n[前序推理结果]\n{chain_context}"
            else:
                augmented_query = rq

            logger.info(
                "Sequential [%d/%d]: %s (chain=%d chars, exclude=%d chunks)",
                i + 1, len(rewritten_queries), rq, len(chain_context), len(used_chunks),
            )

            sub_result = self.rag_agent.run(
                augmented_query,
                long_term_memory=long_term_context if i == 0 else "",
                short_term_memory=short_term_context if i == 0 else "",
                exclude_chunk_ids=used_chunks if used_chunks else None,
            )
            validation = dict(sub_result.validation)
            validation["requirements"] = [rq]
            validations.append(validation)
            sub_answers.append(sub_result.answer)
            all_citations.extend(sub_result.citations)
            all_evidence.extend(sub_result.evidence_used)

            # Accumulate used chunks so next step skips them
            used_chunks.update(sub_result.used_chunk_ids)
            chain_context += f"\n步骤{i+1} ({rq}): {sub_result.answer}"

        final_answer, debug_trace = self._summarize(
            original_query, rewritten_queries, sub_answers,
        )
        return RAGResult(
            answer=final_answer,
            debug_trace=debug_trace,
            evidence_used=all_evidence,
            citations=self._dedup_citations(all_citations),
            validation=self._merge_validation(original_query, rewritten_queries, validations),
        )

    # ------------------------------------------------------------------
    # Summarizer
    # ------------------------------------------------------------------

    def _summarize(
        self,
        original_query: str,
        sub_questions: List[str],
        sub_answers: List[str],
    ) -> tuple[str, str]:
        if len(sub_answers) == 1:
            return sub_answers[0], ""

        parts = [f"原始问题：{original_query}\n"]
        for i, (sq, sa) in enumerate(zip(sub_questions, sub_answers)):
            parts.append(f"子问题{i+1}：{sq}\n回答{i+1}：{sa}\n")

        user_message = "\n".join(parts)

        try:
            raw = self.llm.generate_with_context(
                system_prompt=settings.summarizer_system_prompt,
                user_message=user_message,
            )
            m = re.search(
                r"\[FINAL_ANSWER\]\s*\n?(.*?)\n?\s*\[/FINAL_ANSWER\]", raw, re.DOTALL,
            )
            answer = m.group(1).strip() if m else raw.strip()

            debug_trace = (
                f"Orchestrator: {len(sub_questions)} sub-questions, summarized\n"
                + "\n".join(f"  sub_q{i+1}: {sq}" for i, sq in enumerate(sub_questions))
            )
            return answer, debug_trace

        except RunControlError:
            raise
        except Exception as e:
            logger.error("Summarizer failed: %s, concatenating sub-answers", e)
            combined = "\n\n".join(
                f"**{sq}**\n{sa}" for sq, sa in zip(sub_questions, sub_answers)
            )
            return combined, f"Summarizer error: {e}"

    @staticmethod
    def _merge_validation(original_query, queries, validations):
        checks, evidence = [], []
        for index, validation in enumerate(validations):
            for check in validation.get("checks", []):
                checks.append({**check, "id": f"sub{index + 1}.{check['id']}", "requirement": queries[index]})
            evidence.extend(validation.get("evidence", []))
        return {"kind": "rag", "requirements": [original_query, *queries],
                "checks": checks, "evidence": evidence}

    @staticmethod
    def _dedup_citations(citations: List[Citation]) -> List[Citation]:
        seen = set()
        deduped: List[Citation] = []
        for c in citations:
            key = (c.source, c.text)
            if key not in seen:
                seen.add(key)
                deduped.append(Citation(id=len(deduped) + 1, source=c.source, text=c.text))
        return deduped
