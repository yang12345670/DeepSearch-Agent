"""Request-scoped call accounting and policy around concrete Runtime clients.

Deadlines/cancellation are cooperative at call boundaries. In-flight synchronous
I/O uses the Runtime client's timeout; this is not a process sandbox or a hard
thread interruption mechanism. No implicit retries of side-effecting tools.
"""
from __future__ import annotations

import logging
import json
import threading
import time
from dataclasses import dataclass, field

from app.contracts import RunControlError
from app.config import settings
from app.harness.budgets import ContextBudgetPolicy
from app.harness.context import count_tokens
from app.harness.memory.compaction import ContextOverflowError, serialized
from app.harness.events import LoggingEventSink, RunEvent

logger = logging.getLogger(__name__)


@dataclass
class RunState:
    run_id: str
    max_calls: int
    timeout_seconds: float
    sink: object = field(default_factory=LoggingEventSink)
    cancelled: threading.Event = field(default_factory=threading.Event)
    started: float = field(default_factory=time.monotonic)
    calls: int = 0
    sequence: int = 0

    def check(self) -> None:
        if self.cancelled.is_set():
            raise RunControlError("Run cancelled")
        if time.monotonic() - self.started >= self.timeout_seconds:
            raise RunControlError("Run deadline exceeded")

    def emit(self, kind: str, **attributes) -> None:
        self.sequence += 1
        try:
            self.sink.emit(RunEvent(self.run_id, kind, self.sequence, attributes))
        except Exception:
            logger.warning("Run event subscriber failed", exc_info=True)

    def call(self, kind, name, operation, *, usage=None):
        self.check()
        if self.calls >= self.max_calls:
            raise RunControlError("Run call budget exceeded")
        self.calls += 1
        call_id = f"{self.run_id}:{self.calls}"
        started = time.monotonic()
        self.emit(f"{kind}.started", name=name, call_id=call_id)
        try:
            result = operation()
            self.check()
        except Exception as exc:
            self.emit(f"{kind}.failed", name=name, call_id=call_id,
                      error_type=type(exc).__name__, duration_ms=round((time.monotonic()-started)*1000))
            raise
        attributes = {"name": name, "call_id": call_id,
                      "duration_ms": round((time.monotonic()-started)*1000)}
        if usage:
            raw = usage() or {}
            attributes["usage"] = {k: v for k, v in raw.items()
                                   if k in {"prompt_tokens", "completion_tokens", "total_tokens"}
                                   and isinstance(v, (int, float))}
        failed = isinstance(result, dict) and bool(result.get("error"))
        self.emit(f"{kind}.failed" if failed else f"{kind}.completed", **attributes)
        return result


class ModelGateway:
    def __init__(self, client, state, *, config=settings):
        self.client, self.state = client, state
        self.config = config
        self.memory_tools = None
        self.archive_lookup_requested = False

    def _check_context(self, method, kwargs):
        self.state.check()
        if method == 'generate_with_tools':
            text = json.dumps({'messages': kwargs['messages'], 'tools': kwargs['tools']}, ensure_ascii=False)
        else:
            system = kwargs['system_prompt']
            if method == 'generate_json':
                # Match Runtime's schema encoding: whitespace in a JSON string
                # is model input too. Include role/message envelope overhead.
                system += '\n\nReturn JSON matching this schema:\n' + json.dumps(kwargs['schema'], ensure_ascii=False)
            text = json.dumps({'messages': [{'role': 'system', 'content': system},
                                          {'role': 'user', 'content': kwargs['user_message']}]}, ensure_ascii=False)
        reserve = ContextBudgetPolicy(self.config).output_reserve(structured=method == 'generate_json')
        estimated = count_tokens(text) + self.config.token_query_overhead
        if estimated + reserve > self.config.context_window_tokens:
            self.state.emit('context.overflow', input_tokens=estimated, output_reserve=reserve,
                            window_tokens=self.config.context_window_tokens)
            raise ContextOverflowError('本次问题、工具结果和固定指令超过模型窗口。请缩短输入或调大窗口；完整记录已保留。')

    def _call(self, method, kwargs):
        self._check_context(method, kwargs)
        return self.state.call("model", method, lambda: getattr(self.client, method)(**kwargs),
                               usage=lambda: getattr(self.client, "last_usage", {}))

    def generate_with_context(self, **kwargs):
        # Once old turns have been compacted, ordinary chat/RAG can consult the
        # same session-bound records as ReAct. This exposes read-only tools only.
        if self.memory_tools is not None and (self.archive_lookup_requested or any(
                marker in kwargs['user_message'] for marker in (
                    '[历史会话摘要 / Conversation checkpoint', '[研究档案 / Research archive]'))):
            return self._generate_with_memory(**kwargs)
        return self._call("generate_with_context", kwargs)

    def _generate_with_memory(self, *, system_prompt, user_message):
        messages = [{'role': 'system', 'content': system_prompt}, {'role': 'user', 'content': user_message}]
        schemas = self.memory_tools.context.schemas()
        if self.archive_lookup_requested:
            # An explicit cross-session archive lookup must not confuse archive
            # evidence IDs with the current session's read_tool_result route.
            schemas = [schema for schema in schemas if schema['function']['name'] in {
                'search_research_archive', 'read_research_archive'}]
        allowed = {schema['function']['name'] for schema in schemas}
        for index in range(self.config.react_max_rounds + 1):
            response = self.generate_with_tools(messages=messages, tools=schemas,
                                               tool_choice='none' if index == self.config.react_max_rounds else 'auto')
            calls = response.get('tool_calls') or []
            if not calls:
                return response.get('content') or ''
            if index == self.config.react_max_rounds:
                raise RunControlError('Memory lookup round budget exceeded')
            messages.append({k: v for k, v in response.items() if v is not None})
            for call in calls:
                name = call['function']['name']
                try:
                    arguments = json.loads(call['function']['arguments'])
                    if name not in allowed:
                        raise ValueError('Tool is not available for this memory lookup')
                    value = self.memory_tools.execute(name, arguments)
                except (ValueError, TypeError):
                    value = {'error': 'Invalid memory lookup arguments'}
                messages.append({'role': 'tool', 'tool_call_id': call['id'], 'name': name,
                                 'content': serialized(value)})

    def generate_json(self, **kwargs):
        return self._call("generate_json", kwargs)

    def generate_with_tools(self, **kwargs):
        from app.harness.memory.inflight import compact_inflight
        original = kwargs['messages']
        compacted = compact_inflight(original, kwargs['tools'], self, self.config)
        if compacted is not original:
            original[:] = compacted
            self.state.emit('memory.inflight_compacted', messages=len(compacted))
        return self._call("generate_with_tools", kwargs)


class ClassifierGateway:
    def __init__(self, client, state):
        self.client, self.state = client, state

    def classify(self, payload):
        return self.state.call("classifier", "jev", lambda: self.client.classify(payload))


class RetrievalGateway:
    """General RAG uses the same run accounting as tool-based retrieval."""
    def __init__(self, service_factory, state):
        self.service_factory, self.state = service_factory, state

    def retrieve(self, query):
        return self.state.call("retrieval", "knowledge_base",
                               lambda: self.service_factory().retrieve(query))


class ToolGateway:
    def __init__(self, executor, state, *, use_rag=True):
        self.executor, self.state, self.use_rag = executor, state, use_rag
        self.context = None
        self._result_refs = {}

    def schemas(self):
        runtime = [tool for tool in self.executor.schemas()
                   if self.use_rag or tool["function"]["name"] != "search_knowledge_base"]
        return runtime + (self.context.schemas() if self.context else [])

    def execute(self, name, arguments):
        self.state.check()
        allowed = {tool["function"]["name"] for tool in self.schemas()}
        if name not in allowed:
            self.state.emit("tool.rejected", name=name, reason="not_allowed")
            return {"error": "Tool is not available for this run"}
        def operation():
            if self.context and self.context.handles(name):
                return self.context.execute(name, arguments)
            response = self.executor.execute(name, arguments)
            if self.context:
                result_id = self.context.record(name, arguments, response)
                # Retain the object too, so Python cannot reuse its identity.
                self._result_refs[id(response)] = (response, result_id)
            return response
        return self.state.call("tool", name, operation)

    def project_result(self, name, arguments, response):
        if not self.context:
            return response
        if self.context.handles(name):
            return response
        entry = self._result_refs.get(id(response))
        result_id = entry[1] if entry else self.context.record(name, arguments, response)
        return self.context.project(name, arguments, response, result_id)
