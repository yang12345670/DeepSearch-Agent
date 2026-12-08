"""Knowledge base: maintains chunks + metadata and orchestrates RAG search.

Loads chunks and embeddings from the persisted knowledge index.
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Tuple

import logging

from app.config import settings
from app.runtime.retrieval.bm25_retriever import BM25Retriever
from app.runtime.retrieval.chunker import DocumentChunk
from app.runtime.retrieval.dense_retriever import DenseRetriever
from app.runtime.retrieval.hybrid_retriever import HybridRetriever
from app.runtime.retrieval.index_store import load_chunks_json
from app.runtime.retrieval.reranker import CrossEncoderReranker

logger = logging.getLogger(__name__)


class KnowledgeBase:
    """Hybrid retrieval and reranking over the active knowledge corpus."""

    def __init__(
        self,
        *,
        chunks: List[DocumentChunk],
        embedding_model_name: str,
        embedding_backend: Optional[str] = None,
        embedding_dim: Optional[int] = None,
        faiss_index_path: Optional[str] = None,
        config=settings,
    ) -> None:
        # Maintain chunk list and metadata
        self.chunks: List[DocumentChunk] = list(chunks)
        self.config = config

        self.bm25 = BM25Retriever(self.chunks)
        self.dense = DenseRetriever(
            self.chunks,
            model_name=embedding_model_name,
            embedding_dim=embedding_dim,
            embedding_backend=embedding_backend,
            faiss_index_path=faiss_index_path or config.faiss_index_path,
        )
        self.hybrid = HybridRetriever(
            self.bm25,
            self.dense,
            alpha=config.hybrid_alpha,
        )
        self.reranker = CrossEncoderReranker(config.reranker_model_name)

    @classmethod
    def from_persisted_index(cls, config=settings) -> Optional["KnowledgeBase"]:
        """Load chunks + FAISS index built by ingest."""
        cpath = Path(config.chunks_json_path)
        fpath = Path(config.faiss_index_path)
        if not cpath.is_file() or not fpath.is_file():
            return None
        chunks, meta = load_chunks_json(str(cpath))
        if not chunks:
            return None
        model_name = str(meta.get("embedding_model") or config.embedding_model_name)
        backend = meta.get("embedding_backend")
        dim = int(meta.get("embedding_dim") or config.embedding_dim)
        return cls(
            chunks=chunks,
            embedding_model_name=model_name,
            embedding_backend=backend,
            embedding_dim=dim,
            faiss_index_path=str(fpath),
            config=config,
        )

    def retrieve(
        self,
        query: str,
        *,
        top_k_bm25: Optional[int] = None,
        top_k_dense: Optional[int] = None,
        top_k_fusion: Optional[int] = None,
        top_n: Optional[int] = None,
    ) -> List[Tuple[DocumentChunk, float]]:
        """Return reranked chunk candidates with scores."""
        actual_bm25_k = self.config.hybrid_top_k_bm25 if top_k_bm25 is None else top_k_bm25
        actual_dense_k = self.config.hybrid_top_k_dense if top_k_dense is None else top_k_dense
        actual_fusion_k = self.config.hybrid_fusion_top_k if top_k_fusion is None else top_k_fusion
        actual_top_n = self.config.rag_top_k if top_n is None else top_n

        hybrid_candidates = self.hybrid.search(
            query,
            top_k_bm25=actual_bm25_k,
            top_k_dense=actual_dense_k,
            top_k=actual_fusion_k,
        )
        reranked = self.reranker.rerank(
            query,
            hybrid_candidates,
            top_n=actual_top_n,
        )

        reranker_active = self.reranker._model is not None
        logger.info(
            "\n===== RERANKER + FINAL SELECT =====\n"
            "Query: %s\n"
            "Hybrid input to reranker: %d chunks\n"
            "Reranker model: %s  (active=%s)\n"
            "Reranker top_n: %d\n"
            "After reranker: %d chunks\n%s\n"
            "===================================",
            query,
            len(hybrid_candidates),
            self.reranker.model_name, reranker_active,
            actual_top_n,
            len(reranked),
            "\n".join(
                "  [Reranked] %s  score=%.4f  text=%.60s" % (
                    c.chunk_id, s, c.text[:60]
                ) for c, s in reranked
            ) if reranked else "  (none)",
        )

        return reranked
