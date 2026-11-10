"""Jev intent routing with one bounded, tool-free LLM fallback.

The official System One API returns Choice probabilities and a companion Noul
applicability probability in the same response. The Choice ``confidence`` is
validated but is deliberately not used as the top-probability threshold.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass, field
from typing import Literal


from app.contracts import RunControlError
from app.agent.skills import load_skill_catalog
from app.config import settings


@dataclass(frozen=True)
class RoutingDecision:
    status: Literal["skill", "general", "clarify"]
    skill_id: str | None
    source: Literal["jev", "llm_fallback", "disabled", "memory"]
    probabilities: dict[str, float] = field(default_factory=dict)
    top_probability: float | None = None
    applicability: float | None = None
    reason_code: str = ""
    question: str = ""
    fallback_used: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def is_archive_request(query: str) -> bool:
    # Explicit archive lookup is a Harness read, not a request to rerun a Skill.
    return bool(re.search(settings.memory_archive_query_pattern, query, re.I))


class IntentRouter:
    """Classify against the configured skill catalog without invoking tools."""

    def __init__(self, llm, *, classifier, history_builder, config=settings) -> None:
        self.llm = llm
        self.classifier = classifier
        self.history_builder = history_builder
        self.config = config
        # A malformed catalog fails at construction, before either model can run.
        self.catalog = load_skill_catalog(config) if config.intent_router_enabled else {}

    def route(self, query: str, history: list[dict] | None = None) -> RoutingDecision:
        if is_archive_request(query):
            return RoutingDecision('general', None, 'memory', reason_code='research_archive_lookup')
        if not self.config.intent_router_enabled:
            return RoutingDecision("general", None, "disabled", reason_code="router_disabled")
        state = {
            "query": query,
            "history": self._bounded_history(history),
            "catalog": [
                {"name": skill.name, "description": skill.description}
                for skill in self.catalog.values()
            ],
        }
        if not self.config.typesafe_api_key.strip():
            return self._fallback(state, "jev_missing_api_key")

        try:
            payload = self._request_jev(state)
            choice, probabilities, applicability = self._validate_jev(payload)
        except (ValueError, TypeError, KeyError):
            return self._fallback(state, "jev_invalid_response")
        except RunControlError:
            raise
        except Exception:
            # Do not expose network/provider exception text to either the LLM or UI.
            return self._fallback(state, "jev_unavailable")

        top_probability = max(probabilities.values())
        diagnostics = {
            "probabilities": probabilities,
            "top_probability": top_probability,
            "applicability": applicability,
        }
        if applicability <= self.config.intent_non_applicable_threshold:
            return RoutingDecision(
                "general", None, "jev", reason_code="jev_not_applicable", **diagnostics,
            )
        if (top_probability >= self.config.intent_probability_threshold
                and applicability >= self.config.intent_applicability_threshold
                and sum(value == top_probability for value in probabilities.values()) == 1):
            return RoutingDecision(
                "skill", choice, "jev", reason_code="jev_confident", **diagnostics,
            )
        reason = (
            "jev_uncertain_applicability"
            if applicability < self.config.intent_applicability_threshold
            else "jev_low_probability"
        )
        return self._fallback(state, reason, **diagnostics)

    def _bounded_history(self, history: list[dict] | None) -> list[dict[str, str]]:
        return self.history_builder(
            history, max_messages=self.config.intent_history_messages,
            max_chars=self.config.intent_history_chars,
        )

    def _request_jev(self, state: dict) -> dict:
        payload = {
            "model": self.config.typesafe_model,
            "state": state,
            "questions": {
                "intent": {
                    "type": "choice",
                    "instructions": self.config.intent_classification_instructions,
                    "criteria": {
                        skill.name: skill.description for skill in self.catalog.values()
                    },
                },
                "applicability": {
                    "type": "noul",
                    "instructions": self.config.intent_applicability_instructions,
                },
            },
        }
        return self.classifier.classify(payload)

    @staticmethod
    def _probability(value) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("Probability must be numeric")
        value = float(value)
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError("Probability must be finite and in [0, 1]")
        return value

    def _validate_jev(self, payload: dict) -> tuple[str, dict[str, float], float]:
        if not isinstance(payload, dict) or not isinstance(payload.get("answers"), dict):
            raise ValueError("Missing Jev answers")
        choice_answer = payload["answers"].get("intent")
        noul_answer = payload["answers"].get("applicability")
        if not isinstance(choice_answer, dict) or choice_answer.get("type") != "choice":
            raise ValueError("Missing Choice answer")
        if not isinstance(noul_answer, dict) or noul_answer.get("type") != "noul":
            raise ValueError("Missing Noul answer")
        raw_probabilities = choice_answer.get("probabilities")
        if not isinstance(raw_probabilities, dict) or set(raw_probabilities) != set(self.catalog):
            raise ValueError("Choice candidates must match the skill allowlist")
        probabilities = {key: self._probability(value) for key, value in raw_probabilities.items()}
        if not math.isclose(sum(probabilities.values()), 1.0, rel_tol=0, abs_tol=0.001):
            raise ValueError("Choice probabilities must sum to one")
        choice = choice_answer.get("choice")
        if not isinstance(choice, str) or choice not in probabilities:
            raise ValueError("Unknown Choice selection")
        if probabilities[choice] != max(probabilities.values()):
            raise ValueError("Choice must select a maximum-probability candidate")
        self._probability(choice_answer.get("confidence"))
        applicability = self._probability(noul_answer.get("noul"))
        return choice, probabilities, applicability

    def _fallback(
        self,
        state: dict,
        reason: str,
        *,
        probabilities: dict[str, float] | None = None,
        top_probability: float | None = None,
        applicability: float | None = None,
    ) -> RoutingDecision:
        diagnostics = {
            "probabilities": probabilities or {},
            "top_probability": top_probability,
            "applicability": applicability,
        }
        schema = {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string", "enum": ["skill", "general", "clarify"],
                    "description": "Select skill for one clear workflow, general for no matching workflow, or clarify for ambiguous intent.",
                },
                "skill_id": {
                    "type": ["string", "null"], "enum": [*self.catalog, None],
                    "description": "For action=skill, one allowed skill ID. For general or clarify, exactly null.",
                },
                "question": {
                    "type": "string",
                    "description": 'For action=clarify, one nonempty concrete question. For skill or general, exactly the empty string ""; do not add a greeting or answer.',
                },
            },
            "required": ["action", "skill_id", "question"],
            "additionalProperties": False,
        }
        fallback_state = {**state, "jev": diagnostics}
        try:
            # Exactly one classification call. The LLM client must raise on failure.
            result = self.llm.generate_json(
                system_prompt=(
                    self.config.intent_fallback_system_prompt
                    + '\nField contract: action="skill" requires one allowed skill_id and question="". '
                    'action="general" requires skill_id=null and question="". '
                    'action="clarify" requires skill_id=null and one nonempty clarification question. '
                    'Return only these three fields; do not include an answer or greeting.'
                ),
                user_message=json.dumps(fallback_state, ensure_ascii=False, allow_nan=False),
                schema=schema,
            )
        except RunControlError:
            raise
        except Exception:
            return self._clarification(state["query"], f"{reason}_fallback_unavailable", **diagnostics)

        if not isinstance(result, dict) or set(result) != {"action", "skill_id", "question"}:
            return self._clarification(state["query"], f"{reason}_fallback_invalid", **diagnostics)
        action, skill_id, question = result["action"], result["skill_id"], result["question"]
        if not isinstance(action, str) or not isinstance(question, str):
            return self._clarification(state["query"], f"{reason}_fallback_invalid", **diagnostics)
        question = question.strip()
        valid = (
            (action == "skill" and isinstance(skill_id, str) and skill_id in self.catalog and not question)
            or (action == "general" and skill_id is None and not question)
            or (action == "clarify" and skill_id is None and bool(question))
        )
        if not valid:
            return self._clarification(state["query"], f"{reason}_fallback_invalid", **diagnostics)
        return RoutingDecision(
            action, skill_id, "llm_fallback", reason_code=reason,
            question=question, fallback_used=True, **diagnostics,
        )

    @staticmethod
    def _clarification(query: str, reason: str, **diagnostics) -> RoutingDecision:
        question = (
            "你希望了解什么？请补充研究对象、具体问题，以及相关的年份或时间范围。"
            if any("\u4e00" <= char <= "\u9fff" for char in query)
            else "What would you like to find out? Please name the subject, the specific question, "
                 "and any relevant year or date range."
        )
        return RoutingDecision(
            "clarify", None, "llm_fallback", reason_code=reason,
            question=question, fallback_used=True, **diagnostics,
        )
