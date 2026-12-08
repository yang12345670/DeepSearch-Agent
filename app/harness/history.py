"""Bound conversation text while keeping the context of recent user turns."""

from __future__ import annotations

import dataclasses
import json
import re
import time

from app.config import settings
from app.contracts.collaboration import CollaborationMetadata, strip_collaboration_metadata as strip_collaboration_metadata

_STORED_METADATA = re.compile(r"\n?<!--(?:CITATIONS|CHAT_METADATA):[\s\S]*?-->")
_CHAT_METADATA = re.compile(r"<!--CHAT_METADATA:([\s\S]*?)-->")


def clean_history(messages: list[dict]) -> list[dict[str, str]]:
    """Remove presentation-only metadata before conversation text reaches a model."""
    history = []
    for message in messages:
        if message.get("role") not in {"user", "assistant"}:
            continue
        content = _STORED_METADATA.sub("", str(message.get("content", ""))).strip()
        if content:
            history.append({"role": message["role"], "content": content})
    return history


def _valid_scope(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    skill_id, parameters = value.get("skill_id"), value.get("parameters")
    if not isinstance(skill_id, str) or not skill_id or not isinstance(parameters, dict) or not parameters:
        return None
    return {"skill_id": skill_id, "parameters": parameters}


def previous_scope(messages: list[dict], *, now: float | None = None,
                   idle_seconds: float | None = None) -> dict | None:
    """Only the latest assistant turn can authorize same-skill inheritance.

    Structured state wins, including explicit null. Browser metadata is only
    consulted for pre-migration rows lacking structured state entirely.
    """
    for message in reversed(messages):
        if message.get("role") != "assistant":
            continue
        if idle_seconds is not None:
            from app.harness.memory.temporal import timestamp
            created = timestamp(message.get('created_at'))
            current = timestamp(time.time() if now is None else now)
            if created is None or current is None or max(0.0, current - created) >= idle_seconds:
                return None
        if message.get("scope_json") is not None:
            try:
                return _valid_scope(json.loads(message["scope_json"]))
            except (TypeError, ValueError):
                return None
        content = str(message.get("content", ""))
        matches = list(_CHAT_METADATA.finditer(content))
        if not matches or content[matches[-1].end():].strip():
            return None
        try:
            metadata = json.loads(matches[-1].group(1))
        except (TypeError, ValueError):
            return None
        return result_scope(metadata)
    return None


def plain_value(value):
    """Serialize neutral dataclasses as well as legacy browser response values."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return plain_value(dataclasses.asdict(value))
    if hasattr(value, "model_dump"):
        return plain_value(value.model_dump())
    if isinstance(value, dict):
        return {key: plain_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain_value(item) for item in value]
    return value


def result_scope(result) -> dict | None:
    value = plain_value(result)
    if not isinstance(value, dict) or value.get("workflow_status") not in {"complete", "partial"}:
        return None
    if value.get('task_scope') is not None:
        return _valid_scope(value['task_scope'])
    if value.get('execution') is not None:
        # A new execution must provide trusted workflow scope. Its Jev label is
        # never evidence that this particular workflow actually ran.
        return _valid_scope(value.get('task_scope'))
    routing = value.get("routing")
    if not isinstance(routing, dict) or routing.get("status") != "skill":
        return None
    return _valid_scope({"skill_id": routing.get("skill_id"), "parameters": value.get("parameters")})


def executed_skill(result) -> str | None:
    """Choose archive identity from execution, with legacy-only routing support."""
    value = plain_value(result)
    if value.get('execution') is not None or value.get('task_scope') is not None:
        scope = result_scope(value)
        return scope['skill_id'] if scope else None
    routing = value.get('routing') or {}
    return routing.get('skill_id') if routing.get('status') == 'skill' else None


def metadata_tag(name: str, value: object) -> str:
    payload = json.dumps(plain_value(value), ensure_ascii=False).replace("-->", "--\\u003e")
    return f"\n<!--{name}:{payload}-->"


def stored_answer(result) -> str:
    """Store citations and public browser metadata alongside the answer."""
    value = plain_value(result)
    content = str(value.get("answer", ""))
    if value.get("citations"):
        content += metadata_tag("CITATIONS", value["citations"])
    metadata = {}
    for key in ("artifacts", "workflow_status", "acceptance", "run_id"):
        if value.get(key):
            metadata[key] = value[key]
    if value.get("collaboration") is not None:
        metadata["collaboration"] = CollaborationMetadata.model_validate(value["collaboration"]).model_dump()
    if value.get('execution') is not None:
        from app.contracts.execution import ExecutionPlan
        metadata['execution'] = ExecutionPlan.model_validate(value['execution']).model_dump()
        # Keep the original classifier probabilities and provenance on reload.
        metadata['intent'] = value.get('intent')
        metadata['tool_calls'] = [{
            'name': call['name'], 'arguments': call.get('arguments', {}), 'error': call.get('error'),
        } for call in value.get('tool_calls', []) if isinstance(call, dict) and isinstance(call.get('name'), str)]
    routing = value.get("routing")
    if isinstance(routing, dict):
        metadata["routing"] = (value.get('intent') if value.get('execution') is not None
                               else {"status": routing.get("status"), "skill_id": routing.get("skill_id")})
    scope = result_scope(value)
    if scope:
        metadata["parameters"] = scope["parameters"]
    return content + metadata_tag("CHAT_METADATA", metadata)


def _excerpt(content: str, budget: int) -> str:
    if len(content) <= budget:
        return content
    marker = "\n…\n"
    if budget <= len(marker):
        return content[:budget]
    available = budget - len(marker)
    head = (available + 1) // 2
    tail = available // 2
    return content[:head] + marker + (content[-tail:] if tail else "")


def bounded_history(
    history: list[dict] | None,
    *,
    max_messages: int | None = None,
    max_chars: int | None = None,
) -> list[dict[str, str]]:
    """Keep recent user/assistant messages within a shared character budget.

    Reserve a share for each retained message before allowing a long answer to
    consume the budget. Head-and-tail excerpts retain the answer's subject and
    its conclusion, while earlier user questions remain available for followups.
    Stored browser metadata must be removed by the caller before this function.
    """
    limit = settings.intent_history_messages if max_messages is None else max_messages
    budget = settings.intent_history_chars if max_chars is None else max_chars
    if not isinstance(history, list) or limit <= 0 or budget <= 0:
        return []
    recent = []
    for message in reversed(history):
        if not isinstance(message, dict):
            continue
        role, content = message.get("role"), message.get("content")
        if not isinstance(role, str) or role not in {"user", "assistant"}:
            continue
        if not isinstance(content, str) or not content.strip():
            continue
        recent.append({"role": role, "content": content})
        if len(recent) >= min(limit, budget):
            break
    recent.reverse()
    bounded = []
    for index, message in enumerate(recent):
        allowance = budget // (len(recent) - index)
        content = _excerpt(message["content"], allowance)
        bounded.append({"role": message["role"], "content": content})
        budget -= len(content)
    return bounded


def prepared_history(history: list[dict] | None, **_legacy_limits) -> list[dict]:
    """Consumers reuse Harness-prepared context without a second lossy window."""
    return clean_history(history or [])
