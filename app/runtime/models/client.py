# -*- coding: utf-8 -*-
"""Unified LLM client abstraction.

Supports multiple providers via OpenAI-compatible API format:
  - openai:   OpenAI / Azure / any OpenAI-compatible endpoint
  - deepseek: DeepSeek official API
  - zhipu:    Zhipu GLM series
  - local:    Deterministic fallback (no API call, for testing only)

Provider and credentials are configured via .env / environment variables.
"""

from __future__ import annotations

import logging
import json
from typing import Any, Dict, Generator, List, Optional

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

class LLMClient:
    """LLM client that dispatches to real API or local fallback."""

    def __init__(self, *, config=settings) -> None:
        self.config = config
        self.provider = config.llm_provider.lower().strip()
        self.model = config.llm_model_name
        self.temperature = config.llm_temperature
        self.max_tokens = config.llm_max_tokens
        self._client = None
        self.last_usage: Dict[str, int] = {}

        if self.provider != "local":
            self._init_api_client()

    def _init_api_client(self) -> None:
        """Initialize OpenAI-compatible client."""
        api_key = self.config.llm_api_key
        if not api_key:
            logger.warning(
                "LLM_API_KEY not set for provider '%s', falling back to local.",
                self.provider,
            )
            self.provider = "local"
            return

        base_url = self.config.llm_base_url or self.config.llm_provider_base_urls.get(self.provider)

        try:
            from openai import OpenAI
            self._client = OpenAI(
                api_key=api_key,
                base_url=base_url,
                timeout=httpx.Timeout(
                    self.config.llm_request_timeout_seconds,
                    connect=self.config.llm_connect_timeout_seconds,
                ),
                max_retries=self.config.llm_max_retries,
            )
            logger.info(
                "LLM client initialized: provider=%s, model=%s",
                self.provider, self.model,
            )
        except ImportError:
            logger.warning(
                "openai package not installed. Install with: pip install openai. "
                "Falling back to local."
            )
            self.provider = "local"
        except Exception as e:
            logger.warning("Failed to init LLM client: %s. Falling back to local.", e)
            self.provider = "local"

    def generate_with_context(self, *, system_prompt: str, user_message: str) -> str:
        """Main generation method: system prompt + assembled user message.

        If provider is not 'local' and API client is available, calls the real
        LLM API. Otherwise falls back to deterministic local generation.
        """
        self.last_usage = {}
        if self.provider != "local" and self._client is not None:
            return self._api_generate(system_prompt, user_message)
        return self._local_fallback(system_prompt, user_message)

    def _api_generate(self, system_prompt: str, user_message: str) -> str:
        """Call OpenAI-compatible chat completions API."""
        try:
            response = self._client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_message},
                ],
                temperature=self.temperature,
                max_tokens=self.max_tokens,
            )
            self._record_usage(response)
            content = response.choices[0].message.content or ""
            logger.info(
                "LLM API response: model=%s, tokens=%s, length=%d",
                self.model,
                getattr(response.usage, "total_tokens", "?"),
                len(content),
            )
            return content
        except Exception as e:
            logger.error("LLM API call failed: %s. Falling back to local.", e)
            return self._local_fallback(system_prompt, user_message)

    def generate_with_tools(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        tool_choice: str = "auto",
    ) -> Dict[str, Any]:
        """Call OpenAI-compatible chat completions with function-calling tools.

        Returns an assistant message dict ready to append to `messages`:
            {
              "role": "assistant",
              "content": str | None,
              "tool_calls": [{"id", "type", "function": {"name", "arguments"}}, ...] | None
            }

        Caller is responsible for:
          1) Detecting `tool_calls` and dispatching them
          2) Appending the assistant msg + each `{"role": "tool", ...}` response
             back into messages, then calling this method again
          3) Stopping when the assistant response has no `tool_calls`

        Raises:
            NotImplementedError: when provider is 'local' or has no live client
                (function calling needs an OpenAI-compatible API).
        """
        self.last_usage = {}
        if self.provider == "local" or self._client is None:
            raise NotImplementedError(
                "Tool calling requires an OpenAI-compatible provider with a "
                "valid API key. Set LLM_PROVIDER=openai (or deepseek/zhipu) "
                "and LLM_API_KEY in .env."
            )

        response = self._client.chat.completions.create(
            model=self.model,
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
        )
        self._record_usage(response)
        msg = response.choices[0].message
        tool_calls_out: Optional[List[Dict[str, Any]]] = None
        if msg.tool_calls:
            tool_calls_out = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,  # JSON string
                    },
                }
                for tc in msg.tool_calls
            ]

        logger.info(
            "LLM tool-call response: model=%s, tokens=%s, content_len=%d, tool_calls=%d",
            self.model,
            getattr(response.usage, "total_tokens", "?"),
            len(msg.content or ""),
            len(tool_calls_out or []),
        )

        return {
            "role": "assistant",
            "content": msg.content,
            "tool_calls": tool_calls_out,
        }

    def generate_json(self, *, system_prompt: str, user_message: str, schema: dict) -> dict:
        """One structured decision call; errors never turn into a fabricated answer.

        Callers validate their domain schema. Transport retries are disabled so
        uncertain routing cannot trigger repeated classifier attempts.
        """
        self.last_usage = {}
        if self.provider == "local" or self._client is None:
            raise RuntimeError("Structured model decisions require a configured LLM provider")
        try:
            response = self._client.with_options(
                max_retries=0,
                timeout=httpx.Timeout(self.config.structured_llm_timeout_seconds,
                                      connect=self.config.llm_connect_timeout_seconds),
            ).chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt + "\n\nReturn JSON matching this schema:\n" + json.dumps(schema, ensure_ascii=False)},
                    {"role": "user", "content": user_message},
                ],
                response_format={"type": "json_object"},
                temperature=0,
                max_tokens=self.config.structured_llm_max_tokens,
            )
            self._record_usage(response)
            choice = response.choices[0]
            if choice.finish_reason != "stop":
                raise ValueError("Incomplete structured response")
            parsed = json.loads(choice.message.content or "")
            if not isinstance(parsed, dict):
                raise ValueError("Structured response must be an object")
            return parsed
        except Exception as exc:
            # Upstream exception strings may contain request URLs or headers.
            logger.warning("Structured LLM decision failed (%s)", type(exc).__name__)
            raise RuntimeError("Structured LLM decision unavailable") from None

    def stream_generate(
        self, *, system_prompt: str, user_message: str
    ) -> Generator[str, None, None]:
        """Streaming generation — yields token strings as they arrive."""
        self.last_usage = {}
        if self.provider != "local" or self._client is None:
            if self._client is not None:
                try:
                    stream = self._client.chat.completions.create(
                        model=self.model,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_message},
                        ],
                        temperature=self.temperature,
                        max_tokens=self.max_tokens,
                        stream=True,
                    )
                    for chunk in stream:
                        delta = chunk.choices[0].delta
                        if delta.content:
                            yield delta.content
                    return
                except Exception as e:
                    logger.error("LLM streaming failed: %s. Falling back.", e)
        # Fallback: yield the whole response at once
        full = self._local_fallback(system_prompt, user_message)
        yield full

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
