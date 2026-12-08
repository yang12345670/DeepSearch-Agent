"""Allowlisted collaboration metadata shared by HTTP and chat history."""

from __future__ import annotations

import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.contracts.team import Role

EvidenceId = Annotated[str, Field(min_length=1, max_length=256)]
CitationId = Annotated[int, Field(ge=1)]
Limitation = Annotated[str, Field(max_length=500)]
_CHAT_METADATA = re.compile(r"<!--CHAT_METADATA:([\s\S]*?)-->")


class _PublicMetadata(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, hide_input_in_errors=True)


class CollaborationAgent(_PublicMetadata):
    id: Role
    objective: str = Field(max_length=2000)
    status: Literal["pending", "running", "completed", "failed", "cancelled"]
    calls: int = Field(ge=0)


class CollaborationExchange(_PublicMetadata):
    id: str = Field(min_length=1, max_length=256)
    sender: Role
    recipient: Role
    question: str = Field(max_length=1800)
    answer: str = Field(max_length=6000)
    evidence_ids: list[EvidenceId] = Field(max_length=64)
    citation_ids: list[CitationId] = Field(default_factory=list, max_length=40)
    status: Literal["answered", "unanswered"]


class CollaborationRevision(_PublicMetadata):
    agent: Role
    before: str = Field(max_length=6000)
    after: str = Field(max_length=6000)
    evidence_ids: list[EvidenceId] = Field(max_length=64)
    citation_ids: list[CitationId] = Field(default_factory=list, max_length=40)


class CollaborationMetadata(_PublicMetadata):
    status: Literal["complete", "partial", "blocked", "cancelled", "failed"]
    agents: list[CollaborationAgent] = Field(max_length=3)
    exchanges: list[CollaborationExchange] = Field(max_length=9)
    revisions: list[CollaborationRevision] = Field(max_length=9)
    rounds: int = Field(ge=0, le=3)
    limits: list[Limitation] = Field(max_length=32)


def strip_collaboration_metadata(content: str) -> str:
    """Remove the collaboration panel from archived answer text."""
    matches = list(_CHAT_METADATA.finditer(content))
    if not matches or content[matches[-1].end():].strip():
        return content
    match = matches[-1]
    try:
        metadata = json.loads(match.group(1))
    except ValueError:
        return content
    if not isinstance(metadata, dict) or "collaboration" not in metadata:
        return content
    del metadata["collaboration"]
    payload = json.dumps(metadata, ensure_ascii=False).replace("-->", "--\\u003e")
    return content[:match.start()] + f"<!--CHAT_METADATA:{payload}-->" + content[match.end():]
