"""Read-only evidence retrieval with no Agent, chat or memory lifecycle."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from app.config import settings
from app.runtime.retrieval.chunker import DocumentChunk
from app.runtime.retrieval.filtering import filter_retrieved_docs

if TYPE_CHECKING:
    from app.runtime.retrieval.knowledge_base import KnowledgeBase


class RetrievalService:
    """Retrieve ranked candidates or return filtered evidence for a tool call."""

    def __init__(self, knowledge_base: KnowledgeBase | None = None) -> None:
        self.knowledge_base = knowledge_base

    def retrieve(self, query: str) -> list[tuple[DocumentChunk, float]]:
        """Return raw ranked candidates so Agent can apply its refinement policy."""
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        if self.knowledge_base is None:
            return []
        return self.knowledge_base.retrieve(query)

    def search(self, query: str) -> dict:
        """Return source evidence only; answer synthesis belongs to Agent."""
        filtered = filter_retrieved_docs(self.retrieve(query))
        evidence = [
            {
                "id": index,
                "chunk_id": chunk.chunk_id,
                "source": chunk.metadata.get("source", "unknown"),
                "text": chunk.text,
                "score": float(score),
            }
            for index, (chunk, score) in enumerate(filtered, 1)
        ]
        return {
            "citations": [
                {
                    "id": item["id"],
                    "source": item["source"],
                    "snippet": item["text"][:settings.citation_excerpt_chars].strip(),
                }
                for item in evidence
            ],
            "evidence": evidence,
            "evidence_count": len(evidence),
        }


_retrieval_service: RetrievalService | None = None
_service_lock = threading.Lock()


def get_retrieval_service() -> RetrievalService:
    """Lazily load the active index without creating chat or memory state."""
    global _retrieval_service
    with _service_lock:
        if _retrieval_service is None:
            from app.runtime.retrieval.knowledge_base import KnowledgeBase

            _retrieval_service = RetrievalService(KnowledgeBase.from_persisted_index())
        return _retrieval_service


def reset_retrieval_service() -> None:
    """Discard the cached index after ingestion; existing requests keep theirs."""
    global _retrieval_service
    with _service_lock:
        _retrieval_service = None
