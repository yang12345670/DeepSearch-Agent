"""Checkpointed adapter for the existing single-agent and team Harness.

Temporal schedules attempts; this module has no scheduler and no final turn
commit. A task flock precedes the database generation claim. Capability calls
replay by role/ordinal/input hash; the mutable team board is derived afresh.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import copy, deepcopy
from dataclasses import asdict, fields
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import threading
import time

from app.contracts import RunControlError, RunRequest
from app.contracts.run_clock import business_timestamp, publication_identity
from app.harness.gateway import RunState, _current_call_id


class DurableReplayError(RunControlError):
    """Saved decisions cannot safely replay with changed inputs/code."""
    code = 'replay_mismatch'
    retryable = False


class DurableCallError(RunControlError):
    """A failed capability attempt must escape optional business fallbacks."""
    def __init__(self, code='capability_failed', *, retryable=True):
        self.code, self.retryable = code, retryable
        super().__init__('Durable capability attempt failed')


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(',', ':'), allow_nan=False).encode()).hexdigest()


class DurableRunState(RunState):
    durable = True

    def __init__(self, task_id, store, generation, cancellation, config, *, agent_id=None, root=None):
        super().__init__(task_id, config.harness_max_calls, config.harness_run_timeout_seconds,
                         cancelled=cancellation)
        self.store, self.generation, self.config = store, generation, config
        self.agent_id, self._root = agent_id, root
        self._cursor = 0
        self._fatal = None
        self._active_deadline = None
        self._last_call_admitted = False
        self.last_effect_id = None
        if root is None:
            row = store.get(task_id)
            self.calls = row.get('calls_used', 0)
            self._seconds_used = row.get('seconds_used', 0)
        else:
            self.sink = root.sink
            self.started = root.started

    def child(self, agent_id, *, max_calls, reserve_calls=0):
        if self._root is not None:
            raise ValueError('Only the root run can create child states')
        child = DurableRunState(self.run_id, self.store, self.generation, self.cancelled,
                                self.config, agent_id=agent_id, root=self)
        child.max_calls = max_calls
        self._reserve_calls = max(self._reserve_calls, reserve_calls)
        return child

    def check(self):
        if self.cancelled.is_set():
            raise RunControlError('Run cancelled')
        self.store.assert_live(self.run_id, self.generation)
        root = self._root or self
        if root._fatal is not None:
            raise root._fatal
        if root._active_deadline is not None and time.monotonic() >= root._active_deadline:
            from app.runtime.storage.task_store import TaskBudgetExceeded
            root._fatal = TaskBudgetExceeded('Task active work-time budget exceeded')
            raise root._fatal
        # Durable budgets are admitted by begin_effect, including retry cost.
        # Cached reconstruction remains possible at an exhausted call budget.

    def evidence_capacity(self, request, *, reserve_calls, reserve_seconds, name='generate_json'):
        """Preflight new reading work while allowing exact cached reconstruction."""
        self.check()
        key = f'{self.agent_id or "root"}:{self._cursor + 1}'
        expected = _digest({'kind': 'model', 'name': name, 'input': request})
        receipt = self.store.peek_effect(self.run_id, key, generation=self.generation)
        if receipt is not None:
            if receipt['input_hash'] != expected:
                raise DurableReplayError('Durable evidence input changed')
            if receipt['status'] == 'completed':
                return None
        root = self._root or self
        current = self.store.get(self.run_id)
        call_limit = min(root.max_calls, current.get('max_calls') or root.max_calls)
        time_limit = min(root.timeout_seconds, current.get('max_seconds') or root.timeout_seconds)
        root_reserve = max(reserve_calls, root._reserve_calls if self._root is not None else 0)
        if (call_limit - current.get('calls_used', 0) <= root_reserve
                or (self._root is not None and self.max_calls - self.calls <= reserve_calls)):
            return 'call_budget'
        if time_limit - current.get('seconds_used', 0) <= reserve_seconds:
            return 'time_budget'
        return None

    def _reservation(self, kind, name, remaining):
        if kind == 'model':
            field = ('structured_llm_timeout_seconds' if name in {'generate_json', 'generate_evidence_json'}
                     else 'llm_request_timeout_seconds')
        elif kind == 'classifier':
            field = 'typesafe_timeout_seconds'
        else:
            field = {'generate_pdf': 'sandbox_pdf_timeout_seconds',
                     'calculate_metrics': 'sandbox_calc_timeout_seconds'}.get(name, '')
        tail = 2 * float(self.config.temporal_heartbeat_interval_seconds)
        return min(remaining, float(getattr(self.config, field, 30)), tail)

    def call(self, kind, name, operation, *, usage=None, transport=None, input=None, metadata=None):
        self._last_call_admitted = False
        self.check()
        root = self._root or self
        self._cursor += 1
        key = f'{self.agent_id or "root"}:{self._cursor}'
        identity = f'{self.run_id}:{key}'
        digest = _digest({'kind': kind, 'name': name, 'input': input})
        current = self.store.get(self.run_id)
        remaining = max(0, root.timeout_seconds - current.get('seconds_used', 0))
        try:
            receipt = self.store.begin_effect(self.run_id, key, digest, kind, name,
                generation=self.generation, max_calls=root.max_calls,
                max_seconds=root.timeout_seconds,
                reserve_seconds=self._reservation(kind, name, remaining))
        except Exception as exc:
            if type(exc).__name__ == 'TaskConflict':
                root._fatal = DurableReplayError('Durable effect input changed')
                raise root._fatal from None
            raise
        root.calls = receipt['calls_used']
        if self._root is not None:
            self.calls += receipt.get('attempt', 1)
        self.last_effect_id = identity
        self._effect_attempt = receipt.get('attempt', 1)
        self._last_call_admitted = True
        if receipt['cached']:
            self.emit('capability.replayed', name=name, capability_kind=kind, effect_id=identity,
                      effect_attempt=self._effect_attempt)
            return deepcopy(receipt['result'])
        # Child capacity is conservative across retries and remains shared with
        # the root. Do not allow a member to consume the final delivery reserve.
        if self._root is not None and (self.calls > self.max_calls or root.calls > root.max_calls - root._reserve_calls):
            root._fatal = DurableCallError('budget_exhausted', retryable=False)
            raise root._fatal
        self.started = root.started = time.monotonic() - current.get('seconds_used', 0)
        started = time.monotonic()
        root._active_deadline = started + remaining
        self.emit(f'{kind}.started', name=name, call_id=identity)
        token = _current_call_id.set(identity)
        publication = publication_identity.set(identity)
        stopped = threading.Event()
        interval = float(self.config.temporal_heartbeat_interval_seconds)
        def checkpoint():
            while not stopped.wait(interval):
                try:
                    self.store.checkpoint_effect(self.run_id, key, generation=self.generation,
                        elapsed_seconds=time.monotonic() - started,
                        reserve_tail_seconds=2 * interval, max_seconds=root.timeout_seconds)
                except Exception as exc:
                    root._fatal = exc if isinstance(exc, RunControlError) else DurableCallError('accounting_failed')
                    return
        accountant = threading.Thread(target=checkpoint, name='durable-work-time', daemon=True)
        accountant.start()
        try:
            result = self.observed_operation(kind, name, operation, input=input, usage=usage,
                                             transport=transport, metadata=metadata)
            # Receipts are canonical JSON. Return that representation on the
            # initial call too: later prompts may embed these dicts as strings.
            result = json.loads(json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False))
            self.check()
            stopped.set()
            accountant.join()
            self.store.finish_effect(self.run_id, key, digest, result, generation=self.generation,
                                     elapsed_seconds=time.monotonic() - started)
        except Exception as exc:
            if not isinstance(exc, RunControlError):
                fail = getattr(self.store, 'fail_effect', None)
                if fail is not None:
                    fail(self.run_id, key, generation=self.generation,
                         error_code=type(exc).__name__, elapsed_seconds=time.monotonic() - started)
                root._fatal = DurableCallError(getattr(exc, 'code', 'capability_failed'),
                                               retryable=getattr(exc, 'retryable', True))
                self.emit(f'{kind}.failed', name=name, call_id=identity, error_type=type(exc).__name__)
                raise root._fatal from None
            raise
        finally:
            stopped.set()
            accountant.join()
            root._active_deadline = None
            _current_call_id.reset(token)
            publication_identity.reset(publication)
        failed = name == 'generate_evidence_json' and isinstance(result, dict) and result.get('ok') is False
        self.emit(f'{kind}.failed' if failed else f'{kind}.completed', name=name, call_id=identity,
                  duration_ms=round((time.monotonic() - started) * 1000))
        return result


class _FrozenReads:
    def __init__(self, backend, store, task_id, generation):
        self._backend, self._tasks, self._task_id, self._generation = backend, store, task_id, generation

    def _memo(self, name, args, kwargs, operation):
        key = 'memory:' + name + ':' + _digest([args, kwargs])
        saved = self._tasks.snapshot(self._task_id, key)
        if saved is None:
            saved = self._tasks.snapshot(self._task_id, key, {'value': operation()}, generation=self._generation)
        return deepcopy(saved['value'])

    def __getattr__(self, name):
        value = getattr(self._backend, name)
        if name in {'load_context', 'load_summary', 'list_tool_results'}:
            return lambda *args, **kwargs: self._memo(name, args, kwargs, lambda: value(*args, **kwargs))
        return value

    def save_summary(self, session_id, user_id, summary, through_message_id, expected_version, **kwargs):
        def save():
            result = self._backend.save_summary(session_id, user_id, summary, through_message_id, expected_version, **kwargs)
            if result:
                return True
            # A prior process may have saved the summary but lost its ACK.
            current = self._backend.load_summary(session_id, user_id)
            return bool(current and current.get('summary') == summary
                        and current.get('through_message_id') == through_message_id
                        and current.get('version') == expected_version + 1)
        return self._memo('save_summary', [session_id, user_id, summary, through_message_id, expected_version], kwargs, save)


class _FrozenMemory:
    def __init__(self, memory, store, task_id, generation):
        self._memory = copy(memory)
        self.store = _FrozenReads(memory.store, store, task_id, generation)
        self._memory.store = self.store
        self._usage = []
        self._service = None
        if getattr(memory, 'wiki_enabled', False) and hasattr(memory, 'memory_service'):
            service_factory = self._memory.memory_service
            owner = self
            class CaptureUsage:
                def __getattr__(self, name):
                    return getattr(service_factory(), name)
                def record_usage(self, user_id, items, run_id):
                    owner._usage.extend({'user_id': user_id, 'id': item.id, 'revision': item.revision}
                                        for item in items)
            self._service = service_factory
            self._memory.memory_service = lambda: CaptureUsage()

    def _read(self, name, args, kwargs):
        selected_run = kwargs.get('run_id')
        normalized = {key: item for key, item in kwargs.items() if key != 'run_id'}
        def read():
            self._usage = []
            inputs = dict(normalized)
            if self._service is not None and name in {'resolve_profile', 'recall'}:
                inputs['run_id'] = self.store._task_id
            value = getattr(self._memory, name)(*args, **inputs)
            return {'data': value, 'usage': self._usage}
        saved = self.store._memo(name, args, normalized, read)
        if selected_run and saved['usage'] and self._service is not None:
            from types import SimpleNamespace
            groups = {}
            for item in saved['usage']:
                groups.setdefault(item['user_id'], []).append(SimpleNamespace(id=item['id'], revision=item['revision']))
            for user_id, items in groups.items():
                # Existing storage deduplicates owner/item/revision/run_id. A
                # lost ACK records the frozen revision again, never a new one.
                self._service().record_usage(user_id, items, selected_run)
        return saved['data']

    def __getattr__(self, name):
        value = getattr(self._memory, name)
        if name in {'profile', 'archive_context', 'resolve_profile', 'recall'}:
            # run_id is an audit attribute, not a memory input. Priming must not
            # log every candidate preference as if it were actually selected.
            return lambda *args, **kwargs: self._read(name, args, kwargs)
        return value

    def prime(self, request, config):
        """Freeze all possible selected scopes before routing can call a model."""
        from app.agent.skills import load_skill_catalog
        from app.harness.memory.preference_scope import scope_for_request
        self.profile(request.user_id)
        self.archive_context(request.query, request.user_id)
        skills = [None, 'team', 'general', *sorted(load_skill_catalog(config))]
        resolver = getattr(self, 'resolve_profile', None)
        for skill_id in skills:
            if resolver is not None:
                resolver(request.user_id, query=request.query, skill_id=skill_id)
            if getattr(self._memory, 'wiki_enabled', False):
                self.recall(request.query, request.user_id,
                            scope=scope_for_request(request.query, skill_id=skill_id))
        if not getattr(self._memory, 'wiki_enabled', False) and request.use_rag and request.mode != 'react':
            self.recall(request.query, request.user_id)


@contextmanager
def task_lock(task_id, store, cancellation, config):
    """Local exclusive execution, always acquired before claim_attempt."""
    db = Path(getattr(store, 'db_path', config.chat_db_path)).expanduser().absolute()
    directory = db.parent / '.task-locks'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = directory / (sha256(task_id.encode()).hexdigest() + '.lock')
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        while True:
            if cancellation.is_set():
                raise RunControlError('Run cancelled')
            store.assert_live(task_id)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                cancellation.wait(0.1)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def run_durable_task(task_id, store, cancellation, config, event_sink=None):
    """Prepare one AgentResult as JSON; final Activity alone commits the turn."""
    from app.bootstrap import create_runner
    cancellation = cancellation if cancellation is not None else threading.Event()
    with task_lock(task_id, store, cancellation, config):
        generation = store.claim_attempt(task_id)
        result = store.snapshot(task_id, 'result')
        if result is not None:
            return result
        task = store.get(task_id)
        from app.runtime.execution.configuration import restore_workflow_snapshot
        config = restore_workflow_snapshot(task['config_snapshot'], config)
        request_data = task['request']
        allowed = {field.name for field in fields(RunRequest)}
        request = RunRequest(**{key: value for key, value in request_data.items() if key in allowed})
        # Identity is always server-owned; clients cannot redirect records.
        request = RunRequest(**{**asdict(request), 'session_id': task['session_id'], 'user_id': task['user_id']})
        epoch = store.snapshot(task_id, 'business_timestamp', request.started_at, generation=generation)
        state = DurableRunState(task_id, store, generation, cancellation, config)
        runner = create_runner(config=config, event_sink=event_sink)
        runner.memory = _FrozenMemory(runner.memory, store, task_id, generation)
        clock_token = business_timestamp.set(epoch)
        try:
            runner.memory.prime(request, config)
            for event, payload in runner.events(request, cancellation=cancellation, state=state, defer_commit=True):
                if event == 'result':
                    state.check()
                    return store.snapshot(task_id, 'result', asdict(payload), generation=generation)
                if event in {'intent', 'routing', 'execution'}:
                    previous = store.snapshot(task_id, event, payload, generation=generation)
                    if previous != payload:
                        raise DurableReplayError('Saved execution decision changed')
                if payload is not None:
                    store.append_event(task_id, event, payload, generation=generation)
        finally:
            business_timestamp.reset(clock_token)
        raise RuntimeError('Harness produced no result')
