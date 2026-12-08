"""Persistent, owner-bound state for a single team run."""

from __future__ import annotations

import json
from contextlib import contextmanager
from hashlib import sha256
from uuid import uuid4


_COORDINATOR = "coordinator"
_ROLES = (_COORDINATOR, "finance", "documents", "risk")
_RUN_OUTCOMES = ("complete", "partial", "failed", "cancelled")
_TASK_TRANSITIONS = {
    "pending": ("running", "failed", "cancelled"),
    "running": ("completed", "failed", "cancelled"),
    "completed": ("completed",),
    "failed": (),
    "cancelled": (),
}

_MAX_ID_BYTES = 256
_MAX_TEXT_BYTES = 32 * 1024
_MAX_QUERY_BYTES = 256 * 1024
_MAX_EVIDENCE_BYTES = 256 * 1024
_MAX_RESULT_BYTES = 256 * 1024
_MAX_TASKS = 128
_MAX_MESSAGES = 256
_MAX_EVIDENCE = 512
_MAX_MESSAGE_REFERENCES = 64

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS team_runs (
        run_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES chat_sessions(session_id) ON DELETE CASCADE,
        user_id TEXT NOT NULL,
        members TEXT NOT NULL,
        query TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('running', 'complete', 'partial', 'failed', 'cancelled'))
    )""",
    "CREATE INDEX IF NOT EXISTS idx_team_runs_session ON team_runs(session_id)",
    """CREATE TABLE IF NOT EXISTS team_tasks (
        run_id TEXT NOT NULL REFERENCES team_runs(run_id) ON DELETE CASCADE,
        id TEXT NOT NULL,
        owner TEXT NOT NULL,
        objective TEXT NOT NULL,
        dependencies TEXT NOT NULL,
        kind TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'completed', 'failed', 'cancelled')),
        revision INTEGER NOT NULL CHECK (revision >= 0),
        result TEXT,
        PRIMARY KEY (run_id, id)
    )""",
    """CREATE TABLE IF NOT EXISTS team_messages (
        run_id TEXT NOT NULL REFERENCES team_runs(run_id) ON DELETE CASCADE,
        id TEXT NOT NULL,
        sender TEXT NOT NULL,
        recipient TEXT NOT NULL,
        text TEXT NOT NULL,
        evidence_ids TEXT NOT NULL,
        reply_to TEXT,
        delivered INTEGER NOT NULL DEFAULT 0 CHECK (delivered IN (0, 1)),
        PRIMARY KEY (run_id, id),
        UNIQUE (run_id, reply_to),
        FOREIGN KEY (run_id, reply_to) REFERENCES team_messages(run_id, id)
    )""",
    """CREATE TABLE IF NOT EXISTS team_evidence (
        run_id TEXT NOT NULL REFERENCES team_runs(run_id) ON DELETE CASCADE,
        id TEXT NOT NULL,
        producer TEXT NOT NULL,
        source TEXT NOT NULL,
        text TEXT NOT NULL,
        tool_result_id TEXT REFERENCES chat_tool_results(id) DEFERRABLE INITIALLY DEFERRED,
        hash TEXT NOT NULL,
        PRIMARY KEY (run_id, id)
    )""",
)

_TASK_COLUMNS = "id, owner, objective, dependencies, kind, status, revision, result"
_MESSAGE_COLUMNS = "id, sender, recipient, text, evidence_ids, reply_to, delivered"
_EVIDENCE_COLUMNS = "id, producer, source, text, tool_result_id, hash"


class TeamConflictError(ValueError):
    """The requested mutation conflicts with current board state."""


def _bounded_text(value: str, name: str, limit: int = _MAX_TEXT_BYTES) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be nonempty text")
    if len(value) > limit or len(value.encode("utf-8")) > limit:
        raise ValueError(f"{name} exceeds {limit} UTF-8 bytes")


def _id_list(values: list[str] | tuple[str, ...], name: str, limit: int) -> list[str]:
    if not isinstance(values, (list, tuple)) or len(values) > limit:
        raise ValueError(f"{name} must contain at most {limit} IDs")
    ids = list(values)
    for value in ids:
        _bounded_text(value, name, _MAX_ID_BYTES)
    if len(set(ids)) != len(ids):
        raise ValueError(f"{name} must contain distinct IDs")
    return ids


def _task(row) -> dict:
    record = dict(row)
    record["dependencies"] = json.loads(record["dependencies"])
    if record["result"] is not None:
        record["result"] = json.loads(record["result"])["value"]
    return record


def _message(row) -> dict:
    record = dict(row)
    record["evidence_ids"] = json.loads(record["evidence_ids"])
    record["delivered"] = bool(record["delivered"])
    return record


def _require_member(actor: str, members: list[str]) -> None:
    if actor not in members:
        raise PermissionError("Actor is not on this team")


class TeamStore:
    """Use the chat backend's owned transactions and session deletion boundary."""

    def __init__(self, backend, session_id: str, user_id: str, run_id: str, *, durable=False):
        _bounded_text(run_id, "run_id", _MAX_ID_BYTES)
        self._backend = backend
        self._session_id = session_id
        self._user_id = user_id
        self._run_id = run_id
        self._durable = durable

    @contextmanager
    def _board(self, *, write: bool = False, require_running: bool = False):
        with self._backend._owned_connection(self._session_id, self._user_id, write=write) as conn:
            schema = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'team_runs'",
            ).fetchone()
            run = conn.execute(
                "SELECT members, status FROM team_runs WHERE run_id = ? AND session_id = ? AND user_id = ?",
                (self._run_id, self._session_id, self._user_id),
            ).fetchone() if schema else None
            if run is None:
                raise self._backend.SessionOwnershipError("Team run is not owned by this session and user")
            if require_running and run["status"] != "running":
                raise TeamConflictError("Team run is already finished")
            yield conn, run

    def _ensure_capacity(self, conn, table: str, limit: int) -> None:
        count = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", (self._run_id,)).fetchone()[0]
        if count >= limit:
            raise TeamConflictError("Team board capacity exceeded")

    def _reference_count(self, conn, table: str, references: str, *, completed_only: bool = False) -> int:
        clause = " AND status = 'completed'" if completed_only else ""
        return conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE run_id = ? AND id IN (SELECT value FROM json_each(?))" + clause,
            (self._run_id, references),
        ).fetchone()[0]

    def create(self, members: list[str], query: str) -> None:
        """Create the team in an already-owned session and bind its run ID."""
        with self._backend._owned_connection(self._session_id, self._user_id, write=True) as conn:
            roster = _id_list(members, "members", len(_ROLES))
            if any(member not in _ROLES for member in roster):
                raise ValueError("Unknown team role")
            if _COORDINATOR not in roster:
                roster.insert(0, _COORDINATOR)
            _bounded_text(query, "query", _MAX_QUERY_BYTES)
            for statement in _SCHEMA:
                conn.execute(statement)
            previous = conn.execute(
                "SELECT session_id, user_id FROM team_runs WHERE run_id = ?", (self._run_id,),
            ).fetchone()
            if previous is not None:
                if (previous["session_id"], previous["user_id"]) != (self._session_id, self._user_id):
                    raise self._backend.SessionOwnershipError("Team run is not owned by this session and user")
                if not self._durable:
                    raise TeamConflictError("Team run already exists")
                # Exclusive durable attempt lock is held by the Harness. This
                # is a derived working board; immutable effects live separately.
                conn.execute('DELETE FROM team_messages WHERE run_id = ? AND reply_to IS NOT NULL', (self._run_id,))
                for table in ('team_messages', 'team_evidence', 'team_tasks', 'team_runs'):
                    conn.execute(f'DELETE FROM {table} WHERE run_id = ?', (self._run_id,))
            conn.execute(
                "INSERT INTO team_runs (run_id, session_id, user_id, members, query, status) "
                "VALUES (?, ?, ?, ?, ?, 'running')",
                (self._run_id, self._session_id, self._user_id, json.dumps(roster), query),
            )

    def add_task(
        self, task_id: str, owner: str, objective: str, dependencies: list[str] | None = None,
        kind: str = "research",
    ) -> dict:
        """Add a coordinator-scheduled task to the board."""
        with self._board(write=True, require_running=True) as (conn, run):
            _require_member(owner, json.loads(run["members"]))
            _bounded_text(task_id, "task_id", _MAX_ID_BYTES)
            _bounded_text(objective, "objective")
            _bounded_text(kind, "kind", _MAX_ID_BYTES)
            ids = _id_list(() if dependencies is None else dependencies, "dependencies", _MAX_TASKS)
            encoded = json.dumps(ids)
            if self._reference_count(conn, "team_tasks", encoded) != len(ids):
                raise ValueError("Dependencies must be existing tasks on this team")
            self._ensure_capacity(conn, "team_tasks", _MAX_TASKS)
            insert = conn.execute(
                "INSERT INTO team_tasks (run_id, id, owner, objective, dependencies, kind, status, revision) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending', 0) ON CONFLICT (run_id, id) DO NOTHING",
                (self._run_id, task_id, owner, objective, encoded, kind),
            )
            if insert.rowcount != 1:
                raise TeamConflictError("Task already exists")
            return self._load_task(conn, task_id)

    def _load_task(self, conn, task_id: str) -> dict:
        row = conn.execute(
            f"SELECT {_TASK_COLUMNS} FROM team_tasks WHERE run_id = ? AND id = ?", (self._run_id, task_id),
        ).fetchone()
        if row is None:
            raise ValueError("Task does not exist on this team")
        return _task(row)

    def tasks(self) -> list[dict]:
        with self._board() as (conn, _):
            return [_task(row) for row in conn.execute(
                f"SELECT {_TASK_COLUMNS} FROM team_tasks WHERE run_id = ? ORDER BY rowid", (self._run_id,),
            )]

    def update_task(self, task_id: str, *, actor: str, expected_revision: int, status: str, result=None) -> dict:
        """Claim or update a task by revision under the original run binding."""
        with self._board(write=True, require_running=True) as (conn, _):
            _bounded_text(task_id, "task_id", _MAX_ID_BYTES)
            self._backend._validate_integer(expected_revision, "expected_revision", maximum=2**63 - 2)
            task = self._load_task(conn, task_id)
            if actor != task["owner"] and actor != _COORDINATOR:
                raise PermissionError("Only the task owner or coordinator may update this task")
            if task["revision"] != expected_revision:
                raise TeamConflictError("Task revision has changed")
            if status not in _TASK_TRANSITIONS[task["status"]]:
                raise TeamConflictError("Invalid task status transition")
            if task["status"] == "completed":
                if actor != task["owner"]:
                    raise PermissionError("Only the task owner may revise a completed result")
                if result is None:
                    raise ValueError("A completed task revision requires a result")
            if status == "running":
                ids = task["dependencies"]
                if self._reference_count(conn, "team_tasks", json.dumps(ids), completed_only=True) != len(ids):
                    raise TeamConflictError("Task dependencies are not complete")
            encoded = None
            if result is not None:
                encoded = self._backend._dump_json_object({"value": result}, "result")
                _bounded_text(encoded, "result", _MAX_RESULT_BYTES)
            update = conn.execute(
                "UPDATE team_tasks SET status = ?, result = ?, revision = revision + 1 "
                "WHERE run_id = ? AND id = ? AND revision = ?",
                (status, encoded, self._run_id, task_id, expected_revision),
            )
            if update.rowcount != 1:
                raise TeamConflictError("Task revision has changed")
            return self._load_task(conn, task_id)

    def send(self, sender: str, recipient: str, text: str, *, evidence_ids=(), reply_to: str | None = None) -> dict:
        """Save an attributed request or its direct reply."""
        with self._board(write=True, require_running=True) as (conn, run):
            members = json.loads(run["members"])
            _require_member(sender, members)
            _require_member(recipient, members)
            if sender == recipient:
                raise ValueError("Members cannot send messages to themselves")
            _bounded_text(text, "message text")
            ids = _id_list(evidence_ids, "evidence_ids", _MAX_MESSAGE_REFERENCES)
            encoded = json.dumps(ids)
            if self._reference_count(conn, "team_evidence", encoded) != len(ids):
                raise ValueError("Attached evidence must belong to this team run")
            if reply_to is not None:
                _bounded_text(reply_to, "reply_to", _MAX_ID_BYTES)
                request = conn.execute(
                    "SELECT 1 FROM team_messages WHERE run_id = ? AND id = ? "
                    "AND sender = ? AND recipient = ? AND reply_to IS NULL",
                    (self._run_id, reply_to, recipient, sender),
                ).fetchone()
                if request is None:
                    raise ValueError("A reply must be addressed to the sender of a request on this team")
            self._ensure_capacity(conn, "team_messages", _MAX_MESSAGES)
            message_id = str(uuid4())
            if self._durable:
                ordinal = conn.execute('SELECT COUNT(*) FROM team_messages WHERE run_id = ?', (self._run_id,)).fetchone()[0]
                identity = json.dumps([self._run_id, ordinal, sender, recipient, text, ids, reply_to],
                                      ensure_ascii=False, sort_keys=True)
                message_id = 'M' + sha256(identity.encode()).hexdigest()[:32]
            insert = conn.execute(
                "INSERT INTO team_messages (run_id, id, sender, recipient, text, evidence_ids, reply_to) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (run_id, reply_to) DO NOTHING",
                (self._run_id, message_id, sender, recipient, text, encoded, reply_to),
            )
            if insert.rowcount != 1:
                raise TeamConflictError("This request already has a reply")
            return {"id": message_id, "sender": sender, "recipient": recipient, "text": text,
                    "evidence_ids": ids, "reply_to": reply_to, "delivered": False}

    def inbox(self, recipient: str, *, acknowledge: bool = True) -> list[dict]:
        """Read undelivered messages and optionally acknowledge them atomically."""
        with self._board(write=acknowledge) as (conn, run):
            _require_member(recipient, json.loads(run["members"]))
            params = (self._run_id, recipient)
            messages = [_message(row) for row in conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM team_messages WHERE run_id = ? AND recipient = ? "
                "AND delivered = 0 ORDER BY rowid", params,
            )]
            if acknowledge and messages:
                conn.execute(
                    "UPDATE team_messages SET delivered = 1 WHERE run_id = ? AND recipient = ? AND delivered = 0",
                    params,
                )
                for message in messages:
                    message["delivered"] = True
            return messages

    def messages(self) -> list[dict]:
        with self._board() as (conn, _):
            return [_message(row) for row in conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM team_messages WHERE run_id = ? ORDER BY rowid", (self._run_id,),
            )]

    def add_evidence(self, producer: str, *, source: str, text: str, tool_result_id: str | None = None) -> dict:
        """Save immutable membership for original evidence attributed to a team member."""
        with self._board(write=True, require_running=True) as (conn, run):
            _require_member(producer, json.loads(run["members"]))
            _bounded_text(source, "evidence source")
            _bounded_text(text, "evidence text", _MAX_EVIDENCE_BYTES)
            if tool_result_id is not None:
                _bounded_text(tool_result_id, "tool_result_id", _MAX_ID_BYTES)
                original = conn.execute(
                    "SELECT 1 FROM chat_tool_results WHERE id = ? AND session_id = ? AND run_id = ?",
                    (tool_result_id, self._session_id, self._run_id),
                ).fetchone()
                if original is None:
                    raise ValueError("Original tool result must belong to this team run")
            digest = sha256(text.encode("utf-8")).hexdigest()
            identity = json.dumps((self._run_id, source, digest), ensure_ascii=False).encode("utf-8")
            evidence_id = "E" + sha256(identity).hexdigest()[:24]
            previous = conn.execute(
                f"SELECT {_EVIDENCE_COLUMNS} FROM team_evidence WHERE run_id = ? AND id = ?",
                (self._run_id, evidence_id),
            ).fetchone()
            if previous is not None:
                if previous["source"] != source or previous["text"] != text:
                    raise TeamConflictError("Evidence ID already identifies different content")
                return dict(previous)
            self._ensure_capacity(conn, "team_evidence", _MAX_EVIDENCE)
            conn.execute(
                "INSERT INTO team_evidence (run_id, id, producer, source, text, tool_result_id, hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (self._run_id, evidence_id, producer, source, text, tool_result_id, digest),
            )
            return {"id": evidence_id, "producer": producer, "source": source, "text": text,
                    "tool_result_id": tool_result_id, "hash": digest}

    def evidence(self) -> list[dict]:
        with self._board() as (conn, _):
            return [dict(row) for row in conn.execute(
                f"SELECT {_EVIDENCE_COLUMNS} FROM team_evidence WHERE run_id = ? ORDER BY rowid", (self._run_id,),
            )]

    def finish(self, status: str) -> None:
        with self._board(write=True) as (conn, run):
            if status not in _RUN_OUTCOMES:
                raise ValueError("Invalid final team status")
            if run["status"] == status:
                return
            if run["status"] != "running":
                raise TeamConflictError("Team run is already finished")
            conn.execute("UPDATE team_runs SET status = ? WHERE run_id = ?", (status, self._run_id))
