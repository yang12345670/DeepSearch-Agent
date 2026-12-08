"""Deterministic baseline selection and a separate general chat/document selector."""
from __future__ import annotations

from copy import deepcopy
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.agent.intent_router import is_archive_request
from app.agent.skills import load_skill_catalog
from app.config import settings
from app.contracts import RunControlError
from app.contracts.execution import ExecutionPlan


def baseline_execution(request, decision=None, *, config=settings) -> ExecutionPlan:
    if request.mode == 'react':
        return ExecutionPlan(strategy='react', source='explicit', reason_code='explicit_react')
    if request.mode == 'orchestrator':
        return ExecutionPlan(strategy='rag' if request.use_rag else 'chat', source='explicit',
                             reason_code='explicit_orchestrator')
    route = getattr(decision, 'route', 'general')
    if route in load_skill_catalog(config):
        return ExecutionPlan(strategy='single_skill', source='jev', reason_code='jev_single', skill_id=route)
    if route != 'general':
        raise ValueError('Route requires its selected executor')
    if is_archive_request(request.query):
        return ExecutionPlan(strategy='archive', source='policy', reason_code='archive_lookup')
    return ExecutionPlan(strategy='rag' if request.use_rag else 'chat', source='policy',
                         reason_code='general_rag' if request.use_rag else 'general_chat')


class ResponseChoice(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, hide_input_in_errors=True)
    response_mode: Literal['chat', 'rag']


def select_response_mode(request, baseline, mode):
    """A semantic choice may refine general answers, never downgrade a Skill."""
    if request.mode != 'auto' or baseline.strategy not in {'rag', 'chat'} or mode == 'default':
        return baseline
    if mode == 'rag' and not request.use_rag:
        return ExecutionPlan(strategy='clarify', source='planner', reason_code='retrieval_not_allowed')
    return ExecutionPlan(strategy=mode, source='planner',
                         reason_code='general_direct' if mode == 'chat' else 'general_documents')


def plan_general_response(request, context, baseline, model, config):
    """Select chat or retrieval for non-skill requests, without team planning."""
    if request.mode != 'auto' or baseline.strategy not in {'rag', 'chat'}:
        return baseline
    history = context.task_history if context.task_history is not None else (
        [] if context.scope_expired else context.history)
    payload = {'query': request.query, 'recent_history': history[-2:],
               'retrieval_allowed': request.use_rag, 'baseline_execution': baseline.model_dump(mode='json')}
    try:
        raw = model.generate_json(system_prompt=config.retrieval_routing_prompt,
                                  user_message=json.dumps(payload, ensure_ascii=False),
                                  schema=ResponseChoice.model_json_schema())
        choice = ResponseChoice.model_validate(raw)
        return select_response_mode(request, baseline, choice.response_mode)
    except RunControlError:
        raise
    except Exception:
        # Failure cannot convert a potentially source-dependent question into
        # an ungrounded direct answer. Retain the permitted retrieval baseline.
        return baseline.model_copy(update={'fallback_reason': 'response_planning_unavailable'})


def attach_execution(result, decision, plan):
    """Keep public provenance consistent for both Harness and direct callers."""
    result.intent = decision.to_dict() if decision is not None else None
    result.routing = result.intent
    result.execution = plan.model_dump(mode='json')
    if plan.strategy == 'single_skill':
        result.task_scope = ({'skill_id': plan.skill_id, 'parameters': deepcopy(result.parameters)}
                             if result.workflow_status in {'complete', 'partial'} and result.parameters else None)
    return result
