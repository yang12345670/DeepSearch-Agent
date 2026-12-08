"""Independent short-lock SQLite outbox and serialized full-document REST export.

The official Opik REST contract is POST v1/private/{traces,spans}/batch.
Each request contains complete documents, never a create/patch dependency.
No imports from task storage or Temporal, and no business operations are retried.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
import urllib.error
import urllib.request


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


class Outbox:
    def __init__(self, config):
        self.config = config
        self.path = Path(config.opik_outbox_path).expanduser().absolute()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Create privately before SQLite creates auxiliary files.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        self._connection_lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), timeout=0.025, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self.connection() as connection:
            connection.execute('PRAGMA journal_mode=WAL')
            connection.execute('''CREATE TABLE IF NOT EXISTS telemetry_runs (
                run_id TEXT PRIMARY KEY, trace_id TEXT NOT NULL UNIQUE)''')
            connection.execute('''CREATE TABLE IF NOT EXISTS telemetry_records (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, trace_id TEXT NOT NULL DEFAULT '', document TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1, exported_version INTEGER NOT NULL DEFAULT 0,
                failures INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '')''')
            columns = {row[1] for row in connection.execute('PRAGMA table_info(telemetry_records)')}
            if 'trace_id' not in columns:
                connection.execute("ALTER TABLE telemetry_records ADD COLUMN trace_id TEXT NOT NULL DEFAULT ''")
                connection.execute("UPDATE telemetry_records SET trace_id=coalesce(json_extract(document,'$.trace_id'),id)")
            connection.execute('CREATE INDEX IF NOT EXISTS telemetry_record_trace ON telemetry_records(trace_id,kind)')
        self.dropped = 0
        self.errors = 0
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self._loop, name='opik-export', daemon=True)
        self.thread.start()

    @contextmanager
    def connection(self):
        # Never hold this bounded lock during network I/O. Persistent connections
        # also avoid concurrent SQLite WAL open/close mutex races on macOS.
        if not self._connection_lock.acquire(timeout=0.025):
            raise sqlite3.OperationalError('telemetry_busy')
        try:
            with self._db:
                yield self._db
        finally:
            self._connection_lock.release()

    def _write(self, connection, kind, document):
        previous = connection.execute('SELECT document,version FROM telemetry_records WHERE id=?', (document['id'],)).fetchone()
        if previous is None:
            count = connection.execute('SELECT count(*) FROM telemetry_records WHERE version>exported_version').fetchone()[0]
            if count >= int(getattr(self.config, 'opik_max_pending_records', 10000)):
                self.dropped += 1
                return False
        updated = timestamp()
        if previous:
            old = json.loads(previous['document']).get('last_updated_at', '')
            if updated <= old:
                updated = (datetime.fromisoformat(old) + timedelta(microseconds=1)).isoformat(timespec='microseconds')
        document['last_updated_at'] = updated
        serialized = json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        connection.execute('''INSERT INTO telemetry_records(id,kind,trace_id,document) VALUES(?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET document=excluded.document,version=version+1,next_attempt=0''',
            (document['id'], kind, document.get('trace_id', document['id']), serialized))
        self.wake.set()
        return True

    def put(self, kind, document):
        try:
            with self.connection() as connection:
                connection.execute('BEGIN IMMEDIATE')
                return self._write(connection, kind, document)
        except Exception:
            self.errors += 1
            return False

    def ensure_run(self, run_id, document):
        try:
            with self.connection() as connection:
                connection.execute('BEGIN IMMEDIATE')
                row = connection.execute('SELECT r.document FROM telemetry_runs m JOIN telemetry_records r ON r.id=m.trace_id WHERE m.run_id=?', (run_id,)).fetchone()
                if row:
                    existing = json.loads(row['document'])
                    if 'end_time' not in existing:
                        existing['metadata'].update(document['metadata'])
                        for name in ('input', 'thread_id'):
                            if name in document:
                                existing[name] = document[name]
                        existing.pop('error_info', None)
                        self._write(connection, 'traces', existing)
                    return existing
                if not self._write(connection, 'traces', document):
                    return None
                connection.execute('INSERT INTO telemetry_runs(run_id,trace_id) VALUES(?,?)', (run_id, document['id']))
                return document
        except Exception:
            self.errors += 1
            return None

    def close_orphans(self, trace_id):
        try:
            with self.connection() as connection:
                connection.execute('BEGIN IMMEDIATE')
                rows = connection.execute("SELECT document FROM telemetry_records WHERE trace_id=? AND kind='spans' AND json_extract(document,'$.end_time') IS NULL", (trace_id,)).fetchall()
                for row in rows:
                    document = json.loads(row['document'])
                    document['end_time'] = timestamp()
                    document.setdefault('metadata', {})['status'] = 'interrupted'
                    document['error_info'] = {'exception_type': 'ExecutionInterrupted', 'traceback': ''}
                    self._write(connection, 'spans', document)
        except Exception:
            self.errors += 1

    def update_run(self, run_id, *, status, output=None, metadata=None, error_type=None, terminal=False):
        try:
            with self.connection() as connection:
                connection.execute('BEGIN IMMEDIATE')
                row = connection.execute('SELECT r.document FROM telemetry_runs m JOIN telemetry_records r ON r.id=m.trace_id WHERE m.run_id=?', (run_id,)).fetchone()
                if not row:
                    return
                document = json.loads(row['document'])
                # A stale activity must not reopen a committed/cancelled trace.
                if 'end_time' in document:
                    return
                document['metadata'].update(metadata or {})
                document['metadata']['status'] = status
                if output is not None:
                    document['output'] = output
                if terminal:
                    document['end_time'] = timestamp()
                    if error_type:
                        document['error_info'] = {'exception_type': error_type, 'traceback': ''}
                    try:
                        self._dashboard_metrics(connection, document)
                    except Exception:
                        # Optional aggregates must not hide the final trace.
                        self.errors += 1
                self._write(connection, 'traces', document)
        except Exception:
            self.errors += 1

    def _dashboard_metrics(self, connection, document):
        from .metrics import dashboard_metrics
        spans = [json.loads(row[0]) for row in connection.execute(
            "SELECT document FROM telemetry_records WHERE trace_id=? AND kind='spans'",
            (document['id'],))]
        projection = dashboard_metrics(document, spans)
        if projection['metadata']:
            document.setdefault('metadata', {}).update(projection['metadata'])
            document['_dashboard_scores'] = projection['scores']

    def backfill_dashboard_metrics(self):
        """Derive metrics from existing final receipts without rerunning tasks."""
        changed = 0
        # One short transaction per root, sharing the regular export queue.
        with self.connection() as connection:
            ids = [row[0] for row in connection.execute(
                "SELECT id FROM telemetry_records WHERE kind='traces' AND json_extract(document,'$.end_time') IS NOT NULL")]
        for identity in ids:
            with self.connection() as connection:
                connection.execute('BEGIN IMMEDIATE')
                row = connection.execute('SELECT document FROM telemetry_records WHERE id=?', (identity,)).fetchone()
                if row is None:
                    continue
                document = json.loads(row[0])
                before = json.dumps(document, sort_keys=True)
                self._dashboard_metrics(connection, document)
                if before != json.dumps(document, sort_keys=True):
                    changed += bool(self._write(connection, 'traces', document))
        return changed

    def lookup(self, run_id):
        try:
            with self.connection() as connection:
                row = connection.execute('SELECT r.document FROM telemetry_runs m JOIN telemetry_records r ON r.id=m.trace_id WHERE m.run_id=?', (run_id,)).fetchone()
                if row:
                    document = json.loads(row['document'])
                    return {'run_id': run_id, 'trace_id': document['id'],
                            'project_name': document['project_name'], 'status': document['metadata']['status']}
        except Exception:
            self.errors += 1
        return None

    def snapshot(self):
        result = {'enabled': True, 'pending': 0, 'records': 0, 'traces': 0,
                  'export_failures': 0, 'storage_errors': self.errors, 'dropped': self.dropped}
        try:
            with self.connection() as connection:
                row = connection.execute('SELECT count(*) AS records,coalesce(sum(version>exported_version),0) AS pending,coalesce(sum(failures),0) AS failures FROM telemetry_records').fetchone()
                result.update(records=row['records'], pending=row['pending'], export_failures=row['failures'],
                              traces=connection.execute('SELECT count(*) FROM telemetry_runs').fetchone()[0])
        except Exception:
            result['storage_errors'] += 1
        return result

    def pending_runs(self):
        try:
            with self.connection() as connection:
                rows = connection.execute("SELECT m.run_id,r.document FROM telemetry_runs m JOIN telemetry_records r ON r.id=m.trace_id WHERE json_extract(r.document,'$.end_time') IS NULL ORDER BY m.rowid LIMIT 1000").fetchall()
                return [{'run_id': row['run_id'], 'status': json.loads(row['document'])['metadata']['status'],
                         'durable': bool(json.loads(row['document'])['metadata'].get('durable'))} for row in rows]
        except Exception:
            self.errors += 1
            return []

    def _send(self, kind, documents, timeout):
        endpoint = str(self.config.opik_url_override).rstrip('/') + '/v1/private/'
        headers = {'Content-Type': 'application/json'}
        key = getattr(self.config, 'opik_api_key', '')
        workspace = getattr(self.config, 'opik_workspace', '')
        if key:
            headers['Authorization'] = key
        if workspace:
            headers['Comet-Workspace'] = workspace
        # Redirects must never forward credentials to a different host.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        # Do not inherit ambient proxy credentials or system proxy discovery.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        payloads, scores = [], []
        for document in documents:
            payloads.append({key: value for key, value in document.items() if key != '_dashboard_scores'})
            if kind == 'traces':
                scores.extend({'id': document['id'], 'project_name': document['project_name'],
                               'source': 'sdk', **score} for score in document.get('_dashboard_scores', []))
        requests = [('POST', kind + '/batch', {kind: payloads})]
        if scores:
            # Trace exists first. Both endpoints upsert, so retrying after a
            # lost response never duplicates a task or its deterministic score.
            requests.append(('PUT', 'traces/feedback-scores', {'scores': scores}))
        deadline = time.monotonic() + timeout
        for method, path, payload in requests:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('export_timeout')
            request = urllib.request.Request(endpoint + path,
                data=json.dumps(payload, ensure_ascii=False).encode(), headers=headers, method=method)
            with opener.open(request, timeout=remaining) as response:
                if not 200 <= response.status < 300:
                    raise RuntimeError('export_rejected')

    def export_once(self, *, force=False, timeout=None):
        """Returns false on lock contention/failure; never exposes response bodies."""
        lock_fd = None
        try:
            lock_fd = os.open(str(self.path) + '.export.lock', os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.connection() as connection:
                rows = connection.execute('''SELECT * FROM telemetry_records WHERE version>exported_version
                    AND (? OR next_attempt<=?) ORDER BY CASE kind WHEN 'traces' THEN 0 ELSE 1 END,rowid LIMIT 32''',
                    (int(force), time.time())).fetchall()
            if not rows:
                return True
            kind = rows[0]['kind']
            rows = [row for row in rows if row['kind'] == kind]
            duration = float(getattr(self.config, 'opik_export_timeout_seconds', 3))
            if timeout is not None:
                duration = min(duration, timeout)
            try:
                self._send(kind, [json.loads(row['document']) for row in rows], max(0.01, duration))
            except Exception as error:
                code = 'http_' + str(error.code) if isinstance(error, urllib.error.HTTPError) else type(error).__name__
                with self.connection() as connection:
                    for row in rows:
                        delay = min(300, 2 ** min(row['failures'], 8))
                        connection.execute('UPDATE telemetry_records SET failures=failures+1,next_attempt=?,last_error=? WHERE id=?',
                                           (time.time() + delay, code, row['id']))
                return False
            with self.connection() as connection:
                for row in rows:
                    connection.execute('UPDATE telemetry_records SET exported_version=MAX(exported_version,?),last_error=\'\' WHERE id=?',
                                       (row['version'], row['id']))
            return True
        except BlockingIOError:
            return None
        except Exception:
            return False
        finally:
            if lock_fd is not None:
                os.close(lock_fd)

    def _loop(self):
        try:
            while not self.stop.is_set():
                self.wake.wait(max(0.1, float(getattr(self.config, 'opik_export_poll_seconds', 2))))
                self.wake.clear()
                if not self.stop.is_set():
                    self.export_once()
        finally:
            with self._connection_lock:
                self._db.close()

    def flush(self, timeout_seconds):
        deadline = time.monotonic() + max(0, float(timeout_seconds))
        while time.monotonic() < deadline:
            if not self.snapshot()['pending']:
                break
            outcome = self.export_once(force=True, timeout=deadline - time.monotonic())
            if outcome is False:
                break
            if outcome is None:
                # Other process/thread may be exporting; bounded retry here only.
                time.sleep(min(0.025, max(0, deadline - time.monotonic())))
        return self.snapshot()

    def close(self):
        self.stop.set()
        self.wake.set()
        self.thread.join(timeout=min(1, float(getattr(self.config, 'opik_export_timeout_seconds', 3)) + 0.1))
