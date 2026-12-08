"""One Jev Choice selects an execution entry; no threshold or model fallback."""
from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field
from typing import Literal

from app.agent.skills import load_skill_catalog
from app.config import settings
from app.contracts import ModelProviderError, RunControlError


@dataclass(frozen=True)
class RoutingDecision:
    route: str
    source: Literal['jev', 'disabled'] = 'jev'
    probabilities: dict[str, float] = field(default_factory=dict)
    top_probability: float | None = None
    reason_code: str = ''

    def to_dict(self) -> dict:
        return asdict(self)


def is_archive_request(query: str) -> bool:
    """The general executor can read archives without rerunning financial tools."""
    return bool(re.search(settings.memory_archive_query_pattern, query, re.I))


class IntentRouter:
    """Select the highest-scoring allowed route in one provider request."""

    def __init__(self, *, classifier, history_builder, config=settings) -> None:
        self.classifier = classifier
        self.history_builder = history_builder
        self.config = config
        self.catalog = load_skill_catalog(config) if config.intent_router_enabled else {}
        if set(self.catalog) & {'team', 'general'}:
            raise ValueError('Skill IDs cannot shadow built-in execution routes')

    def route(self, query: str, history: list[dict] | None = None) -> RoutingDecision:
        if not self.config.intent_router_enabled:
            return RoutingDecision('general', 'disabled', reason_code='router_disabled')
        if not self.config.typesafe_api_key.strip():
            raise ModelProviderError('configuration')
        definitions = {skill.name: skill.description for skill in self.catalog.values()}
        candidates = {**definitions,
                      'team': self.config.intent_team_definition,
                      'general': self.config.intent_general_definition}
        payload = {
            'model': self.config.typesafe_model,
            'state': {
                'query': query,
                'history': self.history_builder(
                    history, max_messages=self.config.intent_history_messages,
                    max_chars=self.config.intent_history_chars),
                'skill_definitions': definitions,
            },
            'questions': {'route': {
                'type': 'choice',
                'instructions': self.config.intent_route_instructions.splitlines(),
                'criteria': candidates,
            }},
        }
        try:
            response = self.classifier.classify(payload)
        except (RunControlError, ModelProviderError):
            raise
        except Exception:
            # Failure is reported, never converted into a different execution path.
            raise ModelProviderError('unavailable') from None
        try:
            choice, probabilities = self._validate_jev(response, set(candidates))
        except (ValueError, TypeError, KeyError):
            raise ModelProviderError('invalid_response') from None
        return RoutingDecision(choice, probabilities=probabilities,
                               top_probability=probabilities[choice], reason_code='jev_highest_probability')

    @staticmethod
    def _probability(value) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError('Probability must be numeric')
        value = float(value)
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError('Probability must be finite and in [0, 1]')
        return value

    def _validate_jev(self, payload: dict, candidates: set[str]) -> tuple[str, dict[str, float]]:
        if not isinstance(payload, dict) or not isinstance(payload.get('answers'), dict):
            raise ValueError('Missing Jev answers')
        answer = payload['answers'].get('route')
        if not isinstance(answer, dict) or answer.get('type') != 'choice':
            raise ValueError('Missing route Choice')
        raw = answer.get('probabilities')
        if not isinstance(raw, dict) or set(raw) != candidates:
            raise ValueError('Route probabilities must match the execution allowlist')
        probabilities = {key: self._probability(value) for key, value in raw.items()}
        if not math.isclose(sum(probabilities.values()), 1.0, rel_tol=0, abs_tol=.001):
            raise ValueError('Choice probabilities must sum to one')
        choice = answer.get('choice')
        if not isinstance(choice, str) or choice not in probabilities:
            raise ValueError('Unknown route')
        if probabilities[choice] != max(probabilities.values()):
            raise ValueError('Choice must select a highest-scoring route')
        # The provider-selected route is valid for a tie; no second judgment.
        self._probability(answer.get('confidence'))
        return choice, probabilities
