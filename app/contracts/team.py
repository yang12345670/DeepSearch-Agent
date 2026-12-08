"""Validated business decisions; identities and execution authority stay in Harness."""
from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

Role = Literal['finance', 'documents', 'risk']


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, hide_input_in_errors=True)


class Assignment(Strict):
    agent: Role
    skill_id: str = Field(min_length=1, max_length=100)
    objective: str = Field(min_length=1, max_length=2000)


class TeamPlan(Strict):
    strategy: Literal['single', 'team']
    reason: str = Field(max_length=500, description=(
        'Brief user-facing description of the work assigned to each member, in the user\'s language. '
        'The route is already selected. Do not reselect it or claim the research has been verified.'))
    response_mode: Literal['default', 'chat', 'rag'] = Field(default='default', description=(
        'For a single general request, chat answers without document retrieval; rag uses document QA. '
        'Use default for an existing Skill or a team. This does not grant retrieval permission.'))
    inherit_scope: bool = False
    tasks: list[Assignment] = Field(max_length=3)

    @model_validator(mode='after')
    def check_members(self):
        if self.strategy == 'single' and self.tasks:
            raise ValueError('Single execution cannot create members')
        roles = [task.agent for task in self.tasks]
        if self.strategy == 'team' and (len(roles) < 2 or len(roles) != len(set(roles))):
            raise ValueError('A team requires two or three distinct specialists')
        return self


class PeerQuestion(Strict):
    recipient: Role
    question: str = Field(min_length=1, max_length=1800)
    evidence_ids: list[str] = Field(max_length=24)


class PeerReview(Strict):
    assessment: str = Field(min_length=1, max_length=6000)
    evidence_ids: list[str] = Field(max_length=40)
    requests: list[PeerQuestion] = Field(max_length=1)
    limitations: list[str] = Field(max_length=8)


class FollowupDecision(Strict):
    action: Literal['answer', 'run_skill']
    skill_id: str = Field(max_length=100)
    query: str = Field(max_length=2000)


class PeerAnswer(Strict):
    answer: str = Field(min_length=1, max_length=6000)
    evidence_ids: list[str] = Field(max_length=40)
    limitations: list[str] = Field(max_length=8)


ROLE_SKILLS = {
    'finance': frozenset({'sec-annual-financial-analysis', 'peer-company-comparison',
                         'cash-flow-quality', 'earnings-change-explanation', 'debt-liquidity-review'}),
    'documents': frozenset({'company-business-overview', 'financial-disclosure-analysis', 'company-risk-review',
                           'filing-change-comparison', 'company-event-timeline'}),
    'risk': frozenset({'company-risk-review', 'filing-change-comparison', 'debt-liquidity-review',
                      'financial-disclosure-analysis'}),
}

ROLE_SKILL_CONSTRAINTS = {
    'risk': {'financial-disclosure-analysis': (
        'Only for a complete current goal explicitly assessing risk, uncertainty or misinterpretation '
        'in financial-statement notes, accounting policies or financial-performance discussion in MD&A. '
        'Business, operational, supply-chain, competitive and regulatory risk uses company-risk-review, '
        'including when sourced from filings, Risk Factors or MD&A. Ordinary note explanation belongs '
        'to documents. A source section, role label or negated risk caveat does not authorize this capability.')},
}
