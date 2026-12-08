"""Public execution selection, separate from intent and observed run status."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from app.contracts.team import Assignment, ROLE_SKILLS


class ExecutionPlan(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True, hide_input_in_errors=True)

    strategy: Literal['single_skill', 'team', 'rag', 'chat', 'archive', 'clarify', 'react']
    source: Literal['policy', 'planner', 'explicit', 'jev', 'llm_fallback']
    reason_code: str = Field(min_length=1, max_length=100, pattern=r'^[a-z][a-z0-9_]*$')
    decision_summary: str = Field(default='', max_length=500, description=(
        'Brief explanation of the accepted execution choice; not an execution outcome or proof of necessity.'))
    skill_id: str | None = Field(default=None, min_length=1, max_length=100)
    tasks: list[Assignment] = Field(default_factory=list, max_length=3)
    fallback_reason: str | None = Field(default=None, min_length=1, max_length=100,
                                        pattern=r'^[a-z][a-z0-9_]*$')

    @model_serializer(mode='wrap')
    def serialize_plan(self, handler):
        value = handler(self)
        # Historical results and SSE frames have no explanation field. Keep
        # their representation stable instead of inventing an empty summary.
        if not self.decision_summary:
            value.pop('decision_summary', None)
        return value

    @model_validator(mode='after')
    def check_strategy(self):
        if (self.strategy == 'single_skill') != (self.skill_id is not None):
            raise ValueError('Only single_skill execution requires a skill_id')
        if self.strategy != 'team':
            if self.tasks:
                raise ValueError('Only team execution can assign specialists')
            return self
        roles = [task.agent for task in self.tasks]
        if len(roles) < 2 or len(roles) != len(set(roles)):
            raise ValueError('A team requires two or three distinct specialists')
        if any(task.skill_id not in ROLE_SKILLS[task.agent] for task in self.tasks):
            raise ValueError('A team assignment must use a role-allowed Skill')
        return self
