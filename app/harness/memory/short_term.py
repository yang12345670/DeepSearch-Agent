# -*- coding: utf-8 -*-
"""Redis-backed short-term memory.

Sliding window context with filtered output:
  - conversation history (recent N rounds)
  - tool call traces
  - current task state

Only these three types are included in the context sent to LLM.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from app.config import settings
from app.runtime.storage.redis_store import RedisSessionStore

logger = logging.getLogger(__name__)


class ShortTermMemory:
    """Sliding-window policy over an optional Redis persistence adapter."""

    def __init__(self, max_rounds=None, keep_rounds=None, *, store=None):
        self.max_rounds = settings.short_term_max_rounds if max_rounds is None else max_rounds
        self.keep_rounds = settings.short_term_keep_rounds if keep_rounds is None else keep_rounds
        self.max_messages = self.max_rounds * 2
        self.keep_messages = self.keep_rounds * 2
        if self.max_messages <= 0 or not 0 <= self.keep_messages <= self.max_messages:
            raise ValueError("short-term window must satisfy 0 <= keep <= maximum")
        self.max_traces = settings.short_term_max_traces
        self.store = store
        if self.store is None:
            try:
                self.store = RedisSessionStore()
            except Exception:
                self.store = None

    def save_message(self, session_id: str, role: str, content: str):
        if self.store is None:
            return False, []
        try:
            evicted = self.store.append_message(
                session_id, {"role": role, "content": content, "ts": time.time()},
                self.max_messages, self.keep_messages,
            )
            return True, [{"role": str(item.get("role", "user")), "content": str(item.get("content", ""))} for item in evicted]
        except Exception:
            return False, []

    def get_recent_messages(self, session_id: str) -> List[Dict[str, str]]:
        if self.store is None:
            return []
        try:
            return [
                {"role": str(item.get("role", "user")), "content": str(item.get("content", "")).strip()}
                for item in self.store.messages(session_id) if str(item.get("content", "")).strip()
            ]
        except Exception:
            return []

    def save_trace(self, session_id: str, trace_type: str, trace_data: Dict[str, Any]) -> bool:
        if self.store is None:
            return False
        try:
            self.store.append_trace(session_id, {"trace_type": trace_type, "trace_data": trace_data, "ts": time.time()}, self.max_traces)
            return True
        except Exception:
            return False

    def get_recent_traces(self, session_id: str) -> List[Tuple[str, Dict[str, Any]]]:
        if self.store is None:
            return []
        try:
            out = []
            for item in self.store.traces(session_id):
                data = item.get("trace_data") or {}
                out.append((str(item.get("trace_type", "unknown")), data if isinstance(data, dict) else {"value": data}))
            return out
        except Exception:
            return []

    def save_task_state(self, session_id: str, state: Dict[str, Any]) -> bool:
        if self.store is None:
            return False
        try:
            self.store.set_task_state(session_id, state)
            return True
        except Exception:
            return False

    def get_task_state(self, session_id: str) -> Optional[Dict[str, Any]]:
        if self.store is None:
            return None
        try:
            return self.store.task_state(session_id)
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Filtered context assembly
    # ------------------------------------------------------------------

    def get_recent_context(
        self,
        session_id: str,
        *,
        include_history: bool = True,
        include_traces: bool = True,
        include_task_state: bool = True,
    ) -> str:
        """Return filtered short-term context as prompt-ready text.

        Only includes:
          1. Conversation history (sliding window)
          2. Tool call traces (recent)
          3. Current task state

        Args:
            session_id: session to read from.
            include_history: include conversation history.
            include_traces: include tool call traces.
            include_task_state: include current task state.

        Returns:
            Formatted text ready for injection into LLM prompt.
        """
        sections: List[str] = [f"当前会话: {session_id}"]

        # 1. Conversation history
        if include_history:
            messages = self.get_recent_messages(session_id)
            if messages:
                lines = []
                for msg in messages:
                    role_name = "User" if msg["role"] == "user" else "Assistant"
                    lines.append(f"{role_name}: {msg['content']}")
                sections.append("对话历史：\n" + "\n".join(lines))

        # 2. Tool call traces
        if include_traces:
            traces = self.get_recent_traces(session_id)
            if traces:
                trace_lines = []
                recent_traces = traces[-settings.short_term_context_traces:] if settings.short_term_context_traces else []
                for ttype, tdata in recent_traces:
                    summary = str(tdata.get("summary", ""))[:settings.short_term_trace_summary_chars] if tdata.get("summary") else ttype
                    trace_lines.append(f"- [{ttype}] {summary}")
                sections.append("工具调用轨迹：\n" + "\n".join(trace_lines))

        # 3. Current task state
        if include_task_state:
            state = self.get_task_state(session_id)
            if state:
                state_text = json.dumps(state, ensure_ascii=False, indent=0)
                sections.append(f"当前任务状态：\n{state_text}")

        return "\n\n".join(sections)
