# -*- coding: utf-8 -*-
"""Unified OpenAI-compatible model port; only explicit local mode is offline."""
from __future__ import annotations

from typing import Any, Dict, Generator, List

from app.config import settings
from app.contracts import ModelProviderError
from app.runtime.models.transport import CallControl, ModelTransport, call_control
from app.runtime.models.structured import parse_structured, structured_request


class LLMClient:
    """Run-scoped model client with one bounded SDK retry policy."""

    def __init__(self, *, config=settings, reasoning_effort: str = '') -> None:
        self.config = config
        self.provider = config.llm_provider.lower().strip()
        self.model = config.llm_model_name
        self.temperature = config.llm_temperature
        self.max_tokens = config.llm_max_tokens
        self.reasoning_effort = reasoning_effort
        self.last_usage: Dict[str, int] = {}
        self.last_call: dict = {}

    def execute_controlled(self, method, arguments, *, deadline, cancelled, emit):
        token = call_control.set(CallControl(deadline, cancelled, emit))
        try:
            return getattr(self, method)(**arguments)
        finally:
            call_control.reset(token)

    def _reset(self):
        self.last_usage = {}
        self.last_call = {'attempts': 0, 'retries': 0}

    def _transport(self, *, structured=False):
        if not self.config.llm_api_key:
            self.last_call['error_code'] = 'configuration'
            raise ModelProviderError('configuration')
        try:
            import openai  # noqa: F401 — optional only for explicit local mode
        except ImportError:
            self.last_call['error_code'] = 'configuration'
            raise ModelProviderError('configuration') from None
        return ModelTransport(self.config, structured=structured, statistics=self.last_call)

    @staticmethod
    def _choice(response):
        choices = getattr(response, 'choices', None)
        if not choices or getattr(choices[0], 'message', None) is None:
            raise ModelProviderError('invalid_response')
        return choices[0]

    def generate_with_context(self, *, system_prompt: str, user_message: str) -> str:
        self._reset()
        if self.provider == 'local':
            self.last_call['local'] = True
            return self._local_fallback(system_prompt, user_message)
        with self._transport() as transport:
            response = transport.create(
                model=self.model,
                messages=[{'role': 'system', 'content': system_prompt},
                          {'role': 'user', 'content': user_message}],
                temperature=self.temperature, max_tokens=self.max_tokens,
            )
            self._record_usage(response)
            return self._choice(response).message.content or ''

    def generate_with_tools(self, *, messages: List[Dict[str, Any]],
                            tools: List[Dict[str, Any]], tool_choice: str = 'auto') -> Dict[str, Any]:
        self._reset()
        if self.provider == 'local':
            raise NotImplementedError('Tool calling requires a configured API provider')
        with self._transport() as transport:
            response = transport.create(model=self.model, messages=messages, tools=tools,
                tool_choice=tool_choice, temperature=self.temperature, max_tokens=self.max_tokens)
            self._record_usage(response)
            msg = self._choice(response).message
            calls = [{'id': tc.id, 'type': 'function',
                      'function': {'name': tc.function.name, 'arguments': tc.function.arguments}}
                     for tc in msg.tool_calls] if msg.tool_calls else None
            return {'role': 'assistant', 'content': msg.content, 'tool_calls': calls}

    def generate_json(self, *, system_prompt: str, user_message: str, schema: dict) -> dict:
        """One strict schema-constrained attempt; business validation stays with callers."""
        self._reset()
        if self.provider == 'local':
            raise ModelProviderError('configuration')
        try:
            request = structured_request(system_prompt=system_prompt, user_message=user_message, schema=schema)
        except ModelProviderError:
            self.last_call['error_code'] = 'invalid_request'
            raise
        with self._transport(structured=True) as transport:
            options = ({'reasoning_effort': self.reasoning_effort,
                        'max_completion_tokens': self.config.structured_llm_max_tokens}
                       if self.reasoning_effort else
                       {'temperature': 0, 'max_tokens': self.config.structured_llm_max_tokens})
            response = transport.create(
                model=self.model, **request, **options,
            )
            self._record_usage(response)
            choice = self._choice(response)
            if choice.finish_reason != 'stop' or getattr(choice.message, 'refusal', None):
                raise ModelProviderError('invalid_response')
            return parse_structured(choice.message.content, request['response_format']['json_schema']['schema'])

    def stream_generate(self, *, system_prompt: str, user_message: str) -> Generator[str, None, None]:
        """Stream without replaying or appending a fallback after partial output."""
        self._reset()
        if self.provider == 'local':
            self.last_call['local'] = True
            yield self._local_fallback(system_prompt, user_message)
            return
        with self._transport() as transport:
            stream = transport.create(
                model=self.model,
                messages=[{'role': 'system', 'content': system_prompt},
                          {'role': 'user', 'content': user_message}],
                temperature=self.temperature, max_tokens=self.max_tokens, stream=True,
            )
            finished = False
            try:
                while True:
                    try:
                        chunk = transport.next_chunk(stream)
                    except StopAsyncIteration:
                        if not finished:
                            raise ModelProviderError('invalid_response')
                        break
                    if getattr(chunk, 'usage', None):
                        self._record_usage(chunk)
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    if choice.finish_reason is not None:
                        finished = True
                    if choice.delta.content:
                        yield choice.delta.content
            finally:
                transport.close_stream(stream)

    def _record_usage(self, response: Any) -> None:
        """Keep numeric billing counters only for the current provider call."""
        usage = getattr(response, "usage", None)
        self.last_usage = {}
        for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                self.last_usage[name] = value

    # ------------------------------------------------------------------
    # Local deterministic fallback when no API client is available
    # ------------------------------------------------------------------

    @staticmethod
    def _local_fallback(system_prompt: str, user_message: str) -> str:
        """Deterministic local response generator (no LLM API call)."""
        evidence_lines = []
        question_line = ""
        in_question = False
        for line in user_message.splitlines():
            stripped = line.strip()
            if stripped.startswith("[\u8bc1\u636e"):
                evidence_lines.append(stripped)
            if stripped == "## \u7528\u6237\u95ee\u9898":
                in_question = True
                continue
            if in_question and stripped:
                question_line = stripped
                in_question = False

        q = question_line or "unknown"
        has_evidence = bool(evidence_lines)

        if not has_evidence:
            return (
                "[DEBUG_TRACE_START]\n"
                "Step 1: Question Understanding\n"
                "- \u95ee\u9898\uff1a" + q + "\n"
                "- \u7c7b\u578b\uff1a\u65e0\u6cd5\u5224\u5b9a\n\n"
                "Step 2: Evidence Analysis\n"
                "- \u65e0\u76f8\u5173\u8bc1\u636e\n\n"
                "Step 3: Synthesis Strategy\n"
                "- \u8bc1\u636e\u4e0d\u8db3\uff0c\u65e0\u6cd5\u751f\u6210\u56de\u7b54\n\n"
                "Step 4: Answer Construction\n"
                "- \u8fd4\u56de\u6807\u51c6\u4e0d\u8db3\u56de\u590d\n"
                "[DEBUG_TRACE_END]\n\n"
                "[FINAL_ANSWER]\n"
                "\u8bc1\u636e\u4e0d\u8db3\uff0c\u65e0\u6cd5\u56de\u7b54\u8be5\u95ee\u9898\u3002\n"
                "[/FINAL_ANSWER]\n\n"
                "[EVIDENCE_USED]\n"
                "[/EVIDENCE_USED]"
            )

        evidence_summaries = []
        for el in evidence_lines[:5]:
            idx = el.find("] ")
            text = el[idx + 2:].strip() if idx != -1 else el.strip()
            evidence_summaries.append(text)

        trace_evidence = "\n".join("- " + e for e in evidence_summaries)
        cited = "\n".join("- " + e for e in evidence_summaries)
        key_points = "\n".join(
            str(i + 1) + ". " + e for i, e in enumerate(evidence_summaries)
        )
        answer_text = (
            "\u5173\u4e8e\u300c" + q + "\u300d\uff0c"
            "\u6839\u636e\u5df2\u68c0\u7d22\u5230\u7684\u8bc1\u636e\uff0c\u603b\u7ed3\u5982\u4e0b\uff1a\n"
            + key_points
        )

        return (
            "[DEBUG_TRACE_START]\n"
            "Step 1: Question Understanding\n"
            "- \u95ee\u9898\uff1a" + q + "\n"
            "- \u7c7b\u578b\uff1a\u4e8b\u5b9e\u67e5\u8be2\n\n"
            "Step 2: Evidence Analysis\n"
            + trace_evidence + "\n"
            "- \u6bcf\u6761\u8bc1\u636e\u5747\u4e0e\u7528\u6237\u95ee\u9898\u300c" + q + "\u300d\u76f8\u5173\n\n"
            "Step 3: Synthesis Strategy\n"
            "- \u4f7f\u7528 (B) \u7efc\u5408\u6a21\u5f0f\n"
            "- \u539f\u56e0\uff1a\u9700\u7ed3\u5408\u7528\u6237\u95ee\u9898\u4e0e\u591a\u6761\u8bc1\u636e\u7efc\u5408\u56de\u7b54\n\n"
            "Step 4: Answer Construction\n"
            "- \u56f4\u7ed5\u95ee\u9898\u300c" + q + "\u300d\u7efc\u5408\u8bc1\u636e\u751f\u6210\u7ed3\u8bba\n"
            "[DEBUG_TRACE_END]\n\n"
            "[FINAL_ANSWER]\n"
            + answer_text + "\n"
            "[/FINAL_ANSWER]\n\n"
            "[EVIDENCE_USED]\n"
            + cited + "\n"
            "[/EVIDENCE_USED]"
        )
