"""Read-only evidence retrieval with no Agent, chat or memory lifecycle."""

from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from app.config import settings
from app.runtime.retrieval.chunker import DocumentChunk
from app.runtime.retrieval.filtering import filter_retrieved_docs
from app.runtime.retrieval.index_lock import index_key, index_lock

if TYPE_CHECKING:
    from app.runtime.retrieval.knowledge_base import KnowledgeBase


class RetrievalService:
    """Retrieve ranked candidates or return filtered evidence for a tool call."""

    def __init__(self, knowledge_base: KnowledgeBase | None = None, config=settings) -> None:
        self.knowledge_base = knowledge_base
        self.config = config

    def retrieve(self, query: str) -> list[tuple[DocumentChunk, float]]:
        """Return raw ranked candidates so Agent can apply its refinement policy."""
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        if self.knowledge_base is None:
            return []
        return self.knowledge_base.retrieve(query)

    def search(self, query: str) -> dict:
        """Return source evidence only; answer synthesis belongs to Agent."""
        filtered = filter_retrieved_docs(
            self.retrieve(query),
            score_threshold=self.config.rag_score_threshold,
            max_docs=self.config.rag_max_docs,
            score_gap_ratio=self.config.rag_score_gap_ratio,
        )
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
                    "snippet": item["text"][:self.config.citation_excerpt_chars].strip(),
                }
                for item in evidence
            ],
            "evidence": evidence,
            "evidence_count": len(evidence),
        }


# Each cached corpus holds its own vectors and text. Cap resident corpora.
_CACHE_SIZE = 16
_services: OrderedDict[tuple[Path, Path], RetrievalService] = OrderedDict()
_cache_lock = Lock()


def get_retrieval_service(config=settings) -> RetrievalService:
    """Lazily load this workspace's index without creating chat or memory state."""
    key = index_key(config)
    with index_lock(config):
        with _cache_lock:
            cached = _services.get(key)
            if cached is not None and cached.config == config:
                _services.move_to_end(key)
                return cached

        from app.runtime.retrieval.knowledge_base import KnowledgeBase

        service = RetrievalService(KnowledgeBase.from_persisted_index(config=config), config=config)
        with _cache_lock:
            _services[key] = service
            if len(_services) > _CACHE_SIZE:
                _services.popitem(last=False)
        return service


def reset_retrieval_service(config=settings) -> None:
    """Discard this workspace's cache entry after publishing its new index."""
    with index_lock(config), _cache_lock:
        _services.pop(index_key(config), None)
