"""Cancellable model I/O behind the application's synchronous model port.

The SDK is the only transport retry owner. One absolute deadline covers client
setup, all HTTP attempts, response bodies and SDK backoff. No detached request
threads or application retry loop: cancellation unwinds async I/O and closes it.
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable

import httpx

from app.contracts import ModelProviderError, RunControlError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CallControl:
    deadline: float
    cancelled: object
    emit: Callable


call_control: ContextVar[CallControl | None] = ContextVar('model_call_control', default=None)

_QUOTA_CODES = frozenset({
    'insufficient_quota', 'credit_balance_exhausted', 'billing_hard_limit_reached',
    'billing_not_active', 'billing_limit_reached', 'usage_limit_reached',
    'usage_limit_exceeded', 'spend_limit_exceeded', 'quota_exceeded', 'insufficient_balance',
})


def response_error(status: int, body=None) -> ModelProviderError:
    """Classify only machine-readable codes; never retain upstream messages."""
    # SDK APIStatusError.body is already the inner error on some SDK versions.
    error = body.get('error', body) if isinstance(body, dict) else {}
    if not isinstance(error, dict):
        error = {}
    codes = {value for key in ('code', 'type') if isinstance(value := error.get(key), str)}
    if status in (401, 403):
        code, retryable = 'authentication', False
    elif status == 402 or codes & _QUOTA_CODES:
        code, retryable = 'quota', False
    elif status == 429:
        code, retryable = 'rate_limit', True
    elif status == 408:
        code, retryable = 'timeout', True
    elif status == 409 or status >= 500:
        code, retryable = 'unavailable', True
    else:
        code, retryable = 'invalid_request', False
    return ModelProviderError(code, retryable=retryable, status_code=status)


def safe_error(exc: Exception) -> Exception:
    if isinstance(exc, (ModelProviderError, RunControlError)):
        return exc
    from openai import APIConnectionError, APIStatusError, APITimeoutError
    if isinstance(exc, APIStatusError):
        return response_error(exc.status_code, exc.body)
    if isinstance(exc, (APITimeoutError, httpx.TimeoutException, TimeoutError)):
        return ModelProviderError('timeout', retryable=True)
    if isinstance(exc, (APIConnectionError, httpx.TransportError)):
        return ModelProviderError('connection', retryable=True)
    return ModelProviderError('provider_error')


class ModelTransport:
    def __init__(self, config, *, structured=False, statistics=None):
        self.config = config
        self.control = call_control.get()
        self.started = time.monotonic()
        limit = config.structured_llm_timeout_seconds if structured else config.llm_request_timeout_seconds
        self.deadline = min(self.started + limit, self.control.deadline) if self.control else self.started + limit
        self.retries = 0 if structured else config.llm_max_retries
        self.statistics = statistics if statistics is not None else {}
        self.statistics.update(attempts=0, retries=0)
        self.runner = None
        self.client = None
        self.http_client = None
        self.attempt = None

    def _emit(self, kind, **attributes):
        if self.control:
            self.control.emit(kind, **attributes)

    def _check(self):
        if self.control and self.control.cancelled.is_set():
            raise RunControlError('Run cancelled')
        if time.monotonic() >= self.deadline:
            if self.control and time.monotonic() >= self.control.deadline:
                raise RunControlError('Run deadline exceeded')
            raise ModelProviderError('timeout', retryable=True)

    async def _cancelled(self):
        while not self.control.cancelled.is_set():
            await asyncio.sleep(0.05)

    async def _bounded(self, operation):
        task = asyncio.create_task(operation)
        watcher = asyncio.create_task(self._cancelled()) if self.control else None
        tasks = {task, watcher} if watcher else {task}
        try:
            self._check()
            await asyncio.wait(tasks, timeout=max(0, self.deadline - time.monotonic()),
                               return_when=asyncio.FIRST_COMPLETED)
            self._check()
            return task.result()
        finally:
            for pending in tasks:
                if not pending.done():
                    pending.cancel()
            # Drain cancellation before releasing the public request slot.
            await asyncio.gather(*tasks, return_exceptions=True)

    def run(self, operation):
        return self.runner.run_until_complete(self._bounded(operation))

    def _finish_attempt(self, error=None):
        if self.attempt is None:
            return
        attributes = dict(self.attempt)
        attributes['duration_ms'] = round((time.monotonic() - attributes.pop('started')) * 1000)
        if error:
            attributes['error_code'] = error.code if isinstance(error, ModelProviderError) else (
                'cancelled' if self.control and self.control.cancelled.is_set() else 'deadline')
        self._emit('model.attempt.finished', **attributes)
        self.attempt = None

    async def _request(self, request):
        # A new request implies the SDK has retried the prior transport attempt.
        if self.attempt and 'status_code' not in self.attempt:
            self.attempt['error_code'] = 'connection'
        self._finish_attempt()
        self._check()
        self.statistics['attempts'] += 1
        self.statistics['retries'] = self.statistics['attempts'] - 1
        self.attempt = {'attempt': self.statistics['attempts'], 'started': time.monotonic()}
        self._emit('model.attempt.started', attempt=self.statistics['attempts'])
        remaining = max(0.001, self.deadline - time.monotonic())
        # Refresh phase timeouts on *each* SDK attempt, in addition to wall time.
        request.extensions['timeout'] = httpx.Timeout(
            remaining, connect=min(self.config.llm_connect_timeout_seconds, remaining)).as_dict()

    async def _response(self, response):
        self.statistics['status_code'] = response.status_code
        if self.attempt is not None:
            self.attempt['status_code'] = response.status_code
        if 400 <= response.status_code < 500 and response.status_code not in (408, 409, 429):
            # Status alone proves a permanent failure. Don't read an untrusted
            # error body first: a truncated body could otherwise become a
            # retryable network error. Our supported SDK propagates this typed
            # error without wrapping/retrying it.
            raise response_error(response.status_code)
        if response.is_error:
            await response.aread()
            try:
                body = response.json()
            except ValueError:
                body = None
            error = response_error(response.status_code, body)
            if self.attempt is not None:
                self.attempt['error_code'] = error.code
            if not error.retryable:
                # The SDK honors this response flag. No competing retry loop,
                # and even a provider's retry hint cannot retry billing/auth.
                response.headers['x-should-retry'] = 'false'

    async def _open(self):
        from openai import AsyncOpenAI
        self.http_client = httpx.AsyncClient(event_hooks={
            'request': [self._request], 'response': [self._response]}, follow_redirects=False)
        self.client = AsyncOpenAI(
            api_key=self.config.llm_api_key,
            base_url=self.config.llm_base_url or self.config.llm_provider_base_urls.get(self.config.llm_provider.lower().strip()),
            http_client=self.http_client, max_retries=self.retries,
            timeout=httpx.Timeout(max(0.001, self.deadline - time.monotonic()),
                                  connect=self.config.llm_connect_timeout_seconds),
        )

    async def _close(self):
        if self.client is not None:
            await self.client.close()
        elif self.http_client is not None:
            await self.http_client.aclose()

    def __enter__(self):
        # ModelClient is a synchronous port; production callers execute it in
        # worker threads, never directly on the HTTP server's event loop.
        self.runner = asyncio.new_event_loop()
        try:
            self.run(self._open())
            return self
        except Exception as exc:
            self.__exit__(type(exc), exc, exc.__traceback__)
            raise

    def __exit__(self, exc_type, exc, tb):
        error = safe_error(exc) if isinstance(exc, Exception) else None
        try:
            self.runner.run_until_complete(self._close())
        finally:
            try:
                self.runner.run_until_complete(self.runner.shutdown_asyncgens())
            finally:
                # loop.close() shuts down the executor without joining an OS
                # DNS lookup. The awaiting request was cancelled and drained
                # above; a late DNS result cannot resume it or send an HTTP call.
                # asyncio.Runner would join that resolver and overrun the budget.
                self.runner.close()
            self._finish_attempt(error)
            self.statistics['duration_ms'] = round((time.monotonic() - self.started) * 1000)
            if error:
                self.statistics['error_code'] = error.code if isinstance(error, ModelProviderError) else (
                    'cancelled' if self.control and self.control.cancelled.is_set() else 'deadline')
            logger.info('model_transport %s', self.statistics)
        if error is not None and error is not exc:
            raise error from None
        return False

    def create(self, **kwargs):
        return self.run(self.client.chat.completions.create(**kwargs))

    def next_chunk(self, stream):
        return self.run(anext(stream))

    def close_stream(self, stream):
        self.runner.run_until_complete(stream.close())
