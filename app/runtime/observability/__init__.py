"""Fail-open Opik tracing, isolated from task execution and receipt replay.

Callers own business execution. This module observes values and never invokes,
retries, cancels, or changes a model/tool operation. Disabled tracing does not
create files or contact any service. Context is explicitly entered with attach.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import base64
from hashlib import sha256
import secrets
import threading
import time
from uuid import UUID
from urllib.parse import urlencode, urlsplit

from .outbox import Outbox, timestamp
from .privacy import Sanitizer

_run = ContextVar('opik_run', default=None)
_span = ContextVar('opik_span', default=None)
_managers = {}
_manager_lock = threading.RLock()
_TERMINAL = frozenset({'completed', 'complete', 'failed', 'cancelled', 'blocked'})


def _uuid7():
    # RFC 9562 layout; works on Python 3.11 without an additional dependency.
    value = ((time.time_ns() // 1_000_000) & ((1 << 48) - 1)) << 80
    value |= 7 << 76 | secrets.randbits(12) << 64 | 2 << 62 | secrets.randbits(62)
    return str(UUID(int=value))


def _manager(config):
    if not getattr(config, 'opik_enabled', False):
        return None
    try:
        key = (str(config.opik_outbox_path), str(config.opik_url_override), str(config.opik_project_name))
        with _manager_lock:
            manager = _managers.get(key)
            if manager is None:
                manager = Outbox(config)
                _managers[key] = manager
            return manager
    except Exception:
        return None


def current_run():
    return _run.get()


def current_span():
    return _span.get()


@contextmanager
def attach(trace, span=None):
    """Explicitly propagate a run/parent into inline worker threads."""
    run_token = _run.set(trace)
    selected = span
    if selected is None:
        active = _span.get()
        selected = active if active is not None and active.trace is trace else getattr(trace, 'attempt_span', None)
    span_token = _span.set(selected)
    try:
        yield trace
    finally:
        _span.reset(span_token)
        _run.reset(run_token)


class Span:
    def __init__(self, trace, name, *, kind='general', input=None, metadata=None,
                 agent_id=None, parent_id=None):
        self.trace = trace
        self.span_id = self.id = ''
        self.document = None
        self._scope = None
        self._closed = False
        self._lock = threading.RLock()
        if not trace.enabled:
            return
        try:
            self.span_id = self.id = _uuid7()
            self.document = {'id': self.id, 'trace_id': trace.trace_id,
                'project_name': trace.project_name, 'name': trace.sanitizer.text(name, 200),
                'type': kind if kind in {'general', 'llm', 'tool', 'guardrail'} else 'general',
                'start_time': timestamp(), 'metadata': {}}
            if parent_id:
                self.document['parent_span_id'] = parent_id
            value = trace.sanitizer.content(input)
            if value is not None:
                self.document['input'] = value
            self.set_metadata(**(metadata or {}), **({'agent_id': agent_id} if agent_id is not None and 'agent_id' not in (metadata or {}) else {}))
            self._save()
        except Exception:
            self.document = None

    def _save(self):
        if self.document is not None:
            self.trace.manager.put('spans', deepcopy(self.document))

    def set_output(self, value):
        try:
            with self._lock:
                if self.document is not None:
                    safe = self.trace.sanitizer.content(value)
                    if safe is not None:
                        self.document['output'] = safe
                    self._save()
        except Exception:
            pass
        return self

    def set_metadata(self, **values):
        try:
            with self._lock:
                if self.document is None:
                    return self
                safe = self.trace.sanitizer.value(values, metadata=True)
                if isinstance(safe, dict):
                    self.document['metadata'].update(safe)
                for name in ('model', 'provider'):
                    if self.document['type'] == 'llm' and isinstance(values.get(name), str):
                        self.document[name] = self.trace.sanitizer.text(values[name], 200)
                usage = values.get('usage')
                if self.document['type'] == 'llm' and isinstance(usage, dict) and not values.get('replayed'):
                    self.document['usage'] = {key: value for key, value in usage.items()
                        if key in {'prompt_tokens', 'completion_tokens', 'total_tokens',
                                   'original_usage.input_tokens', 'original_usage.output_tokens'}
                        and type(value) is int and 0 <= value < 2 ** 63}
                if values.get('replayed'):
                    self.document['type'] = 'general'
                    self.document.pop('usage', None)
                    self.document['metadata'].pop('usage', None)
                if values.get('error_type') and values.get('status') in {'failed', 'blocked', 'interrupted'}:
                    self.document['error_info'] = {'exception_type': self.trace.sanitizer.text(values['error_type'], 100), 'traceback': ''}
                self._save()
        except Exception:
            pass
        return self

    def finish(self, status='completed', *, error_type=None):
        try:
            with self._lock:
                if self._closed or self.document is None:
                    return
                self._closed = True
                self.document['end_time'] = timestamp()
                existing_status = self.document['metadata'].get('status')
                if status == 'completed' and existing_status and existing_status not in {'running', 'started'}:
                    status = existing_status
                self.document['metadata']['status'] = self.trace.sanitizer.text(status, 100)
                if error_type:
                    self.document['error_info'] = {'exception_type': self.trace.sanitizer.text(error_type, 100), 'traceback': ''}
                self._save()
        except Exception:
            pass

    def __enter__(self):
        self._scope = attach(self.trace, self)
        self._scope.__enter__()
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            self.finish('failed' if exc_type else 'completed', error_type=exc_type.__name__ if exc_type else None)
        finally:
            if self._scope is not None:
                self._scope.__exit__(exc_type, exc, traceback)
        return False


class RunTrace:
    def __init__(self, config, *, run_id, session_id='', user_id='', input=None, durable=False, attempt=None, _start_attempt=True):
        self.run_id = run_id
        self.trace_id = ''
        self.durable = durable
        self.manager = None
        self.enabled = False
        self.attempt_span = None
        self.project_name = ''
        self.sanitizer = None
        self._finished = False
        try:
            self.manager = _manager(config)
            if self.manager is None:
                return
            self.sanitizer = Sanitizer(config)
            self.project_name = self.sanitizer.text(str(config.opik_project_name), 200)
            metadata = {'run_id': self.sanitizer.text(run_id, 200), 'durable': bool(durable),
                        'status': 'running', 'scope': 'run'}
            if user_id:
                metadata['user_hash'] = sha256(str(user_id).encode()).hexdigest()[:24]
            document = {'id': _uuid7(), 'project_name': self.project_name,
                        'name': 'DeepSearch research', 'start_time': timestamp(), 'metadata': metadata,
                        'tags': ['deepsearch', 'durable' if durable else 'inline']}
            if session_id:
                document['thread_id'] = sha256((str(user_id) + '\0' + str(session_id)).encode()).hexdigest()
            safe_input = self.sanitizer.content(input)
            if safe_input is not None:
                document['input'] = safe_input
            document = self.manager.ensure_run(run_id, document)
            if document is None:
                return
            self.trace_id = document['id']
            self.enabled = True
            if _start_attempt:
                self.manager.close_orphans(self.trace_id)
                self.attempt_span = Span(self, 'Execution attempt', metadata={'scope': 'attempt', 'attempt': attempt}, parent_id=None)
        except Exception:
            self.enabled = False

    def attach(self, span=None):
        return attach(self, span)

    def span(self, name, *, kind='general', input=None, metadata=None, agent_id=None):
        active = _span.get()
        parent = active if active is not None and active.trace is self else self.attempt_span
        return Span(self, name, kind=kind, input=input, metadata=metadata, agent_id=agent_id,
                    parent_id=parent.span_id if parent is not None else None)

    def event(self, kind, attributes=None):
        try:
            with self.span(kind, metadata={'event': True, **(attributes or {})}):
                pass
        except Exception:
            pass

    def finish(self, status, output=None, metadata=None, error_type=None):
        try:
            if not self.enabled or self._finished:
                return
            self._finished = True
            safe_metadata = self.sanitizer.value(metadata or {}, metadata=True)
            # Preserve outcome enums even when content capture is disabled.
            # These fields describe delivered work, not model-generated prose.
            if isinstance(output, dict):
                if isinstance(output.get('workflow_status'), str):
                    safe_metadata['workflow_status'] = self.sanitizer.text(output['workflow_status'], 100)
                acceptance = output.get('acceptance')
                if isinstance(acceptance, dict) and isinstance(acceptance.get('status'), str):
                    safe_metadata['acceptance_status'] = self.sanitizer.text(acceptance['status'], 100)
            if self.attempt_span is not None:
                self.attempt_span.set_output(output)
                self.attempt_span.set_metadata(**safe_metadata)
                self.attempt_span.finish(status, error_type=error_type)
            self.manager.update_run(self.run_id, status=self.sanitizer.text(status, 100),
                output=self.sanitizer.content(output), metadata=safe_metadata,
                error_type=self.sanitizer.text(error_type, 100) if error_type else None,
                terminal=not self.durable)
        except Exception:
            pass


def start_run(config, *, run_id, session_id='', user_id='', input=None, durable=False, attempt=None, start_attempt=True):
    """Attach to a persisted root; finalization uses start_attempt=False."""
    return RunTrace(config, run_id=run_id, session_id=session_id, user_id=user_id,
                    input=input, durable=durable, attempt=attempt, _start_attempt=start_attempt)


def complete_task(config, run_id, status, output=None, metadata=None):
    """Reconcile persisted task state; safe to repeat after lost commit ACKs."""
    try:
        manager = _manager(config)
        if manager is None:
            return
        sanitizer = Sanitizer(config)
        if manager.lookup(run_id) is None:
            # Tasks admitted/cancelled before a worker starts still get a root.
            RunTrace(config, run_id=run_id, durable=True, _start_attempt=False)
        if status in _TERMINAL:
            saved = manager.lookup(run_id)
            if saved:
                manager.close_orphans(saved['trace_id'])
        outcome = {}
        if isinstance(output, dict):
            if isinstance(output.get('workflow_status'), str):
                outcome['workflow_status'] = output['workflow_status']
            acceptance = output.get('acceptance')
            if isinstance(acceptance, dict) and isinstance(acceptance.get('status'), str):
                outcome['acceptance_status'] = acceptance['status']
        manager.update_run(run_id, status=sanitizer.text(status, 100), output=sanitizer.content(output),
            metadata=sanitizer.value({**outcome, **(metadata or {})}, metadata=True), terminal=status in _TERMINAL,
            error_type='TaskFailed' if status in {'failed', 'blocked'} else None)
    except Exception:
        pass


def lookup_trace(config, run_id):
    try:
        manager = _manager(config)
        result = manager.lookup(run_id) if manager else None
        if result:
            endpoint = str(config.opik_url_override).rstrip('/')
            parsed = urlsplit(endpoint)
            if parsed.scheme in {'https', 'http'} and parsed.netloc and not (parsed.username or parsed.password or parsed.query or parsed.fragment):
                parameters = {'trace_id': result['trace_id'], 'path': base64.urlsafe_b64encode(endpoint.encode()).decode()}
                workspace = getattr(config, 'opik_workspace', '')
                if workspace:
                    parameters['workspace_name'] = workspace
                result['trace_url'] = endpoint + '/v1/session/redirect/projects?' + urlencode(parameters)
        return result
    except Exception:
        return None


def snapshot(config):
    try:
        manager = _manager(config)
        if manager:
            return manager.snapshot()
    except Exception:
        pass
    return {'enabled': False, 'pending': 0, 'records': 0, 'traces': 0,
            'export_failures': 0, 'storage_errors': 0, 'dropped': 0}


def backfill_dashboard_metrics(config):
    manager = _manager(config)
    if manager is None:
        raise RuntimeError('Opik tracing must be enabled to backfill stored metrics')
    return manager.backfill_dashboard_metrics()


def pending_runs(config):
    try:
        manager = _manager(config)
        return manager.pending_runs() if manager else []
    except Exception:
        return []


def observe_current(name, *, kind='general', input=None, metadata=None, agent_id=None):
    trace = current_run()
    if trace is None:
        trace = RunTrace(None, run_id='')
    return trace.span(name, kind=kind, input=input, metadata=metadata, agent_id=agent_id)


def flush(config, timeout_seconds=5):
    try:
        manager = _manager(config)
        return manager.flush(timeout_seconds) if manager else snapshot(config)
    except Exception:
        return snapshot(config)


def close(config):
    try:
        path = str(config.opik_outbox_path)
        with _manager_lock:
            keys = [key for key in _managers if key[0] == path]
            managers = [_managers.pop(key) for key in keys]
        for manager in managers:
            manager.close()
    except Exception:
        pass


__all__ = ['RunTrace', 'Span', 'start_run', 'complete_task', 'attach', 'current_run',
           'current_span', 'observe_current', 'lookup_trace', 'pending_runs', 'snapshot', 'flush', 'close',
           'backfill_dashboard_metrics']
