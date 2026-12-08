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
    collaboration: dict | None = None
    # Classification is immutable; execution describes the independently chosen plan.
    intent: dict | None = None
    execution: dict | None = None
    # Internal continuation/archive scope from an actually executed workflow.
    # Never expose it as classification or accept it from browser metadata.
    task_scope: dict | None = None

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


class ModelProviderError(RuntimeError):
    """Safe provider failure; never carries provider bodies, keys or request URLs."""

    _MESSAGES = {
        'configuration': '模型服务配置不可用，请联系管理员检查配置。',
        'authentication': '模型服务认证失败，请联系管理员检查 API 密钥或权限。',
        'quota': '模型服务 API 额度或余额不足，请联系管理员充值 API 余额或检查计费额度后重试。',
        'rate_limit': '模型服务请求过于频繁，请稍后重试。',
        'timeout': '模型服务响应超时，请稍后重试。',
        'connection': '暂时无法连接模型服务，请稍后重试。',
        'unavailable': '模型服务暂时不可用，请稍后重试。',
        'invalid_request': '模型服务无法处理本次请求，请联系管理员检查模型配置。',
        'invalid_response': '模型服务返回的内容不完整或格式无效，请重试。',
        'provider_error': '模型服务调用失败，请稍后重试。',
    }

    def __init__(self, code: str, *, retryable: bool = False, status_code: int | None = None):
        self.code = code if code in self._MESSAGES else 'provider_error'
        self.retryable = bool(retryable)
        self.status_code = status_code if type(status_code) is int and 100 <= status_code <= 599 else None
        super().__init__(self._MESSAGES[self.code])

    @property
    def http_status(self) -> int:
        return 504 if self.code == 'timeout' else (503 if self.retryable else 502)

HistoryBuilder = Callable[..., list[dict]]
