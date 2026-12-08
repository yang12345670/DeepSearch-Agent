"""Compatibility entry for document QA; actual team orchestration is separate.

One query uses the shared rag tool, compulsory evidence processing and one
source-grounded answer. Business routing belongs to Jev; only TeamSession
plans specialist collaboration. There is no second document planner loop.
"""
from __future__ import annotations

from app.agent.response_parser import parse_llm_response
from app.config import settings
from app.contracts.evidence import RAGResult


class DocumentQAOrchestrator:
    """Retain the explicit API mode without a duplicate planning pipeline."""

    def __init__(self, llm, rag_agent, *, config=settings) -> None:
        self.llm, self.rag_agent, self.config = llm, rag_agent, config

    def run(self, query: str, *, long_term_context: str = "",
            short_term_context: str = "", use_rag: bool = True) -> RAGResult:
        if use_rag:
            return self.rag_agent.run(query, long_term_memory=long_term_context,
                                      short_term_memory=short_term_context)
        parts = []
        if long_term_context.strip():
            parts.append("## 长期记忆\n" + long_term_context.strip())
        if short_term_context.strip():
            parts.append("## 对话历史\n" + short_term_context.strip())
        parts.append("## 用户问题\n" + query.strip())
        raw = self.llm.generate_with_context(system_prompt=self.config.chat_only_system_prompt,
                                             user_message="\n\n".join(parts))
        debug_trace, answer, _ = parse_llm_response(raw)
        return RAGResult(answer=answer, debug_trace=debug_trace,
                         validation={"kind": "chat", "requirements": [query], "checks": []})


# API/import compatibility: this is document QA, not the specialist coordinator.
AgentOrchestrator = DocumentQAOrchestrator
