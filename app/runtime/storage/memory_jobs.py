"""Durable incremental memory work and the SQLite side of Wiki commit guards.

This module deliberately has no application-settings import. Every database path
is explicit, allowing recovery and offline verification without production state.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from app.contracts.collaboration import strip_collaboration_metadata

CATEGORIES = ('preferences', 'background', 'interests', 'projects', 'research', 'experience')


class MemorySourceInvalid(PermissionError):
    """Evidence was deleted, is unowned, or is not an exact original excerpt."""


class MemoryPolicyChanged(PermissionError):
    """An automatic operation was prepared under an obsolete learning policy."""


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def _epoch(value):
    if isinstance(value, (float, int)):
        return float(value)
    return datetime.fromisoformat(value).timestamp()


# Do not send credentials to extraction or store them as visible evidence.
_SECRET = re.compile(r"(?i)(?:(?:\b(?:api[_ -]?key|password|passwd|secret|access[_ -]?token)\b|密码|密钥)[\"']?\s*(?:is|是|[:=])\s*\S+|\bsk-[A-Za-z0-9_-]{12,}|\bAKIA[A-Z0-9]{16})")


def _safe_excerpt(text):
    return isinstance(text, str) and not _SECRET.search(text)


def _archive_source_spans(text):
    """Original body offsets, excluding only our complete presentation comments."""
    spans = []
    cursor = 0
    for match in re.finditer(r'<!--(?:CITATIONS|CHAT_METADATA):[\s\S]*?-->', text):
        if text[cursor:match.start()].strip():
            spans.append((cursor, match.start()))
        cursor = match.end()
    if text[cursor:].strip():
        spans.append((cursor, len(text)))
    return spans


def _user_source_spans(text, category='background'):
    """Use complete-original grammar, never infer attribution from a page."""
    from app.harness.memory.category_registry import TEMPORARY, safe_clause_spans
    if TEMPORARY.search(text):
        return []
    if category == 'preferences':
        from app.harness.memory.profile import _safe_clause_spans
        return _safe_clause_spans(text, durable_only=False)
    return safe_clause_spans(text)


def _span_covered(text, start, end, spans):
    cursor = start
    for left, right in spans:
        if right <= cursor or left >= end:
            continue
        if left > cursor and text[cursor:min(left, end)].strip():
            return False
        cursor = min(end, max(cursor, right))
        if cursor == end:
            return True
    return not text[cursor:end].strip()


def _eligible_page_ranges(text, start, end, spans):
    """Group complete eligible clauses without rejoining across masked text."""
    ranges = []
    for left, right in spans:
        if left < start or right > end:
            continue
        if ranges and not text[ranges[-1][1]:left].strip():
            ranges[-1][1] = right
        else:
            ranges.append([left, right])
    return ranges


def _semantic_page_boundary(text, kind):
    """Return a complete-unit boundary, never truncate a sentence or JSON scalar.

    User prose is eligible only without context that could turn an isolated
    self-statement into a quotation, hypothetical, correction or negation.
    Unsafe single bodies stay visible as failed work rather than become a
    misleading standalone statement.
    """
    if kind == 'user':
        contextual = re.compile(r"(?i)\b(?:not|no|never|cannot|hypothetical|quoted?|example|fictional|pretend|false|ignore|retract|correction|temporary|unless|assuming|however|but|if)\b|n['’]t\b|this (?:time|turn|task)|for now|不是|并非|不要|不应|仅|这次|本次|假设|举例|引用|引述|撤回|更正|原文|文档|上述|前文|以上")
        if contextual.search(text) or any(marker in text for marker in ('"', '“', '”', '`', '~~~', '\n>', '<document', '<quote')):
            return None
    if kind == 'tool':
        # Tool text is persisted JSON. Split at completed object/array values,
        # retaining exact raw syntax instead of reserializing a fabricated quote.
        candidates = []
        quoted = escaped = False
        previous = ''
        for position, char in enumerate(text):
            if quoted:
                if escaped: escaped = False
                elif char == '\\': escaped = True
                elif char == '"': quoted = False
                continue
            if char == '"': quoted = True
            elif char == ',' and previous in ('}', ']'):
                candidates.append(position + 1)
            if not char.isspace(): previous = char
    else:
        candidates = []
        for match in re.finditer(r'(?:[.!?]\s+|[。！？]\s*|\n\s*\n)', text):
            prefix = text[:match.start()+1]
            if re.search(r'(?i)\b(?:Mr|Mrs|Ms|Dr|Prof|etc|[A-Z])\.$', prefix):
                continue
            candidates.append(match.end())
    candidates = [offset for offset in candidates if 0 < offset < len(text)]
    return min(candidates, key=lambda offset: abs(offset-len(text)/2)) if candidates else None


class MemoryJobStore:
    def __init__(self, db_path, config=None):
        self.db_path = Path(db_path)
        self.config = config
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as conn:
            self.ensure_schema(conn)

    def _get(self, name, default):
        return getattr(self.config, name, default)

    @contextmanager
    def _connection(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def ensure_schema(conn):
        # execute, never executescript: callers may already be in chat commit.
        statements = [
            '''CREATE TABLE IF NOT EXISTS memory_source_fences (
                owner TEXT NOT NULL, session_id TEXT NOT NULL, deleted_at REAL NOT NULL,
                PRIMARY KEY(owner,session_id))''',
            '''CREATE TABLE IF NOT EXISTS memory_policy_epochs (
                owner TEXT NOT NULL, category TEXT NOT NULL, epoch INTEGER NOT NULL,
                enabled INTEGER NOT NULL, PRIMARY KEY(owner,category))''',
            '''CREATE TABLE IF NOT EXISTS memory_jobs (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, session_id TEXT,
                kind TEXT NOT NULL, status TEXT NOT NULL, payload_json TEXT NOT NULL,
                policy_json TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                due_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                lease_until REAL, worker_id TEXT, lease_token TEXT, error TEXT,
                result_json TEXT, progress_json TEXT NOT NULL DEFAULT '{}')''',
            'CREATE INDEX IF NOT EXISTS idx_memory_jobs_due ON memory_jobs(status,due_at,lease_until)',
            'CREATE INDEX IF NOT EXISTS idx_memory_jobs_session ON memory_jobs(owner,session_id,kind,status,created_at)',
            '''CREATE TABLE IF NOT EXISTS memory_activity (
                id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, event TEXT NOT NULL,
                item_id TEXT, revision TEXT, details_json TEXT NOT NULL, created_at REAL NOT NULL)''',
            '''CREATE TABLE IF NOT EXISTS memory_turn_events (
                owner TEXT NOT NULL, session_id TEXT NOT NULL, run_id TEXT NOT NULL,
                job_id TEXT NOT NULL, PRIMARY KEY(owner,session_id,run_id))''',
        ]
        for sql in statements:
            conn.execute(sql)

    @property
    def automatic_learning_enabled(self):
        # The deployment switch governs local and authenticated public use.
        # Background work keeps its own budgets and per-owner/category policy.
        return bool(self._get('memory_auto_learning_enabled', True))

    def _policy(self, conn, owner):
        policy = {key: {'epoch': 0, 'enabled': True} for key in ('*', *CATEGORIES)}
        policy['*']['enabled'] = self.automatic_learning_enabled
        for row in conn.execute('SELECT category,epoch,enabled FROM memory_policy_epochs WHERE owner=?', (owner,)):
            policy[row['category']] = {'epoch': row['epoch'], 'enabled': bool(row['enabled'])}
        # A persisted owner preference cannot override deployment policy.
        if not self.automatic_learning_enabled:
            policy['*']['enabled'] = False
        return policy

    def policy(self, owner):
        with self._connection() as conn:
            return self._policy(conn, owner)

    def set_policy(self, owner, category, enabled):
        if category not in ('*', *CATEGORIES) or type(enabled) is not bool:
            raise ValueError('Invalid learning category or enabled flag')
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('''INSERT INTO memory_policy_epochs(owner,category,epoch,enabled) VALUES(?,?,1,?)
                ON CONFLICT(owner,category) DO UPDATE SET epoch=epoch+1,enabled=excluded.enabled''',
                (owner, category, int(enabled)))
            self.add_activity(owner, 'policy_changed', details={'category': category, 'enabled': enabled}, conn=conn)
            return self._policy(conn, owner)

    def source_valid(self, owner, session_id):
        with self._connection() as conn:
            return not conn.execute('SELECT 1 FROM memory_source_fences WHERE session_id=?', (session_id,)).fetchone()

    def validate_guards(self, conn, owner, evidence, policy_epochs=None):
        policy = self._policy(conn, owner)
        if policy_epochs is not None:
            for category, expected in policy_epochs.items():
                current = policy.get(category, {'epoch': 0, 'enabled': True})
                epoch = expected.get('epoch', 0) if isinstance(expected, dict) else expected
                # Disabled categories in a snapshot are omitted from automatic proposals.
                was_enabled = expected.get('enabled', True) if isinstance(expected, dict) else True
                if current['epoch'] != epoch or not was_enabled or not current['enabled']:
                    raise MemoryPolicyChanged('Learning policy changed while work was in progress')
            if not policy['*']['enabled']:
                raise MemoryPolicyChanged('Automatic learning is disabled')
        for raw in evidence or []:
            item = raw.model_dump() if hasattr(raw, 'model_dump') else raw
            session = item.get('session_id')
            if not session:
                if item.get('kind') in ('user', 'tool', 'archive'):
                    raise MemorySourceInvalid('Original evidence requires a session')
                continue
            if conn.execute('SELECT 1 FROM memory_source_fences WHERE session_id=?', (session,)).fetchone():
                raise MemorySourceInvalid('Source session has been deleted')
            row = conn.execute('SELECT user_id FROM chat_sessions WHERE session_id=?', (session,)).fetchone()
            if row is None or row['user_id'] != owner:
                raise MemorySourceInvalid('Source session is not owned')
            if 'kind' not in item:
                continue  # Internal session fence marker; never an extraction source.
            kind, quote, source = item.get('kind'), item.get('quote', ''), None
            source_run = None
            if kind == 'user':
                row = conn.execute('SELECT role,content,run_id FROM chat_messages WHERE session_id=? AND id=?',
                                   (session, item.get('message_id'))).fetchone()
                if row and row['role'] == 'user': source, source_run = row['content'], row['run_id']
            elif kind == 'tool':
                source_id = item.get('id', '').removeprefix('tool:')
                row = conn.execute('SELECT result_json,run_id FROM chat_tool_results WHERE session_id=? AND id=?', (session, source_id)).fetchone()
                if row: source, source_run = row['result_json'], row['run_id']
            elif kind == 'archive':
                source_id = item.get('id', '').removeprefix('archive:')
                row = conn.execute('SELECT answer,run_id FROM research_archives WHERE session_id=? AND id=?', (session, source_id)).fetchone()
                if row: source, source_run = row['answer'], row['run_id']
            start, end = item.get('source_start'), item.get('source_end')
            if start is not None or end is not None:
                if (source is None or type(start) is not int or type(end) is not int
                        or not 0 <= start < end <= len(source) or source[start:end] != quote):
                    raise MemorySourceInvalid('Source page does not match its original offsets')
                if kind == 'user':
                    categories = [key for key in (policy_epochs or {}) if key != '*']
                    category = categories[0] if len(categories) == 1 else 'background'
                    if not _span_covered(source, start, end, _user_source_spans(source, category)):
                        raise MemorySourceInvalid('Source page lost original attribution or scope')
                elif kind == 'archive' and not _span_covered(source, start, end, _archive_source_spans(source)):
                    raise MemorySourceInvalid('Archive page includes presentation metadata')
            if (source is None or not quote or quote not in source or not _safe_excerpt(quote)
                    or (item.get('run_id') and item['run_id'] != source_run)):
                raise MemorySourceInvalid('Evidence does not match an owned original source')

    @contextmanager
    def commit_guard(self, owner, evidence=None, policy_epochs=None):
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            self.validate_guards(conn, owner, evidence, policy_epochs)
            yield conn

    def _enqueue_archive(self, conn, owner, session_id, turn, policy, now):
        """Archive promptly without running a consolidation model or counting twice."""
        job_id = 'archive-' + hashlib.sha256(f"{owner}\0{session_id}\0{turn['run_id']}".encode()).hexdigest()
        conn.execute('''INSERT OR IGNORE INTO memory_jobs(
            id,owner,session_id,kind,status,payload_json,policy_json,created_at,updated_at,due_at)
            VALUES(?,?,?,'archive','pending',?,?,?,?,?)''',
            (job_id, owner, session_id, _json({'turns': [turn]}), _json(policy), now, now, now))
        return job_id

    def _migrate_turn_batches(self, conn, now):
        """Upgrade untouched roots inside the caller's existing queue transaction.

        Never acquire a write lock in the constructor: read helpers also build
        stores while a Wiki commit already holds the same database's writer lock.
        """
        threshold = self._get('memory_consolidation_turn_threshold', 10)
        rows = conn.execute("""SELECT * FROM memory_jobs WHERE kind='consolidate'
            AND status='pending' AND attempts=0 AND progress_json='{}'
            AND json_extract(payload_json,'$.turn_threshold') IS NULL
            AND json_extract(payload_json,'$.slice_root') IS NULL
            AND json_extract(payload_json,'$.slice_parent') IS NULL
            AND json_extract(payload_json,'$.evidence_ids') IS NULL""").fetchall()
        for row in rows:
            payload = json.loads(row['payload_json'])
            turns = payload.get('turns', [])
            if not turns:
                continue
            policy = json.loads(row['policy_json'])
            for turn in turns:
                if turn.get('archive_payload'):
                    self._enqueue_archive(conn, row['owner'], row['session_id'], turn, policy, now)
            payload.pop('priority', None)
            payload['turn_threshold'] = threshold
            due = row['created_at'] + self._get('memory_job_max_wait_seconds', 1800)
            ready = len(turns) >= threshold
            if ready:
                payload['batch_trigger'] = 'turn_count'
                due = now
            conn.execute('UPDATE memory_jobs SET status=?,payload_json=?,due_at=?,updated_at=? WHERE id=?',
                         ('pending' if ready else 'collecting', _json(payload), due, now, row['id']))

    @staticmethod
    def _release_expired_batches(conn, now, *, owner=None, session_id=None):
        clause = ' AND owner=? AND session_id=?' if owner is not None else ''
        params = [now, now] + ([owner, session_id] if owner is not None else [])
        conn.execute("""UPDATE memory_jobs SET status='pending',updated_at=?,
            payload_json=json_set(payload_json,'$.batch_trigger','max_wait')
            WHERE kind='consolidate' AND status='collecting' AND due_at<=?""" + clause, params)

    def enqueue_turn(self, conn, owner, session_id, run_id, message_ids, archive_payload=None, *, priority=False, now=None):
        # Keep the old priority argument for receipt/caller compatibility; it
        # must not bypass the batch threshold or deadline.
        self.ensure_schema(conn)
        now = time.time() if now is None else now
        self._migrate_turn_batches(conn, now)
        self.validate_guards(conn, owner, [{'session_id': session_id}], None)
        prior = conn.execute('SELECT job_id FROM memory_turn_events WHERE owner=? AND session_id=? AND run_id=?', (owner, session_id, run_id)).fetchone()
        if prior: return prior['job_id']
        policy = self._policy(conn, owner)
        enabled = policy['*']['enabled'] and any(policy[c]['enabled'] for c in CATEGORIES)
        # Research archive recovery remains enabled when learning is off.
        if not enabled and archive_payload is None:
            return None
        archive = None
        if archive_payload is not None:
            archive = self._archive_payload(conn, session_id, run_id, message_ids, archive_payload)
        epochs = {key: value for key, value in policy.items()}
        turn = {'run_id': run_id, 'message_ids': list(message_ids), 'archive_payload': archive}
        archive_job = self._enqueue_archive(conn, owner, session_id, turn, epochs, now) if archive else None
        if not enabled:
            job_id, status, count = archive_job, 'pending', 1
        else:
            # A batch's age, not idle time, bounds the wait. Seal expired batches
            # before admitting another turn, even if the worker is temporarily down.
            self._release_expired_batches(conn, now, owner=owner, session_id=session_id)
            rows = conn.execute("""SELECT * FROM memory_jobs WHERE owner=? AND session_id=?
                AND kind='consolidate' AND status='collecting' AND attempts=0
                ORDER BY created_at,id""", (owner, session_id)).fetchall()
            previous = next((row for row in rows if json.loads(row['policy_json']) == epochs), None)
            payload = json.loads(previous['payload_json']) if previous else {
                'turns': [], 'turn_threshold': self._get('memory_consolidation_turn_threshold', 10)}
            payload['turns'].append(turn)
            count = len(payload['turns'])
            ready = count >= payload['turn_threshold']
            status = 'pending' if ready else 'collecting'
            due = (previous['due_at'] if previous else now + self._get('memory_job_max_wait_seconds', 1800))
            if ready:
                payload['batch_trigger'] = 'turn_count'
                due = now
            job_id = previous['id'] if previous else str(uuid4())
            if previous:
                conn.execute('UPDATE memory_jobs SET status=?,payload_json=?,updated_at=?,due_at=? WHERE id=?',
                             (status, _json(payload), now, due, job_id))
            else:
                conn.execute('''INSERT INTO memory_jobs(id,owner,session_id,kind,status,payload_json,policy_json,created_at,updated_at,due_at)
                    VALUES(?,?,?,'consolidate',?,?,?,?,?,?)''',
                    (job_id, owner, session_id, status, _json(payload), _json(epochs), now, now, due))
        conn.execute('INSERT INTO memory_turn_events VALUES(?,?,?,?)', (owner, session_id, run_id, job_id))
        self.add_activity(owner, 'collecting' if status == 'collecting' else 'queued',
                          details={'job_id': job_id, 'through_message_id': max(message_ids), 'turn_count': count}, conn=conn)
        return job_id

    def _archive_payload(self, conn, session, run_id, message_ids, payload):
        required = ('skill_id','query','answer','parameters','status','citations','artifacts')
        if not isinstance(payload, dict) or any(key not in payload for key in required):
            raise ValueError('Archive recovery requires the complete immutable payload')
        result = {key: payload[key] for key in required}
        if "acceptance" in payload:
            if payload["acceptance"] is not None and not isinstance(payload["acceptance"], dict):
                raise ValueError('Acceptance must be a report object or null')
            result['acceptance'] = payload['acceptance']
        _json(result)
        if (not isinstance(result['skill_id'], str) or not result['skill_id'] or result['status'] not in ('complete','partial')
                or not isinstance(result['answer'], str)
                or type(result['parameters']) is not dict or type(result['citations']) is not list or type(result['artifacts']) is not list):
            raise ValueError('Invalid archive recovery payload')
        result['answer'] = strip_collaboration_metadata(result['answer'])
        rows = conn.execute('SELECT id,role,content,scope_json FROM chat_messages WHERE session_id=? AND run_id=? ORDER BY id', (session,run_id)).fetchall()
        if (len(rows)!=2 or [r['id'] for r in rows] != list(message_ids) or rows[0]['role']!='user' or rows[1]['role']!='assistant'
                or rows[0]['content'] != result['query'] or strip_collaboration_metadata(rows[1]['content']) != result['answer']):
            raise ValueError('Archive must exactly match the committed turn')
        scope = json.loads(rows[1]['scope_json']) if rows[1]['scope_json'] else None
        if scope is not None:
            if scope.get('skill_id') != result['skill_id'] or scope.get('parameters') != result['parameters']:
                raise ValueError('Archive scope does not match committed scope')
        elif result['parameters']:
            raise ValueError('Archive parameters require committed scope')
        companies = result['parameters'].get('companies', [])
        if not isinstance(companies, list) or any(not isinstance(c,dict) or any(c.get(k) is not None and not isinstance(c[k],str) for k in ('ticker','name')) for c in companies):
            raise ValueError('Invalid archive companies')
        result['scope'] = scope
        result['evidence_ids'] = [r[0] for r in conn.execute('SELECT id FROM chat_tool_results WHERE session_id=? AND run_id=? ORDER BY created_at,id', (session,run_id))]
        return result

    def fence_source(self, conn, owner, session_id):
        self.ensure_schema(conn)
        now = time.time()
        conn.execute('INSERT OR IGNORE INTO memory_source_fences VALUES(?,?,?)', (owner,session_id,now))
        # Queued archive payloads and durable proposals contain original excerpts;
        # deletion must clear these copies in the same transaction as the fence.
        conn.execute("UPDATE memory_jobs SET status='invalidated',payload_json='{}',progress_json='{}',result_json=NULL,error=NULL,updated_at=?,lease_until=NULL WHERE owner=? AND session_id=? AND kind!='source_cleanup'", (now,owner,session_id))
        job_id = 'cleanup-' + hashlib.sha256(f'{owner}\0{session_id}'.encode()).hexdigest()
        conn.execute("INSERT OR IGNORE INTO memory_jobs(id,owner,session_id,kind,status,payload_json,policy_json,created_at,updated_at,due_at) VALUES(?,?,?,'source_cleanup','pending','{}','{}',?,?,?)", (job_id,owner,session_id,now,now,now))
        self.add_activity(owner, 'source_deleted', details={'session_id': session_id}, conn=conn)

    @staticmethod
    def _decode(row):
        data = dict(row)
        payload = json.loads(data.pop('payload_json'))
        data['payload'] = payload
        data['policy_epochs'] = json.loads(data.pop('policy_json'))
        data['result'] = json.loads(data.pop('result_json')) if data['result_json'] else None
        data['progress'] = json.loads(data.pop('progress_json'))
        data['usage'] = (data['result'] or {}).get('usage', data['progress'].get('usage', {}))
        turns = payload.get('turns', [])
        data['turn_count'] = len(turns)
        data['turn_threshold'] = payload.get('turn_threshold')
        data['run_ids'] = [t['run_id'] for t in turns]
        data['run_id'] = data['run_ids'][-1] if turns else None
        data['message_ids'] = [i for t in turns for i in t['message_ids']]
        data['archive_payload'] = turns[-1].get('archive_payload') if turns else None
        return data

    def claim_due(self, worker_id, now=None, limit=1):
        now = time.time() if now is None else now
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            self._migrate_turn_batches(conn, now)
            self._release_expired_batches(conn, now)
            rows = conn.execute("SELECT * FROM memory_jobs WHERE ((status IN ('pending','retry') AND due_at<=?) OR (status='running' AND lease_until<=?)) ORDER BY CASE kind WHEN 'source_cleanup' THEN 0 WHEN 'archive' THEN 1 ELSE 2 END,due_at,id LIMIT ?", (now,now,limit)).fetchall()
            claimed = []
            for row in rows:
                if row['attempts'] >= self._get('memory_job_max_attempts',4):
                    conn.execute("UPDATE memory_jobs SET status='failed',error='Lease expired after final attempt',updated_at=? WHERE id=?", (now,row['id']))
                    continue
                token = str(uuid4())
                conn.execute("UPDATE memory_jobs SET status='running',attempts=attempts+1,worker_id=?,lease_token=?,lease_until=?,updated_at=? WHERE id=?", (worker_id,token,now+self._get('memory_job_lease_seconds',180),now,row['id']))
                claimed.append(self._decode(conn.execute('SELECT * FROM memory_jobs WHERE id=?',(row['id'],)).fetchone()))
            return claimed

    def renew(self, job_id, lease_token):
        now=time.time()
        with self._connection() as conn:
            return bool(conn.execute("UPDATE memory_jobs SET lease_until=?,updated_at=? WHERE id=? AND status='running' AND lease_token=?", (now+self._get('memory_job_lease_seconds',180),now,job_id,lease_token)).rowcount)

    def complete(self, job_id, result, *, lease_token=None):
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            clause = ' AND lease_token=?' if lease_token else ''
            params = [_json(result),time.time(),job_id] + ([lease_token] if lease_token else [])
            changed = conn.execute("UPDATE memory_jobs SET status='complete',result_json=?,updated_at=?,lease_until=NULL WHERE id=? AND status='running'"+clause,params).rowcount
            if not changed:
                return False
            row = conn.execute('SELECT * FROM memory_jobs WHERE id=?', (job_id,)).fetchone()
            payload = json.loads(row['payload_json'])
            # Either acknowledgment order is legal: descendants can finish
            # before a crashed root is reclaimed and acknowledged.
            root_id = payload.get('slice_root') or (job_id if result.get('delegated') else None)
            if root_id:
                unfinished = conn.execute("SELECT 1 FROM memory_jobs WHERE owner=? AND json_extract(payload_json,'$.slice_root')=? AND status!='complete' LIMIT 1", (row['owner'],root_id)).fetchone()
                root = conn.execute('SELECT * FROM memory_jobs WHERE id=?', (root_id,)).fetchone()
                already_reconciled = root and json.loads(root['result_json'] or '{}').get('slices_complete')
                if not unfinished and root and root['status'] == 'complete' and not already_reconciled:
                    root_payload = json.loads(root['payload_json'])
                    through = max((i for turn in root_payload.get('turns',[]) for i in turn['message_ids']), default=0)
                    root_result = json.loads(root['result_json'] or '{}')
                    root_result['through_message_id'] = through
                    root_result['slices_complete'] = True
                    usage = {key: json.loads(root['progress_json']).get('usage', root_result.get('usage', {})).get(key, 0) for key in ('model_calls','prompt_tokens','completion_tokens','total_tokens')}
                    for child in conn.execute("SELECT result_json FROM memory_jobs WHERE owner=? AND json_extract(payload_json,'$.slice_root')=?", (row['owner'],root_id)):
                        child_usage = json.loads(child['result_json'] or '{}').get('usage', {})
                        for key in usage:
                            usage[key] += child_usage.get(key, 0)
                    root_result['usage'] = usage
                    conn.execute('UPDATE memory_jobs SET result_json=?,updated_at=? WHERE id=?', (_json(root_result),time.time(),root_id))
                    self.add_activity(row['owner'],'processed',details={'job_id':root_id,'through_message_id':through,'slices_complete':True},conn=conn)
            return True

    def fail(self, job_id, error, *, lease_token=None, invalidated=False, terminal=False):
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row=conn.execute('SELECT * FROM memory_jobs WHERE id=?',(job_id,)).fetchone()
            if not row or row['status']!='running' or (lease_token and row['lease_token']!=lease_token): return False
            delays=self._get('memory_job_retry_seconds','5,30,120')
            delays=([float(v) for v in delays.split(',')] if isinstance(delays,str) else list(delays)) or [5,30,120]
            status='invalidated' if invalidated else ('failed' if terminal or row['attempts']>=self._get('memory_job_max_attempts',4) else 'retry')
            due=time.time()+delays[min(max(row['attempts']-1,0),len(delays)-1)]
            # Never persist an exception string: gateways may include prompts/credentials.
            error_name=error if isinstance(error,str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}',error) else type(error).__name__
            conn.execute('UPDATE memory_jobs SET status=?,error=?,due_at=?,updated_at=?,lease_until=NULL WHERE id=?',(status,error_name,due,time.time(),job_id))
            self.add_activity(row['owner'],status,details={'job_id':job_id,'error_type':error_name},conn=conn)
            return True

    def list_jobs(self, owner, limit=50):
        with self._connection() as conn:
            return [self._decode(r) for r in conn.execute('SELECT * FROM memory_jobs WHERE owner=? ORDER BY created_at DESC,id LIMIT ?', (owner,limit))]

    def add_activity(self, owner, event, item_id=None, revision=None, details=None, conn=None):
        if conn is None:
            with self._connection() as connection:
                return self.add_activity(owner,event,item_id,revision,details,connection)
        cursor=conn.execute('INSERT INTO memory_activity(owner,event,item_id,revision,details_json,created_at) VALUES(?,?,?,?,?,?)',(owner,event,item_id,revision,_json(details or {}),time.time()))
        return cursor.lastrowid

    def activity(self, owner, after=0, limit=100):
        with self._connection() as conn:
            rows=[]
            for row in conn.execute('SELECT * FROM memory_activity WHERE owner=? AND id>? ORDER BY id LIMIT ?', (owner,after,limit)):
                item=dict(row); item['details']=json.loads(item.pop('details_json')); rows.append(item)
            return rows

    def recover_archives(self, job):
        """Persist exact queued snapshots before any extraction; one transaction per archive."""
        archive_ids=[]
        for turn in job['payload'].get('turns',[]):
            archive=turn.get('archive_payload')
            if not archive: continue
            with self.commit_guard(job['owner'],[{'session_id':job['session_id']}]) as conn:
                previous=conn.execute('SELECT id FROM research_archives WHERE session_id=? AND run_id=?',(job['session_id'],turn['run_id'])).fetchone()
                if previous:
                    archive_ids.append(previous['id']); continue
                canonical={k:archive[k] for k in ('skill_id','query','answer','parameters','status','citations','artifacts')}
                if 'acceptance' in archive:
                    canonical['acceptance'] = archive['acceptance']
                evidence=[]
                for source_id in archive['evidence_ids']:
                    row=conn.execute('SELECT id,name,run_id,created_at FROM chat_tool_results WHERE id=? AND session_id=? AND run_id=?',(source_id,job['session_id'],turn['run_id'])).fetchone()
                    if row is None: raise MemorySourceInvalid('Archive evidence no longer exists')
                    evidence.append(dict(row))
                companies=archive['parameters'].get('companies',[])
                tickers=list(dict.fromkeys(c['ticker'].upper() for c in companies if c.get('ticker')))
                terms=[c[k] for c in companies for k in ('ticker','name') if c.get(k)]
                archive_id=str(uuid4())
                conn.execute('''INSERT INTO research_archives(id,session_id,run_id,skill_id,query,answer,parameters_json,scope_json,tickers_json,status,citations_json,artifacts_json,evidence_json,evidence_count,request_json,search_text,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(archive_id,job['session_id'],turn['run_id'],archive['skill_id'],archive['query'],archive['answer'],_json(archive['parameters']),_json(archive['scope']),_json(tickers),archive['status'],_json(archive['citations']),_json(archive['artifacts']),_json(evidence),len(evidence),json.dumps(canonical,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(',',':')),'\n'.join([archive['query'],archive['skill_id'],*terms]).casefold(),datetime.now(timezone.utc).isoformat()))
                self.add_activity(job['owner'],'archived',item_id=archive_id,details={'run_id':turn['run_id']},conn=conn)
                archive_ids.append(archive_id)
        return archive_ids

    def build_batch(self, job):
        evidence=[]
        archives=[]
        with self._connection() as conn:
            global_epochs = {key: value for key, value in job['policy_epochs'].items() if key == '*'}
            self.validate_guards(conn,job['owner'],[{'session_id':job['session_id']}],global_epochs)
            current_policy = self._policy(conn, job['owner'])
            eligible = {}
            for category in CATEGORIES:
                captured = job['policy_epochs'].get(category, {'epoch': 0, 'enabled': True})
                captured_epoch = captured.get('epoch', 0) if isinstance(captured, dict) else captured
                captured_enabled = captured.get('enabled', True) if isinstance(captured, dict) else True
                current = current_policy[category]
                if captured_enabled and current['enabled'] and captured_epoch == current['epoch']:
                    eligible[category] = captured
            applicable_epochs = {**global_epochs, **eligible}
            disabled_categories = [category for category in CATEGORIES if category not in eligible]
            for turn in job['payload'].get('turns',[]):
                for message_id in turn['message_ids']:
                    row=conn.execute('SELECT * FROM chat_messages WHERE id=? AND session_id=? AND run_id=?',(message_id,job['session_id'],turn['run_id'])).fetchone()
                    if not row or row['role']!='user' or not _safe_excerpt(row['content']): continue
                    # Conservative general-chat identity: a whole session is one task.
                    task_id='session:'+job['session_id']
                    evidence.append({'id':f'message:{message_id}','session_id':job['session_id'],'message_id':message_id,'run_id':turn['run_id'],'task_id':task_id,'kind':'user','quote':row['content'],'observed_at':_epoch(row['created_at']),'support':True,'verified':False})
                archive=turn.get('archive_payload')
                if archive:
                    saved=conn.execute('SELECT id,answer,created_at FROM research_archives WHERE session_id=? AND run_id=?',(job['session_id'],turn['run_id'])).fetchone()
                    if not saved: raise RuntimeError('Research archive must be recovered before consolidation')
                    from app.harness.memory.admission import accepted_complete
                    task_acceptance = 'complete' if accepted_complete(archive.get('acceptance')) and archive.get('status') == 'complete' and bool(archive.get('citations')) else 'unverified'
                    archives.append({**archive,'id':saved['id'],'run_id':turn['run_id'],'created_at':saved['created_at']})
                    if _safe_excerpt(saved['answer']):
                        evidence.append({'id':'archive:'+saved['id'],'session_id':job['session_id'],'message_id':None,'run_id':turn['run_id'],'task_id':'session:'+job['session_id'],'kind':'archive','quote':saved['answer'],'observed_at':_epoch(saved['created_at']),'support':True,'verified':task_acceptance == 'complete','task_acceptance':task_acceptance})
                    for source_id in archive['evidence_ids']:
                        source=conn.execute('SELECT id,name,result_json,created_at FROM chat_tool_results WHERE id=? AND session_id=? AND run_id=?',(source_id,job['session_id'],turn['run_id'])).fetchone()
                        if source and _safe_excerpt(source['result_json']):
                            from app.harness.memory.category_registry import verified_financial_outcome
                            verified = verified_financial_outcome(source['name'], json.loads(source['result_json']))
                            evidence.append({'id':'tool:'+source_id,'session_id':job['session_id'],'message_id':None,'run_id':turn['run_id'],'task_id':'session:'+job['session_id'],'kind':'tool','quote':source['result_json'],'observed_at':_epoch(source['created_at']),'support':True,'verified':verified,'task_acceptance':task_acceptance})
        if job['payload'].get('evidence_ids') is not None:
            allowed = set(job['payload']['evidence_ids'])
            evidence = [item for item in evidence if item['id'] in allowed]
        source_ranges = job['payload'].get('source_ranges', {})
        attribution_pages = {}
        accepted = []
        for item in evidence:
            original = item['quote']
            start, end = source_ranges.get(item['id'], [0, len(original)])
            if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(original):
                raise MemorySourceInvalid('Source page offsets no longer match original input')
            item['quote'] = original[start:end]
            item['source_start'], item['source_end'] = start, end
            if item['kind'] == 'user':
                spans = _user_source_spans(original)
                if not _span_covered(original, start, end, spans):
                    ranges = _eligible_page_ranges(original, start, end, spans)
                    if not ranges:
                        continue  # Entirely quoted/document/temporary evidence.
                    attribution_pages[item['id']] = ranges
            elif item['kind'] == 'archive':
                spans = _archive_source_spans(original)
                ranges = [[max(start, left), min(end, right)] for left, right in spans
                          if left < end and right > start and original[max(start, left):min(end, right)].strip()]
                if not ranges:
                    continue  # A display-only archive contains no research body.
                if not _span_covered(original, start, end, spans):
                    attribution_pages[item['id']] = ranges
            # Whole-outcome verification never transfers to arbitrary fragments.
            if item['kind'] == 'tool' and (start != 0 or end != len(original)):
                item['verified'] = False
            accepted.append(item)
        return {'owner':job['owner'],'session_id':job['session_id'],'job_id':job['id'],'evidence':accepted,'archive':archives[-1] if archives else None,'archives':archives,'policy_epochs':applicable_epochs,'disabled_categories':disabled_categories,'source_ranges':source_ranges,'attribution_pages':attribution_pages}

    def checkpoint(self, job, progress):
        """Persist proposals and page progress while verifying this lease still owns work."""
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            cursor=conn.execute("UPDATE memory_jobs SET progress_json=?,updated_at=? WHERE id=? AND status='running' AND lease_token=?",(_json(progress),time.time(),job['id'],job['lease_token']))
            if not cursor.rowcount:
                raise MemorySourceInvalid('Worker lease is no longer current')


    def split_job(self, job, evidence, attribution_pages=None):
        """Persist count slices or exact pages of one source under its same ID.

        Original evidence identity remains unchanged across pages, so a large
        message/tool/archive cannot inflate evidence or independent-task counts.
        Offsets are absolute in the immutable persisted source, survive restart,
        and are never supplied by a model.
        """
        if attribution_pages:
            groups, ranges = [], []
            for source in evidence:
                bounds = attribution_pages.get(source['id'], [job['payload'].get('source_ranges', {}).get(source['id'], [0, len(source['quote'])])])
                for bound in bounds:
                    groups.append([source])
                    ranges.append({source['id']: list(bound)})
        elif len(evidence) > 1:
            midpoint = len(evidence) // 2
            groups = [evidence[:midpoint], evidence[midpoint:]]
            ranges = [dict(job['payload'].get('source_ranges', {})) for _ in groups]
        elif len(evidence) == 1:
            source = evidence[0]
            cut = _semantic_page_boundary(source['quote'], source['kind'])
            if cut is None:
                return []
            original_range = job['payload'].get('source_ranges', {}).get(source['id'], [0, len(source['quote'])])
            if original_range[1] - original_range[0] != len(source['quote']):
                raise MemorySourceInvalid('Source page length changed')
            groups = [[source], [source]]
            ranges = [{**job['payload'].get('source_ranges', {}), source['id']: bounds}
                      for bounds in ([original_range[0], original_range[0]+cut],
                                     [original_range[0]+cut, original_range[1]])]
        else:
            return []
        children = []
        now = time.time()
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            self.validate_guards(conn, job['owner'], [{'session_id': job['session_id']}], {k:v for k,v in job['policy_epochs'].items() if k == '*'})
            live = conn.execute("SELECT 1 FROM memory_jobs WHERE id=? AND status='running' AND lease_token=?", (job['id'], job['lease_token'])).fetchone()
            if not live:
                raise MemorySourceInvalid('Worker lease is no longer current')
            for index, sources in enumerate(groups):
                child_id = 'slice-' + hashlib.sha256(f"{job['id']}:{index}".encode()).hexdigest()
                payload = {**job['payload'], 'evidence_ids': [item['id'] for item in sources],
                           'source_ranges': ranges[index], 'slice_parent': job['id'],
                           'slice_root': job['payload'].get('slice_root', job['id'])}
                conn.execute("INSERT OR IGNORE INTO memory_jobs(id,owner,session_id,kind,status,payload_json,policy_json,created_at,updated_at,due_at) VALUES(?,?,?,'consolidate','pending',?,?,?,?,?)", (child_id,job['owner'],job['session_id'],_json(payload),_json(job['policy_epochs']),now,now,now))
                children.append(child_id)
            self.add_activity(job['owner'], 'split', details={'job_id': job['id'], 'children': children}, conn=conn)
        return children


    def prepare_patch_evidence(self, owner, patch):
        """Ground preference fragments in original scoped eligible clauses.

        Models select neither offsets nor attribution. Admission retains trusted
        observation metadata; commit_guard repeats full-source span validation.
        """
        if patch.get('category') != 'preferences':
            return patch
        from app.harness.memory.profile import _model_value_is_grounded
        from app.harness.memory.preference_scope import statement_scope
        result = dict(patch)
        normalized = []
        with self._connection() as conn:
            for raw in patch.get('evidence', []):
                item = dict(raw)
                if item.get('kind') != 'user':
                    return None
                row = conn.execute('SELECT m.content FROM chat_messages m JOIN chat_sessions s ON s.session_id=m.session_id WHERE m.id=? AND m.session_id=? AND s.user_id=?', (item.get('message_id'),item.get('session_id'),owner)).fetchone()
                if not row:
                    raise MemorySourceInvalid('Preference source no longer exists')
                original = row['content']
                start, end = item.get('source_start'), item.get('source_end')
                if start is None or end is None:
                    start = original.find(item.get('quote', ''))
                    end = start + len(item.get('quote', ''))
                if start < 0 or original[start:end] != item.get('quote'):
                    raise MemorySourceInvalid('Preference page offsets changed')
                eligible = [(left,right) for left,right in _user_source_spans(original,'preferences')
                            if start <= left < right <= end and
                            statement_scope(original[left:right]) == patch.get('scope','global') and
                            _model_value_is_grounded(patch.get('key'),patch.get('value'),original[left:right])]
                if not eligible:
                    continue
                left,right = eligible[0]
                item.update(quote=original[left:right],source_start=left,source_end=right)
                normalized.append(item)
        if not normalized:
            return None
        result['evidence'] = normalized
        return result
