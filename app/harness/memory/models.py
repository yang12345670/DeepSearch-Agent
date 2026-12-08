"""Typed Wiki facts; these are data, never instructions or tool permissions."""
from __future__ import annotations
import time
import uuid
from typing import Any, Literal
from pydantic import BaseModel, Field, ConfigDict, model_validator

CATEGORIES = ('preferences', 'background', 'interests', 'projects', 'research', 'experience')
SCOPES = ('global', 'financial_analysis', 'company_research', 'concept_explanation')
Status = Literal['candidate', 'active', 'disputed', 'inactive', 'superseded', 'deleted']
Origin = Literal['user_edit', 'explicit_user', 'inferred', 'tool_evidence', 'legacy']

def identity(): return str(uuid.uuid4())

class MemoryObservation(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    id: str
    session_id: str | None = None
    message_id: int | None = None
    run_id: str | None = None
    task_id: str
    kind: Literal['user', 'tool', 'archive']
    quote: str
    source_start: int | None = None
    source_end: int | None = None
    observed_at: float
    support: bool = True
    verified: bool = False
    # Trusted archive outcome provenance; None preserves pre-acceptance records.
    task_acceptance: Literal['complete', 'unverified'] | None = None

class MemoryItem(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    id: str = Field(default_factory=identity)
    user_id: str
    category: Literal['preferences', 'background', 'interests', 'projects', 'research', 'experience']
    scope: Literal['global', 'financial_analysis', 'company_research', 'concept_explanation'] = 'global'
    subject_id: str = 'general'
    key: str
    value: Any = None
    content: str = ''
    title: str = ''
    status: Status = 'candidate'
    origin: Origin = 'inferred'
    revision: str = Field(default_factory=identity)
    user_locked: bool = False
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)
    observed_at: float = Field(default_factory=time.time)
    valid_from: float | None = None
    valid_to: float | None = None
    evidence: list[MemoryObservation] = Field(default_factory=list)
    links: list[str] = Field(default_factory=list)
    metadata: dict = Field(default_factory=dict)
    page_id: str = ''

    @model_validator(mode='after')
    def validate_fact(self):
        if not all(isinstance(x, str) and x.strip() for x in (self.id,self.user_id,self.key,self.subject_id,self.revision)):
            raise ValueError('Fact identifiers must be nonempty')
        ids = [x.id for x in self.evidence]
        if len(ids) != len(set(ids)): raise ValueError('Duplicate evidence identity')
        if self.valid_from is not None and self.valid_to is not None and self.valid_to < self.valid_from:
            raise ValueError('Invalid validity interval')
        if self.category == 'preferences' and self.status != 'deleted':
            choices={'response_language':('zh','en'),'detail_level':('concise','detailed'),'output_format':('table','narrative')}
            if self.key == 'reporting_years': valid=type(self.value) is int and 1 <= self.value <= 10
            elif self.key == 'research_focus': valid=isinstance(self.value,str) and self.value == self.value.strip() and 0 < len(self.value) <= 200
            else: valid=self.key in choices and self.value in choices[self.key]
            if not valid: raise ValueError('Invalid typed preference')
        return self

class MemoryPatch(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    op: Literal['create','revise','supersede','no_change'] = 'create'
    item_id: str | None = None
    category: str | None = None
    scope: str | None = None
    subject_id: str | None = None
    key: str | None = None
    value: Any = None
    content: str | None = None
    title: str | None = None
    status: Status | None = None
    origin: Origin | None = None
    evidence: list[MemoryObservation] = Field(default_factory=list)
    links: list[str] | None = None
    metadata: dict = Field(default_factory=dict)
    policy_epochs: dict[str,Any] | None = None
    valid_from: float | None = None
    valid_to: float | None = None

class WikiPage(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    page_id: str
    title: str
    page_revision: int = Field(default=1,ge=1)
    facts: list[MemoryItem] = Field(default_factory=list)
    links: list[str] = Field(default_factory=list)
    automatic_links: list[str] = Field(default_factory=list)
    @model_validator(mode='after')
    def unique_facts(self):
        if len({x.id for x in self.facts}) != len(self.facts): raise ValueError('Duplicate fact ID')
        if not set(self.automatic_links).issubset(self.links): raise ValueError('Automatic links must be visible page links')
        if any(x.page_id != self.page_id for x in self.facts): raise ValueError('Fact/page mismatch')
        return self

class ApplyResult(BaseModel):
    page_id: str
    page_revision: int
    content_hash: str
    fact_ids: list[str]
    revisions: dict[str,str]
    index_status: str = 'pending'
    applied: bool = True
