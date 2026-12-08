"""Durable execution admission, fencing, and effect receipts in the chat database.

No database transaction spans provider or tool I/O. The worker holds the task's
single-host file lock before claiming an attempt; the monotonically increasing
generation fences every publication from earlier attempts.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from app.contracts import RunControlError
from app.runtime.storage import chat_store


class TaskNotFound(RuntimeError):
    """The task is missing or is not owned by the caller."""


class TaskConflict(RuntimeError):
    """An identity, immutable input, or state conflicts with existing work."""


class TaskCancelled(RunControlError):
    """Cancellation or deletion fenced this task before publication."""


class TaskStale(RunControlError):
    """An older execution or control generation attempted a mutation."""


class TaskBudgetExceeded(RunControlError):
    """The task's durable budget cannot admit another attempt or call."""


UNSET = object()
ACTIVE_STATUSES = ('queued', 'running', 'waiting_retry', 'cancelling')
TERMINAL_STATUSES = ('completed', 'failed', 'cancelled')
_SAFE_CODE = re.compile(r'^[a-zA-Z0-9_.:-]{1,120}$')


def _json(value):
    # Reuse the strict validator: no coercing tuples, integer keys or NaN.
    chat_store._dump_json_object({'value': value}, 'value')
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))


def _text(value, name):
    if not isinstance(value, str) or not value or len(value) > 1000:
        raise ValueError(f'{name} must be a nonempty string of at most 1000 characters')


def _number(value, name, *, positive=False):
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0 or (positive and value == 0):
        raise ValueError(f'{name} must be a finite {"positive" if positive else "nonnegative"} number')


def _code(value):
    if value is not None and (not isinstance(value, str) or not _SAFE_CODE.fullmatch(value)):
        raise ValueError('error_code must be a short machine-readable code')
    return value


class TaskStore:
    def __init__(self, db_path=None, config=None):
        self.config = config
        self.db_path = Path(db_path or getattr(config, 'chat_db_path', None) or chat_store._DB_PATH).expanduser().resolve()
        chat_store._ensure_schema(db_path=self.db_path)
        with self._connection(write=True) as conn:
            self.ensure_schema(conn)

    @staticmethod
    def ensure_schema(conn):
        # execute (not executescript) preserves a caller's surrounding transaction.
        for sql in (
            '''CREATE TABLE IF NOT EXISTS execution_tasks (
                task_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, session_id TEXT NOT NULL,
                client_request_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                request_json TEXT NOT NULL, config_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('queued','running','waiting_retry','cancelling','completed','failed','cancelled')),
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                generation INTEGER NOT NULL DEFAULT 0, resume_count INTEGER NOT NULL DEFAULT 0,
                resume_requested INTEGER NOT NULL DEFAULT 0, resume_command_id TEXT,
                workflow_run_id TEXT NOT NULL DEFAULT '', submitted_at TEXT,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                calls_used INTEGER NOT NULL DEFAULT 0, seconds_used REAL NOT NULL DEFAULT 0,
                max_calls INTEGER, max_seconds REAL, max_resumes INTEGER NOT NULL DEFAULT 3,
                error_code TEXT, commit_receipt_json TEXT,
                UNIQUE(user_id, client_request_id))''',
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_execution_session_active ON execution_tasks(session_id) WHERE status IN ('queued','running','waiting_retry','cancelling')",
            'CREATE INDEX IF NOT EXISTS idx_execution_session_created ON execution_tasks(session_id,created_at DESC)',
            '''CREATE TABLE IF NOT EXISTS execution_snapshots (
                task_id TEXT NOT NULL, key TEXT NOT NULL, value_json TEXT NOT NULL,
                PRIMARY KEY(task_id,key), FOREIGN KEY(task_id) REFERENCES execution_tasks(task_id))''',
            '''CREATE TABLE IF NOT EXISTS execution_effects (
                task_id TEXT NOT NULL, key TEXT NOT NULL, input_hash TEXT NOT NULL,
                kind TEXT NOT NULL, name TEXT NOT NULL, status TEXT NOT NULL,
                result_json TEXT, attempt INTEGER NOT NULL, generation INTEGER NOT NULL,
                reserved_seconds REAL NOT NULL DEFAULT 0,
                observed_seconds REAL NOT NULL DEFAULT 0, error_code TEXT,
                PRIMARY KEY(task_id,key), FOREIGN KEY(task_id) REFERENCES execution_tasks(task_id))''',
            '''CREATE TABLE IF NOT EXISTS execution_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                event TEXT NOT NULL, data_json TEXT NOT NULL,
                FOREIGN KEY(task_id) REFERENCES execution_tasks(task_id))''',
            'CREATE INDEX IF NOT EXISTS idx_execution_events_task ON execution_events(task_id,id)',
            '''CREATE TABLE IF NOT EXISTS execution_resume_commands (
                task_id TEXT NOT NULL, command_id TEXT NOT NULL, generation INTEGER NOT NULL,
                PRIMARY KEY(task_id,command_id), FOREIGN KEY(task_id) REFERENCES execution_tasks(task_id))''',
        ):
            conn.execute(sql)
        columns = {row[1] for row in conn.execute('PRAGMA table_info(execution_effects)')}
        if 'observed_seconds' not in columns:
            conn.execute('ALTER TABLE execution_effects ADD COLUMN observed_seconds REAL NOT NULL DEFAULT 0')

    @contextmanager
    def _connection(self, *, write=False):
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        try:
            with conn:
                conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _row(conn, task_id, user_id=None):
        row = conn.execute('SELECT * FROM execution_tasks WHERE task_id=?', (task_id,)).fetchone()
        if row is None or (user_id is not None and row['user_id'] != user_id):
            raise TaskNotFound('Task not found')
        if user_id is not None:
            owner = conn.execute('SELECT user_id FROM chat_sessions WHERE session_id=?', (row['session_id'],)).fetchone()
            if owner is None or owner['user_id'] != user_id:
                raise TaskNotFound('Task not found')
        return row

    @staticmethod
    def _decode(row):
        value = dict(row)
        value['request'] = json.loads(value.pop('request_json'))
        value['config_snapshot'] = json.loads(value.pop('config_json'))
        value['commit_receipt'] = json.loads(value.pop('commit_receipt_json') or 'null')
        value['run_id'] = value['task_id']
        value['execution_status'] = value['status']
        value['phase'] = value['status']
        value['cancel_requested'] = bool(value['cancel_requested'])
        value['resume_requested'] = bool(value['resume_requested'])
        return value

    @staticmethod
    def _live(conn, row, generation=None):
        if row['cancel_requested'] or row['status'] in ('cancelling', 'cancelled'):
            raise TaskCancelled('Task was cancelled')
        owner = conn.execute('SELECT user_id FROM chat_sessions WHERE session_id=?', (row['session_id'],)).fetchone()
        deleted = conn.execute('SELECT 1 FROM memory_source_fences WHERE session_id=?', (row['session_id'],)).fetchone()
        if owner is None or owner['user_id'] != row['user_id'] or deleted:
            raise TaskCancelled('Task session was deleted')
        if row['status'] in TERMINAL_STATUSES:
            raise TaskStale('Task is terminal')
        if generation is not None and (type(generation) is not int or row['generation'] != generation):
            raise TaskStale('Task attempt is stale')

    def submit(self, user_id, session_id, client_request_id, request, config_snapshot):
        for name, value in (('user_id', user_id), ('session_id', session_id), ('client_request_id', client_request_id)):
            _text(value, name)
        if type(request) is not dict or type(config_snapshot) is not dict:
            raise ValueError('request and config_snapshot must be JSON objects')
        request_json, config_json = _json(request), _json(config_snapshot)
        identity = {key: value for key, value in request.items() if key != 'started_at'}
        fingerprint = hashlib.sha256(_json({'session_id': session_id, 'request': identity}).encode()).hexdigest()
        max_calls = config_snapshot.get('harness_max_calls')
        max_seconds = config_snapshot.get('harness_run_timeout_seconds')
        if max_calls is not None:
            chat_store._validate_integer(max_calls, 'harness_max_calls', minimum=1)
        if max_seconds is not None:
            _number(max_seconds, 'harness_run_timeout_seconds', positive=True)
        max_resumes = config_snapshot.get('temporal_max_manual_resumes',
                        getattr(self.config, 'temporal_max_manual_resumes',
                            config_snapshot.get('task_max_resumes', getattr(self.config, 'task_max_resumes', 3))))
        chat_store._validate_integer(max_resumes, 'temporal_max_manual_resumes')
        with self._connection(write=True) as conn:
            prior = conn.execute('SELECT * FROM execution_tasks WHERE user_id=? AND client_request_id=?', (user_id, client_request_id)).fetchone()
            if prior is not None:
                if prior['fingerprint'] != fingerprint:
                    raise TaskConflict('Request ID was already used for different input')
                # Deleted sessions cannot be readmitted by replaying an old ID.
                if conn.execute('SELECT 1 FROM memory_source_fences WHERE session_id=?', (session_id,)).fetchone():
                    raise TaskConflict('Session has been deleted')
                return self._decode(self._row(conn, prior['task_id'], user_id))
            if getattr(self.config, 'public_access_mode', 'local') != 'local':
                capacity = getattr(self.config, 'public_max_concurrent_runs', 1)
                chat_store._validate_integer(capacity, 'public_max_concurrent_runs', minimum=1)
                active_count = conn.execute("SELECT COUNT(*) FROM execution_tasks WHERE status IN ('queued','running','waiting_retry','cancelling')").fetchone()[0]
                if active_count >= capacity:
                    raise TaskBudgetExceeded('Active task limit reached')
            try:
                chat_store._claim_session(conn, session_id, user_id, str(request.get('query') or 'New Chat')[:30],
                                          allow_legacy=getattr(self.config, 'public_access_mode', 'local') == 'local')
            except chat_store.SessionOwnershipError as exc:
                raise TaskConflict('Session is unavailable') from exc
            occupied = conn.execute("SELECT 1 FROM execution_tasks WHERE session_id=? AND status IN ('queued','running','waiting_retry','cancelling')", (session_id,)).fetchone()
            if occupied:
                raise TaskConflict('Session already has active work')
            task_id, now = str(uuid4()), chat_store._now()
            conn.execute('''INSERT INTO execution_tasks(task_id,user_id,session_id,client_request_id,fingerprint,
                         request_json,config_json,status,created_at,updated_at,max_calls,max_seconds,max_resumes)
                         VALUES(?,?,?,?,?,?,?,'queued',?,?,?,?,?)''',
                         (task_id, user_id, session_id, client_request_id, fingerprint, request_json, config_json,
                          now, now, max_calls, max_seconds, max_resumes))
            return self._decode(self._row(conn, task_id))

    def get(self, task_id, user_id=None):
        with self._connection() as conn:
            return self._decode(self._row(conn, task_id, user_id))

    def find_request(self, user_id, client_request_id):
        with self._connection() as conn:
            row = conn.execute('SELECT task_id FROM execution_tasks WHERE user_id=? AND client_request_id=?', (user_id, client_request_id)).fetchone()
            return self._decode(self._row(conn, row['task_id'], user_id)) if row is not None else None

    def list_session(self, session_id, user_id):
        with self._connection() as conn:
            owner = conn.execute('SELECT user_id FROM chat_sessions WHERE session_id=?', (session_id,)).fetchone()
            if owner is None or owner['user_id'] != user_id:
                raise TaskNotFound('Session not found')
            return [self._decode(row) for row in conn.execute('SELECT * FROM execution_tasks WHERE session_id=? AND user_id=? ORDER BY created_at DESC,task_id DESC LIMIT 20', (session_id, user_id))]

    def active_tasks(self):
        with self._connection() as conn:
            return [self._decode(row) for row in conn.execute("SELECT * FROM execution_tasks WHERE status IN ('queued','running','waiting_retry','cancelling') ORDER BY created_at,task_id")]

    def mark_started(self, task_id, workflow_run_id=''):
        with self._connection(write=True) as conn:
            row = self._row(conn, task_id)
            if row['status'] in TERMINAL_STATUSES:
                return self._decode(row)
            if row['workflow_run_id'] and workflow_run_id and row['workflow_run_id'] != workflow_run_id:
                raise TaskConflict('Task already belongs to a workflow run')
            conn.execute("UPDATE execution_tasks SET workflow_run_id=CASE WHEN workflow_run_id='' THEN ? ELSE workflow_run_id END, submitted_at=COALESCE(submitted_at,?),updated_at=? WHERE task_id=?", (workflow_run_id, chat_store._now(), chat_store._now(), task_id))
            return self._decode(self._row(conn, task_id))

    def request_cancel(self, task_id, user_id):
        with self._connection(write=True) as conn:
            row = self._row(conn, task_id, user_id)
            if row['status'] not in TERMINAL_STATUSES:
                conn.execute("UPDATE execution_tasks SET cancel_requested=1,status='cancelling',resume_requested=0,updated_at=? WHERE task_id=?", (chat_store._now(), task_id))
            return self._decode(self._row(conn, task_id))

    def set_status(self, task_id, status, *, error_code=None, generation=None):
        if status not in ACTIVE_STATUSES + TERMINAL_STATUSES:
            raise ValueError('Unknown task status')
        _code(error_code)
        with self._connection(write=True) as conn:
            row = self._row(conn, task_id)
            if row['status'] in TERMINAL_STATUSES:
                return self._decode(row)
            if generation is not None and generation != row['generation']:
                raise TaskStale('Task attempt is stale')
            if row['status'] == status:
                return self._decode(row)
            if row['cancel_requested'] and status != 'cancelled':
                return self._decode(row)
            if status == 'completed':
                raise TaskConflict('Completion requires an atomic turn commit')
            increment = int(status == 'waiting_retry' and row['status'] != 'waiting_retry')
            conn.execute('''UPDATE execution_tasks SET status=?,error_code=?,generation=generation+?,
                         cancel_requested=CASE WHEN ? IN ('cancelled','cancelling') THEN 1 ELSE cancel_requested END,
                         resume_requested=CASE WHEN ? IN ('failed','cancelled','waiting_retry') THEN 0 ELSE resume_requested END,
                         updated_at=? WHERE task_id=?''',
                         (status, error_code, increment, status, status, chat_store._now(), task_id))
            if status in ('failed', 'cancelled'):
                chat_store._finish_task_team(conn, row, status)
            return self._decode(self._row(conn, task_id))

    def request_resume(self, task_id, user_id, expected_generation, command_id):
        _text(command_id, 'command_id')
        chat_store._validate_integer(expected_generation, 'expected_generation')
        with self._connection(write=True) as conn:
            row = self._row(conn, task_id, user_id)
            prior = conn.execute('SELECT generation FROM execution_resume_commands WHERE task_id=? AND command_id=?', (task_id, command_id)).fetchone()
            if prior is not None:
                if prior['generation'] != expected_generation:
                    raise TaskConflict('Command ID was already used for another generation')
                return self._decode(row)
            self._live(conn, row)
            if row['generation'] != expected_generation:
                raise TaskStale('Continue generation is stale')
            accepted = conn.execute('SELECT 1 FROM execution_resume_commands WHERE task_id=? AND generation=?', (task_id, expected_generation)).fetchone()
            if row['status'] != 'waiting_retry' or accepted:
                raise TaskConflict('Task is not waiting for Continue')
            if row['resume_count'] >= row['max_resumes']:
                raise TaskBudgetExceeded('Continue limit reached')
            conn.execute('INSERT INTO execution_resume_commands(task_id,command_id,generation) VALUES(?,?,?)', (task_id, command_id, expected_generation))
            conn.execute('UPDATE execution_tasks SET resume_count=resume_count+1,resume_requested=1,resume_command_id=?,updated_at=? WHERE task_id=?', (command_id, chat_store._now(), task_id))
            return self._decode(self._row(conn, task_id))

    def ack_resume(self, task_id, command_id):
        with self._connection(write=True) as conn:
            self._row(conn, task_id)
            conn.execute('UPDATE execution_tasks SET resume_requested=0 WHERE task_id=? AND resume_command_id=?', (task_id, command_id))

    def claim_attempt(self, task_id):
        with self._connection(write=True) as conn:
            row = self._row(conn, task_id)
            self._live(conn, row)
            conn.execute("UPDATE execution_tasks SET generation=generation+1,status='running',error_code=NULL,resume_requested=0,resume_command_id=NULL,updated_at=? WHERE task_id=?", (chat_store._now(), task_id))
            return row['generation'] + 1

    def assert_live(self, task_id, generation=None):
        with self._connection() as conn:
            self._live(conn, self._row(conn, task_id), generation)

    def snapshot(self, task_id, key, value=UNSET, generation=None):
        _text(key, 'snapshot key')
        serialized = _json(value) if value is not UNSET else None
        with self._connection(write=value is not UNSET) as conn:
            row = self._row(conn, task_id)
            if value is not UNSET:
                self._live(conn, row, generation)
                conn.execute('INSERT OR IGNORE INTO execution_snapshots(task_id,key,value_json) VALUES(?,?,?)', (task_id, key, serialized))
            saved = conn.execute('SELECT value_json FROM execution_snapshots WHERE task_id=? AND key=?', (task_id, key)).fetchone()
            return json.loads(saved['value_json']) if saved is not None else None

    def peek_effect(self, task_id, key, *, generation):
        """Inspect one next effect for admission without exposing its payload.

        This is advisory only; begin_effect remains the atomic replay/admission
        boundary. A stale or cancelled attempt cannot inspect task receipts.
        """
        _text(key, 'key')
        with self._connection() as conn:
            self._live(conn, self._row(conn, task_id), generation)
            row = conn.execute('SELECT status,input_hash FROM execution_effects WHERE task_id=? AND key=?',
                               (task_id, key)).fetchone()
            return dict(row) if row is not None else None

    def begin_effect(self, task_id, key, input_hash, kind, name, *, generation, max_calls, max_seconds, reserve_seconds=0):
        for field, value in (('key', key), ('input_hash', input_hash), ('kind', kind), ('name', name)):
            _text(value, field)
        chat_store._validate_integer(max_calls, 'max_calls', minimum=1)
        _number(max_seconds, 'max_seconds', positive=True)
        _number(reserve_seconds, 'reserve_seconds')
        with self._connection(write=True) as conn:
            row = self._row(conn, task_id)
            self._live(conn, row, generation)
            effect = conn.execute('SELECT * FROM execution_effects WHERE task_id=? AND key=?', (task_id, key)).fetchone()
            if effect is not None:
                if (effect['input_hash'], effect['kind'], effect['name']) != (input_hash, kind, name):
                    raise TaskConflict('Effect replay input diverged')
                if effect['status'] == 'completed':
                    return {'cached': True, 'result': json.loads(effect['result_json']), 'attempt': effect['attempt'], 'calls_used': row['calls_used'], 'seconds_used': row['seconds_used']}
                if effect['status'] == 'pending' and effect['generation'] == generation:
                    raise TaskConflict('Effect is already pending in this attempt')
            call_limit = min(max_calls, row['max_calls']) if row['max_calls'] is not None else max_calls
            time_limit = min(max_seconds, row['max_seconds']) if row['max_seconds'] is not None else max_seconds
            if row['calls_used'] >= call_limit or row['seconds_used'] >= time_limit or row['seconds_used'] + reserve_seconds > time_limit:
                raise TaskBudgetExceeded('Task call or work-time budget exceeded')
            attempt = effect['attempt'] + 1 if effect is not None else 1
            conn.execute('''INSERT INTO execution_effects(task_id,key,input_hash,kind,name,status,attempt,generation,reserved_seconds)
                         VALUES(?,?,?,?,?,'pending',?,?,?) ON CONFLICT(task_id,key) DO UPDATE SET
                         status='pending',attempt=excluded.attempt,generation=excluded.generation,
                         reserved_seconds=excluded.reserved_seconds,observed_seconds=0,error_code=NULL''',
                         (task_id, key, input_hash, kind, name, attempt, generation, reserve_seconds))
            conn.execute('UPDATE execution_tasks SET calls_used=calls_used+1,seconds_used=seconds_used+?,max_calls=?,max_seconds=?,updated_at=? WHERE task_id=?',
                         (reserve_seconds, call_limit, time_limit, chat_store._now(), task_id))
            return {'cached': False, 'result': None, 'attempt': attempt, 'calls_used': row['calls_used'] + 1, 'seconds_used': row['seconds_used'] + reserve_seconds}

    def checkpoint_effect(self, task_id, key, *, generation, elapsed_seconds,
                          reserve_tail_seconds, max_seconds):
        """Persist observed active work plus a bounded unobserved heartbeat tail.

        The reporter must run throughout the external operation. A killed worker
        leaves its latest reservation charged; claiming a new attempt never
        refunds it. Live checkpoints only increase reservations. Settlement can
        refund the unconsumed tail, but cannot erase already observed work.
        """
        _number(elapsed_seconds, 'elapsed_seconds')
        _number(reserve_tail_seconds, 'reserve_tail_seconds')
        _number(max_seconds, 'max_seconds', positive=True)
        exhausted = False
        with self._connection(write=True) as conn:
            row = self._row(conn, task_id)
            self._live(conn, row, generation)
            effect = conn.execute('SELECT * FROM execution_effects WHERE task_id=? AND key=?', (task_id, key)).fetchone()
            if effect is None or effect['generation'] != generation:
                raise TaskStale('Effect reservation is stale')
            limit = min(max_seconds, row['max_seconds']) if row['max_seconds'] is not None else max_seconds
            reserved = effect['reserved_seconds']
            used = row['seconds_used']
            if effect['status'] == 'pending':
                observed = max(elapsed_seconds, effect['observed_seconds'])
                # Other effects' completed work and pending reservations keep
                # their allocation. No checkpoint borrows or resets that time.
                capacity = max(0, limit - used + reserved)
                next_reserved = max(reserved, min(observed + reserve_tail_seconds, capacity))
                used += next_reserved - reserved
                reserved = next_reserved
                conn.execute('UPDATE execution_effects SET reserved_seconds=?,observed_seconds=? WHERE task_id=? AND key=?',
                             (reserved, observed, task_id, key))
                conn.execute('UPDATE execution_tasks SET seconds_used=?,max_seconds=?,updated_at=? WHERE task_id=?',
                             (used, limit, chat_store._now(), task_id))
                exhausted = observed >= capacity
            result = {'seconds_used': used, 'reserved_seconds': reserved,
                      'remaining_seconds': max(0, limit - used)}
        # Usage must survive the budget exception instead of rolling back with
        # the transaction that detected it.
        if exhausted:
            raise TaskBudgetExceeded('Task work-time budget exceeded')
        return result

    def finish_effect(self, task_id, key, input_hash, result, *, generation, elapsed_seconds=0):
        serialized = _json(result)
        _number(elapsed_seconds, 'elapsed_seconds')
        with self._connection(write=True) as conn:
            self._live(conn, self._row(conn, task_id), generation)
            effect = conn.execute('SELECT * FROM execution_effects WHERE task_id=? AND key=?', (task_id, key)).fetchone()
            if effect is None or effect['input_hash'] != input_hash:
                raise TaskConflict('Effect reservation is missing or input diverged')
            if effect['status'] == 'completed':
                if effect['result_json'] != serialized:
                    raise TaskConflict('Effect result is immutable')
                return json.loads(effect['result_json'])
            if effect['generation'] != generation or effect['status'] != 'pending':
                raise TaskStale('Effect reservation is stale')
            elapsed_seconds = max(elapsed_seconds, effect['observed_seconds'])
            conn.execute("UPDATE execution_effects SET status='completed',result_json=?,reserved_seconds=?,observed_seconds=? WHERE task_id=? AND key=?", (serialized, elapsed_seconds, elapsed_seconds, task_id, key))
            conn.execute('UPDATE execution_tasks SET seconds_used=MAX(0,seconds_used+?),updated_at=? WHERE task_id=?', (elapsed_seconds - effect['reserved_seconds'], chat_store._now(), task_id))
            return result

    def fail_effect(self, task_id, key, *, generation, error_code, elapsed_seconds=0):
        _code(error_code)
        _number(elapsed_seconds, 'elapsed_seconds')
        with self._connection(write=True) as conn:
            self._live(conn, self._row(conn, task_id), generation)
            effect = conn.execute('SELECT * FROM execution_effects WHERE task_id=? AND key=?', (task_id, key)).fetchone()
            if effect is None or effect['generation'] != generation:
                raise TaskStale('Effect reservation is stale')
            if effect['status'] != 'pending':
                return
            elapsed_seconds = max(elapsed_seconds, effect['observed_seconds'])
            conn.execute("UPDATE execution_effects SET status='failed',error_code=?,reserved_seconds=?,observed_seconds=? WHERE task_id=? AND key=?", (error_code, elapsed_seconds, elapsed_seconds, task_id, key))
            conn.execute('UPDATE execution_tasks SET seconds_used=MAX(0,seconds_used+?),updated_at=? WHERE task_id=?', (elapsed_seconds - effect['reserved_seconds'], chat_store._now(), task_id))

    def append_event(self, task_id, kind, payload, *, generation=None):
        _text(kind, 'event kind')
        if type(payload) is not dict:
            raise ValueError('Event data must be a JSON object')
        serialized = _json(payload)
        if len(serialized.encode('utf-8')) > 16384:
            raise ValueError('Event data exceeds the progress limit')
        with self._connection(write=True) as conn:
            row = self._row(conn, task_id)
            self._live(conn, row, generation)
            cursor = conn.execute('INSERT INTO execution_events(task_id,event,data_json) VALUES(?,?,?)', (task_id, kind, serialized)).lastrowid
            conn.execute('DELETE FROM execution_events WHERE task_id=? AND id NOT IN (SELECT id FROM execution_events WHERE task_id=? ORDER BY id DESC LIMIT 200)', (task_id, task_id))
            return cursor

    def events(self, task_id, after=0):
        chat_store._validate_integer(after, 'after')
        with self._connection() as conn:
            self._row(conn, task_id)
            return [{'id': row['id'], 'event': row['event'], 'data': json.loads(row['data_json'])}
                    for row in conn.execute('SELECT id,event,data_json FROM execution_events WHERE task_id=? AND id>? ORDER BY id', (task_id, after))]

    @staticmethod
    def fence_session(conn, session_id):
        """Fence running tasks and remove private payloads in the deletion transaction."""
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_tasks'").fetchone():
            return
        conn.execute("""UPDATE execution_tasks SET cancel_requested=1,
                     status=CASE WHEN status IN ('queued','running','waiting_retry','cancelling') THEN 'cancelling' ELSE status END,
                     generation=generation+1,resume_requested=0,error_code='session_deleted',
                     request_json='{}',config_json='{}',commit_receipt_json=NULL,updated_at=? WHERE session_id=?""", (chat_store._now(), session_id))
        for table in ('execution_snapshots', 'execution_effects', 'execution_events'):
            conn.execute(f'DELETE FROM {table} WHERE task_id IN (SELECT task_id FROM execution_tasks WHERE session_id=?)', (session_id,))
