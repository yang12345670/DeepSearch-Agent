"""Optional observation cannot affect business results, exceptions or budgets."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
import sys


def payload(value):
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if hasattr(value, 'model_dump'):
        return value.model_dump(mode='json')
    return value


class SafeSpan:
    def __init__(self, span=None):
        self.span = span

    def set_output(self, value):
        try:
            if self.span is not None:
                self.span.set_output(payload(value))
        except Exception:
            pass

    def set_metadata(self, **values):
        try:
            if self.span is not None:
                self.span.set_metadata(**values)
        except Exception:
            pass


@contextmanager
def observe(state, name, *, kind='general', input=None, metadata=None):
    manager = None
    span = None
    try:
        root = getattr(state, '_root', None) or state
        trace = getattr(root, 'observation', None)
        if trace is not None:
            candidate = trace.span(name, kind=kind, input=input, metadata=metadata or {},
                                   agent_id=getattr(state, 'agent_id', None))
            span = candidate.__enter__()
            manager = candidate
    except Exception:
        pass
    try:
        yield SafeSpan(span)
    finally:
        if manager is not None:
            try:
                manager.__exit__(*sys.exc_info())
            except Exception:
                pass


def event(state, kind, attributes):
    try:
        root = getattr(state, '_root', None) or state
        trace = getattr(root, 'observation', None)
        if trace is not None:
            trace.event(kind, attributes)
    except Exception:
        pass


@contextmanager
def observe_task(config, run_id, name, *, metadata=None):
    """Observe a separate Activity on its root without inventing an execution attempt."""
    state = None
    try:
        from types import SimpleNamespace
        from app.runtime.observability import start_run
        state = SimpleNamespace(observation=start_run(config, run_id=run_id,
            durable=True, start_attempt=False))
    except Exception:
        pass
    with observe(state, name, metadata=metadata) as span:
        yield span


def begin(state, config, request):
    try:
        from app.runtime.observability import start_run
        state.observation = start_run(config, run_id=state.run_id,
            session_id=request.session_id, user_id=request.user_id,
            input={'query': request.query, 'mode': request.mode, 'use_rag': request.use_rag},
            durable=getattr(state, 'durable', False), attempt=getattr(state, 'generation', None))
    except Exception:
        state.observation = None


def finish(state, status, output=None, *, error_type=None, **metadata):
    try:
        trace = getattr(state, 'observation', None)
        if trace is not None:
            trace.finish(status, output=payload(output), metadata=metadata, error_type=error_type)
    except Exception:
        pass


def complete_task(config, run_id, status, output=None, **metadata):
    try:
        from app.runtime.observability import complete_task as complete
        complete(config, run_id, status, output=payload(output), metadata=metadata)
    except Exception:
        pass
