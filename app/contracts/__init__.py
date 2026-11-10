"""Transport-independent inputs, outputs and capability ports."""
from __future__ import annotations
from dataclasses import dataclass, field
import time
from typing import Any, Callable, Protocol

@dataclass(frozen=True)
class RunRequest:
    query: str
    session_id: str = "default"
    user_id: str = "default"
    use_rag: bool = True
    mode: str = "auto"
    # Capture user intent time, not completion time: a slow model call must not
    # overwrite a newer explicit preference edit made while it was running.
    started_at: float = field(default_factory=time.time)

@dataclass
class AgentResult:
    answer: str
    debug_trace: str | None = None
    evidence_used: list[str] = field(default_factory=list)
    citations: list[dict] = field(default_factory=list)
    mode: str = "auto"
    routing: dict | None = None
    workflow_status: str | None = None
    parameters: dict | None = None
    artifacts: list[dict] = field(default_factory=list)
    tool_calls: list[dict] = field(default_factory=list)
    run_id: str | None = None
    # Internal evidence/checks never cross the public response schema.
    validation: dict = field(default_factory=dict)
    acceptance: dict | None = None

@dataclass
class RunContext:
    run_id: str
    session_id: str
    user_id: str
    history: list[dict] = field(default_factory=list)
    previous_scope: dict | None = None
    long_term_memory: str = ""
    user_profile: dict = field(default_factory=dict)
    archive_context: str = ""
    scope_expired: bool = False
    task_history: list[dict] | None = None

class ToolExecutor(Protocol):
    def execute(self, name: str, arguments: dict) -> dict: ...
    def schemas(self) -> list[dict]: ...

class ModelClient(Protocol):
    def generate_with_context(self, *, system_prompt: str, user_message: str) -> str: ...
    def generate_json(self, *, system_prompt: str, user_message: str, schema: dict) -> dict: ...
    def generate_with_tools(self, *, messages: list[dict], tools: list[dict], tool_choice: str = "auto") -> dict: ...

class ClassifierClient(Protocol):
    def classify(self, payload: dict) -> dict: ...

class RunControlError(RuntimeError):
    """A caller cancellation or run budget/deadline must not become a fallback answer."""

HistoryBuilder = Callable[..., list[dict]]
