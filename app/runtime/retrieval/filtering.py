"""Pure relevance filtering shared by retrieval consumers."""

from __future__ import annotations

from typing import List, Optional, Tuple

from app.config import settings
from app.runtime.retrieval.chunker import DocumentChunk


def filter_retrieved_docs(
    candidates: List[Tuple[DocumentChunk, float]],
    *,
    score_threshold: Optional[float] = None,
    max_docs: Optional[int] = None,
    score_gap_ratio: Optional[float] = None,
) -> List[Tuple[DocumentChunk, float]]:
    """Filter retrieved docs by relevance score and cap count.

    Args:
        candidates: (chunk, score) pairs from knowledge_base.retrieve().
        score_threshold: minimum reranker score to keep a doc.
        max_docs: maximum number of docs to retain.
        score_gap_ratio: drop docs scoring below top_score * this ratio.

    Returns:
        Filtered list sorted by descending score.
    """
    score_threshold = settings.rag_score_threshold if score_threshold is None else score_threshold
    max_docs = settings.rag_max_docs if max_docs is None else max_docs
    score_gap_ratio = settings.rag_score_gap_ratio if score_gap_ratio is None else score_gap_ratio
    filtered = [
        (chunk, score)
        for chunk, score in candidates
        if score >= score_threshold and chunk.text.strip()
    ]
    filtered.sort(key=lambda x: x[1], reverse=True)
    if filtered:
        top_score = filtered[0][1]
        filtered = [
            (chunk, score) for chunk, score in filtered
            if score >= top_score * score_gap_ratio
        ]
    return filtered[:max_docs]
