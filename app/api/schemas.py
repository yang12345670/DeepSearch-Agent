# -*- coding: utf-8 -*-
"""Pydantic schemas for API routes."""

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, Field

from app.contracts.collaboration import CollaborationMetadata
from app.contracts.execution import ExecutionPlan


class ChatRequest(BaseModel):
    """POST /chat request body."""

    query: str = Field(..., description="User query text.")
    client_request_id: Optional[str] = Field(default=None, min_length=1, max_length=128,
        pattern=r'^[A-Za-z0-9_-]+$', description="Reuse this ID when retrying durable task admission.")
    session_id: Optional[str] = Field(
        default=None,
        description="Session id for short-term memory isolation.",
    )
    user_id: Optional[str] = Field(
        default=None,
        description="User id for long-term memory isolation.",
    )
    use_rag: bool = Field(
        default=True,
        description="Allow knowledge-base retrieval; auto mode decides when to use it. False denies retrieval, not financial data tools.",
    )
    mode: Literal["auto", "orchestrator", "react"] = Field(
        default="auto",
        description=(
            "'auto' classifies intent, then plans single-skill, team, document QA or chat execution. "
            "'orchestrator' is the explicit document-QA compatibility mode (chat if RAG is off); "
            "'react' explicitly selects the dynamic tool loop. Explicit modes bypass intent/team planning."
        ),
    )


class ArtifactItem(BaseModel):
    """A file produced by a workflow or legacy tool call."""

    type: str = Field(..., description="Artifact type, e.g. 'pdf'.")
    file_path: str = Field(..., description="Server-side file path.")
    size_bytes: Optional[int] = None
    download_url: Optional[str] = Field(default=None, description="Safe relative download URL.")


class ToolCallSummary(BaseModel):
    """Compact view of one workflow or ReAct tool invocation."""

    name: str
    arguments: dict = Field(default_factory=dict)
    error: Optional[str] = None


class CitationItem(BaseModel):
    """One citation linking [n] in the answer to its source document."""

    id: int = Field(..., description="Citation number (matches [n] in answer).")
    source: str = Field(..., description="Source document filename.")
    text: str = Field(..., description="Evidence text snippet (truncated).")


class RoutingMetadata(BaseModel):
    """Current single-choice routing metadata."""

    route: str = Field(min_length=1, max_length=100)
    source: Literal['jev', 'disabled'] = 'jev'
    probabilities: dict[str, float] = Field(default_factory=dict)
    top_probability: Optional[float] = None
    reason_code: str = ''


class LegacyRoutingMetadata(BaseModel):
    """Public routing result, without classifier prompts or provider credentials."""

    status: Literal["skill", "general", "clarify"]
    skill_id: Optional[str] = None
    source: Literal["jev", "llm_fallback", "disabled", "memory"]
    probabilities: dict[str, float] = Field(default_factory=dict)
    top_probability: Optional[float] = None
    applicability: Optional[float] = None
    reason_code: str = ""
    question: str = ""
    fallback_used: bool = False
    execution_mode: Optional[Literal['single', 'team']] = None
    execution_probabilities: dict[str, float] = Field(default_factory=dict)
    execution_top_probability: Optional[float] = None


class AcceptanceCheck(BaseModel):
    """One public requirement check; original evidence stays internal."""

    id: str
    label: str
    status: Literal["passed", "failed", "unverified"]
    reason: str = ""
    repairable: bool = False
    required: bool = True


class AcceptanceRepair(BaseModel):
    attempt: int = Field(ge=1)
    targets: List[str] = Field(default_factory=list)
    status: str


class AcceptanceReport(BaseModel):
    """Requirement coverage, separate from independent factual verification."""

    status: Literal["complete", "partial", "blocked", "clarify"]
    checks: List[AcceptanceCheck] = Field(default_factory=list)
    completed: List[str] = Field(default_factory=list)
    gaps: List[AcceptanceCheck] = Field(default_factory=list)
    repair_attempts: int = Field(default=0, ge=0)
    repairs: List[AcceptanceRepair] = Field(default_factory=list)


class ChatResponse(BaseModel):
    """POST /chat response body."""

    run_id: Optional[str] = Field(default=None, description="Harness run identifier.")

    answer: str = Field(
        ...,
        description="Clean user-facing answer.",
    )
    debug_trace: Optional[str] = Field(
        default=None,
        description="Deprecated compatibility field; public responses always return null. Use execution and tool_calls.",
    )
    evidence_used: List[str] = Field(
        default_factory=list,
        description="Evidence snippets cited in the answer.",
    )
    citations: List[CitationItem] = Field(
        default_factory=list,
        description="Source-linked citations for [n] references in the answer.",
    )
    mode: Literal["auto", "orchestrator", "react"] = Field(default="auto", description="Requested dispatch mode.")
    intent: Optional[RoutingMetadata | LegacyRoutingMetadata] = Field(default=None, description="Selected route and scores; null for explicit modes. Historical classifications remain readable.")
    execution: Optional[ExecutionPlan] = Field(default=None, description="Chosen execution plan, independent of intent and completion status.")
    routing: Optional[RoutingMetadata | LegacyRoutingMetadata] = Field(default=None, description="Compatibility alias of intent; never rewritten by team execution.")
    workflow_status: Optional[Literal["complete", "partial", "blocked", "clarify"]] = None
    acceptance: Optional[AcceptanceReport] = None
    collaboration: Optional[CollaborationMetadata] = None
    parameters: Optional[dict] = None
    artifacts: List[ArtifactItem] = Field(
        default_factory=list,
        description="Files produced by tools (e.g. generated PDFs).",
    )
    tool_calls: List[ToolCallSummary] = Field(
        default_factory=list,
        description="Compact tool-call trace (empty for general chat).",
    )


class UploadResponse(BaseModel):
    """POST /knowledge/upload response body."""

    success: bool
    message: str
    files_saved: List[str] = Field(default_factory=list)
    chunks_indexed: int = 0


class SessionInfo(BaseModel):
    """One chat session."""

    session_id: str
    title: str = "New Chat"
    created_at: str = ""
    last_active: str = ""
    preview: str = ""


class SessionListResponse(BaseModel):
    """GET /chat/sessions response."""

    sessions: List[SessionInfo] = Field(default_factory=list)


class ChatHistoryResponse(BaseModel):
    """GET /chat/history/{session_id} response."""

    session_id: str
    messages: List[dict] = Field(default_factory=list)


class KnowledgeFile(BaseModel):
    """One file in the knowledge base listing."""

    filename: str
    size: int
    modified: str


class KnowledgeListResponse(BaseModel):
    """GET /knowledge/list response body."""

    files: List[KnowledgeFile] = Field(default_factory=list)
    total: int = 0
