from __future__ import annotations
from dataclasses import dataclass, field
from typing import List

@dataclass
class Citation:
    """One citation linking an answer reference [n] to its source."""
    id: int
    source: str
    text: str


@dataclass
class RAGResult:
    """Structured answer returned by the RAG agent and orchestrator.

    Fields:
        answer:        Clean user-facing text (from FINAL_ANSWER block).
        debug_trace:   Internal reasoning steps (from DEBUG_TRACE block).
        evidence_used: Cited evidence list (from EVIDENCE_USED block).
        citations:     Source-linked citation list for the frontend.
        used_chunk_ids: chunk IDs used in this result (for sequential dedup).
    """
    answer: str
    debug_trace: str = ""
    evidence_used: List[str] = field(default_factory=list)
    citations: List[Citation] = field(default_factory=list)
    used_chunk_ids: List[str] = field(default_factory=list)



    validation: dict = field(default_factory=dict)
