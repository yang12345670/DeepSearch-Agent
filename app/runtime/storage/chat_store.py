# -*- coding: utf-8 -*-
"""Chat history persistence via local SQLite.

Stores sessions and messages in the configured SQLite file. No external service required.
"""

from __future__ import annotations

import logging
import json
import math
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from uuid import uuid4

from app.config import settings
from app.contracts.collaboration import strip_collaboration_metadata

logger = logging.getLogger(__name__)

_DB_PATH = Path(settings.chat_db_path)
_init_lock = threading.Lock()
_initialized = False
_initialized_path: Path | None = None


class SessionOwnershipError(PermissionError):
    """A session already belongs to a different caller."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect(*, existing_only: bool = False, db_path=None) -> sqlite3.Connection:
    """Open a new connection. SQLite handles its own locking for short writes."""
    path = Path(db_path) if db_path is not None else _DB_PATH
    _ensure_schema(existing_only=existing_only, db_path=path)
    if existing_only:
        conn = sqlite3.connect(
            path.resolve().as_uri() + "?mode=rw", uri=True,
            timeout=settings.chat_db_timeout,
        )
    else:
        conn = sqlite3.connect(str(path), timeout=settings.chat_db_timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _ensure_schema(*, existing_only: bool = False, db_path=None) -> None:
    global _initialized, _initialized_path
    path = Path(db_path) if db_path is not None else _DB_PATH
    if existing_only and not path.is_file():
        raise SessionOwnershipError("Session is not owned by this user")
    if _initialized and _initialized_path == path:
        return
    with _init_lock:
        if _initialized and _initialized_path == path:
            return
        if existing_only:
            conn = sqlite3.connect(
                path.resolve().as_uri() + "?mode=rw", uri=True,
                timeout=settings.chat_db_timeout,
            )
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(path), timeout=settings.chat_db_timeout)
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS chat_sessions (
                    session_id  TEXT PRIMARY KEY,
                    title       TEXT NOT NULL DEFAULT 'New Chat',
                    preview     TEXT NOT NULL DEFAULT '',
                    created_at  TEXT NOT NULL,
                    last_active TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id  TEXT NOT NULL,
                    role        TEXT NOT NULL,
                    content     TEXT NOT NULL,
                    created_at  TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES chat_sessions(session_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_messages_session
                    ON chat_messages(session_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_sessions_last_active
                    ON chat_sessions(last_active DESC);
                CREATE INDEX IF NOT EXISTS idx_messages_session_id
                    ON chat_messages(session_id, id);
                CREATE TABLE IF NOT EXISTS chat_summaries (
                    session_id          TEXT PRIMARY KEY,
                    summary_json        TEXT NOT NULL,
                    through_message_id  INTEGER NOT NULL CHECK (through_message_id > 0),
                    version             INTEGER NOT NULL CHECK (version > 0),
                    updated_at          TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES chat_sessions(session_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS chat_tool_results (
                    id              TEXT PRIMARY KEY,
                    session_id      TEXT NOT NULL,
                    run_id          TEXT NOT NULL,
                    name            TEXT NOT NULL,
                    arguments_json  TEXT NOT NULL,
                    result_json     TEXT NOT NULL,
                    created_at      TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES chat_sessions(session_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_tool_results_session_run
                    ON chat_tool_results(session_id, run_id, created_at);
                CREATE TABLE IF NOT EXISTS research_archives (
                    id              TEXT PRIMARY KEY,
                    session_id      TEXT NOT NULL,
                    run_id          TEXT NOT NULL,
                    skill_id        TEXT NOT NULL,
                    query           TEXT NOT NULL,
                    answer          TEXT NOT NULL,
                    parameters_json TEXT NOT NULL,
                    scope_json      TEXT NOT NULL,
                    tickers_json    TEXT NOT NULL,
                    status          TEXT NOT NULL CHECK (status IN ('complete', 'partial')),
                    citations_json  TEXT NOT NULL,
                    artifacts_json  TEXT NOT NULL,
                    evidence_json   TEXT NOT NULL,
                    evidence_count  INTEGER NOT NULL,
                    request_json    TEXT NOT NULL,
                    search_text     TEXT NOT NULL,
                    created_at      TEXT NOT NULL,
                    UNIQUE (session_id, run_id),
                    FOREIGN KEY (session_id) REFERENCES chat_sessions(session_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_archives_session_created
                    ON research_archives(session_id, created_at DESC, id);
                CREATE TABLE IF NOT EXISTS chat_turn_receipts (
                    session_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    receipt_json TEXT NOT NULL,
                    PRIMARY KEY (session_id, run_id),
                    FOREIGN KEY (session_id) REFERENCES chat_sessions(session_id) ON DELETE CASCADE
                );
                """
            )
            conn.execute("BEGIN IMMEDIATE")
            session_columns = {r[1] for r in conn.execute("PRAGMA table_info(chat_sessions)")}
            if "user_id" not in session_columns:
                conn.execute("ALTER TABLE chat_sessions ADD COLUMN user_id TEXT")
            message_columns = {r[1] for r in conn.execute("PRAGMA table_info(chat_messages)")}
            for name in ("scope_json", "run_id"):
                if name not in message_columns:
                    conn.execute(f"ALTER TABLE chat_messages ADD COLUMN {name} TEXT")
            from app.runtime.storage.memory_jobs import MemoryJobStore
            MemoryJobStore.ensure_schema(conn)
            conn.commit()
        finally:
            conn.close()
        _initialized = True
        _initialized_path = path


def _validate_owner_ids(session_id: str, user_id: str) -> None:
    if not isinstance(session_id, str) or not session_id or not isinstance(user_id, str) or not user_id:
        raise ValueError("session_id and user_id must be nonempty strings")


@contextmanager
def _owned_connection(
    session_id: str, user_id: str, *, write: bool = False, allow_legacy: bool = False,
):
    """Check ownership in the same transaction as all following operations.

    Unlike ensure_session_owner, this never creates a database or claims a
    legacy session. Schema migration is allowed only on an existing database.
    """
    _validate_owner_ids(session_id, user_id)
    conn = _connect(existing_only=True)
    try:
        with conn:
            if not write:
                conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            owner = conn.execute(
                "SELECT user_id FROM chat_sessions WHERE session_id = ?", (session_id,),
            ).fetchone()
            if owner is None or (
                owner["user_id"] != user_id and not (allow_legacy and owner["user_id"] is None)
            ):
                raise SessionOwnershipError("Session is not owned by this user")
            yield conn
    finally:
        conn.close()


def _validate_integer(value: int, name: str, *, minimum: int = 0, maximum: int = 2**63 - 1) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")


def _dump_json_object(value: Dict, name: str) -> str:
    """Reject lossy coercions as well as non-JSON and nonfinite values."""
    def validate(item):
        if item is None or type(item) in (str, int, bool):
            return
        if type(item) is float and math.isfinite(item):
            return
        if type(item) is list:
            for child in item:
                validate(child)
            return
        if type(item) is dict and all(type(key) is str for key in item):
            for child in item.values():
                validate(child)
            return
        raise ValueError(f"{name} must contain only JSON values with string object keys")

    if type(value) is not dict:
        raise ValueError(f"{name} must be a JSON object")
    try:
        validate(value)
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, RecursionError) as exc:
        raise ValueError(f"{name} must be a finite JSON object without cycles") from exc


def _load_json_object(value: str, name: str) -> Dict:
    result = json.loads(value)
    _dump_json_object(result, name)
    return result


def _claim_session(conn, session_id: str, user_id: str, title: str, *, allow_legacy: bool = True) -> None:
    _validate_owner_ids(session_id, user_id)
    if conn.execute("SELECT 1 FROM memory_source_fences WHERE session_id=?", (session_id,)).fetchone():
        raise SessionOwnershipError("Session has been deleted and cannot be recreated")
    row = conn.execute(
        "SELECT user_id FROM chat_sessions WHERE session_id = ?", (session_id,),
    ).fetchone()
    if row is None:
        now = _now()
        conn.execute(
            "INSERT INTO chat_sessions (session_id, title, preview, created_at, last_active, user_id) "
            "VALUES (?, ?, '', ?, ?, ?)", (session_id, title, now, now, user_id),
        )
    elif row["user_id"] is None and allow_legacy:
        # Old sessions remain available to callers explicitly permitted to claim them.
        conn.execute("UPDATE chat_sessions SET user_id = ? WHERE session_id = ?", (user_id, session_id))
    elif row["user_id"] != user_id:
        raise SessionOwnershipError("Session belongs to another user")


def ensure_session_owner(
    session_id: str, user_id: str, title: str = "New Chat", *, allow_legacy: bool = True,
) -> None:
    """Create or claim a session atomically; ownership failures are never swallowed."""
    conn = _connect()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            _claim_session(conn, session_id, user_id, title, allow_legacy=allow_legacy)
    finally:
        conn.close()


def load_context(session_id: str, user_id: str) -> List[Dict]:
    """Read history and authoritative scope from the same owned-session snapshot."""
    with _owned_connection(session_id, user_id) as conn:
        rows = conn.execute(
            "SELECT id, role, content, created_at, scope_json, run_id FROM chat_messages "
            "WHERE session_id = ? ORDER BY id ASC", (session_id,),
        ).fetchall()
        return [dict(row) for row in rows]


def load_summary(session_id: str, user_id: str) -> Optional[Dict]:
    """Return the current checkpoint, or None (the absent snapshot's version is 0)."""
    with _owned_connection(session_id, user_id) as conn:
        row = conn.execute(
            "SELECT summary_json, through_message_id, version FROM chat_summaries WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "summary": _load_json_object(row["summary_json"], "summary"),
            "through_message_id": row["through_message_id"],
            "version": row["version"],
        }


def save_summary(
    session_id: str, user_id: str, summary: Dict,
    through_message_id: int, expected_version: int, *, allow_rewrite: bool = False,
) -> bool:
    """Atomically advance or explicitly recompact an owned checkpoint.

    allow_rewrite permits the same cursor after a budget change, with the same
    version check; it never permits moving backwards. Return False for a stale
    version or an otherwise nonadvancing cursor. Invalid JSON or
    a cursor outside a complete user/assistant pair raises ValueError. Neither
    failure changes the previous checkpoint or any raw messages.
    """
    serialized = _dump_json_object(summary, "summary")
    _validate_integer(through_message_id, "through_message_id", minimum=1)
    _validate_integer(expected_version, "expected_version", maximum=2**63 - 2)
    with _owned_connection(session_id, user_id, write=True) as conn:
        pair = conn.execute(
            "SELECT id, role, run_id FROM chat_messages WHERE session_id = ? AND id <= ? "
            "ORDER BY id DESC LIMIT 2", (session_id, through_message_id),
        ).fetchall()
        if (len(pair) != 2 or pair[0]["id"] != through_message_id
                or pair[0]["role"] != "assistant" or pair[1]["role"] != "user"
                or pair[0]["run_id"] != pair[1]["run_id"]):
            raise ValueError("through_message_id must end a complete turn in this session")
        previous = conn.execute(
            "SELECT through_message_id, version FROM chat_summaries WHERE session_id = ?", (session_id,),
        ).fetchone()
        if previous is None:
            if expected_version != 0:
                return False
            conn.execute(
                "INSERT INTO chat_summaries (session_id, summary_json, through_message_id, version, updated_at) "
                "VALUES (?, ?, ?, 1, ?)", (session_id, serialized, through_message_id, _now()),
            )
        else:
            if (previous["version"] != expected_version
                    or through_message_id < previous["through_message_id"]
                    or (through_message_id == previous["through_message_id"] and not allow_rewrite)):
                return False
            conn.execute(
                "UPDATE chat_summaries SET summary_json = ?, through_message_id = ?, version = ?, updated_at = ? "
                "WHERE session_id = ? AND version = ?",
                (serialized, through_message_id, expected_version + 1, _now(), session_id, expected_version),
            )
        return True


def save_tool_result(
    session_id: str, user_id: str, run_id: str, name: str,
    arguments: Dict, result: Dict,
) -> str:
    """Durably store an exact JSON tool result before its model-facing projection."""
    for label, value in (("run_id", run_id), ("name", name)):
        if not isinstance(value, str) or not value:
            raise ValueError(f"{label} must be a nonempty string")
    serialized_arguments = _dump_json_object(arguments, "arguments")
    serialized_result = _dump_json_object(result, "result")
    result_id = str(uuid4())
    with _owned_connection(session_id, user_id, write=True) as conn:
        conn.execute(
            "INSERT INTO chat_tool_results (id, session_id, run_id, name, arguments_json, result_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (result_id, session_id, run_id, name, serialized_arguments, serialized_result, _now()),
        )
    return result_id


def load_tool_result(session_id: str, user_id: str, result_id: str) -> Optional[Dict]:
    """Resolve an evidence ID only inside the caller's owned session."""
    if not isinstance(result_id, str) or not result_id:
        raise ValueError("result_id must be a nonempty string")
    with _owned_connection(session_id, user_id) as conn:
        row = conn.execute(
            "SELECT id, name, run_id, arguments_json, result_json FROM chat_tool_results "
            "WHERE session_id = ? AND id = ?", (session_id, result_id),
        ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"], "name": row["name"], "run_id": row["run_id"],
            "arguments": _load_json_object(row["arguments_json"], "arguments"),
            "result": _load_json_object(row["result_json"], "result"),
        }


def list_tool_results(session_id: str, user_id: str, run_ids: Optional[List[str]] = None) -> List[Dict]:
    """List evidence metadata without loading any arguments or raw results."""
    if run_ids is not None and (not isinstance(run_ids, list) or any(
        not isinstance(run_id, str) or not run_id for run_id in run_ids
    )):
        raise ValueError("run_ids must be a list of nonempty strings")
    with _owned_connection(session_id, user_id) as conn:
        if run_ids == []:
            return []
        # json_each avoids SQLite's variable-count limit for long sessions.
        clause = " AND run_id IN (SELECT value FROM json_each(?))" if run_ids is not None else ""
        params = (session_id, json.dumps(run_ids)) if run_ids is not None else (session_id,)
        rows = conn.execute(
            "SELECT id, name, run_id, created_at FROM chat_tool_results WHERE session_id = ?"
            + clause + " ORDER BY created_at ASC, id ASC", params,
        ).fetchall()
        return [dict(row) for row in rows]


def _archive_text_id(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")


def save_research_archive(
    session_id: str, user_id: str, run_id: str, *, skill_id: str,
    query: str, answer: str, parameters: Dict, status: str,
    citations: List, artifacts: List, acceptance: Optional[Dict] = None,
) -> str:
    """Snapshot a committed research turn and its currently available evidence.

    Only source-message text and structured scope are accepted. The archived
    answer retains citations and delivery metadata. Repeating the same request
    returns its original ID even if more evidence subsequently arrives.
    """
    for name, value in (("run_id", run_id), ("skill_id", skill_id)):
        _archive_text_id(value, name)
    if not isinstance(query, str) or not isinstance(answer, str):
        raise ValueError("query and answer must be strings")
    if status not in ("complete", "partial"):
        raise ValueError("status must be complete or partial")
    if type(citations) is not list or type(artifacts) is not list:
        raise ValueError("citations and artifacts must be JSON lists")
    _dump_json_object(parameters, "parameters")
    answer = strip_collaboration_metadata(answer)
    payload = {"skill_id": skill_id, "query": query, "answer": answer,
               "parameters": parameters, "status": status,
               "citations": citations, "artifacts": artifacts}
    if acceptance is not None:
        _dump_json_object(acceptance, "acceptance")
        payload["acceptance"] = acceptance
    # Canonical object order makes retries insensitive to dict insertion order.
    _dump_json_object(payload, "archive")
    canonical = json.dumps(payload, ensure_ascii=False, allow_nan=False,
                           sort_keys=True, separators=(",", ":"))
    with _owned_connection(session_id, user_id, write=True) as conn:
        previous = conn.execute(
            "SELECT id, request_json FROM research_archives WHERE session_id = ? AND run_id = ?",
            (session_id, run_id),
        ).fetchone()
        if previous is not None:
            if previous["request_json"] != canonical:
                raise ValueError("archive already exists with a different payload")
            return previous["id"]
        pair = conn.execute(
            "SELECT id, role, content, scope_json FROM chat_messages "
            "WHERE session_id = ? AND run_id = ? ORDER BY id", (session_id, run_id),
        ).fetchall()
        if (len(pair) != 2 or pair[0]["role"] != "user" or pair[1]["role"] != "assistant"
                or pair[0]["content"] != query or strip_collaboration_metadata(pair[1]["content"]) != answer):
            raise ValueError("archive must match a committed user/assistant turn")
        intervening = conn.execute(
            "SELECT 1 FROM chat_messages WHERE session_id = ? AND id > ? AND id < ? LIMIT 1",
            (session_id, pair[0]["id"], pair[1]["id"]),
        ).fetchone()
        if intervening is not None:
            raise ValueError("archive must match an adjacent user/assistant turn")
        scope = json.loads(pair[1]["scope_json"]) if pair[1]["scope_json"] is not None else None
        if scope is not None:
            if (not isinstance(scope, dict) or scope.get("skill_id") != skill_id
                    or json.dumps(scope.get("parameters"), sort_keys=True, ensure_ascii=False)
                    != json.dumps(parameters, sort_keys=True, ensure_ascii=False)):
                raise ValueError("archive parameters must match the committed structured scope")
        elif parameters:
            raise ValueError("archive parameters require committed structured scope")
        companies = parameters.get("companies", [])
        if not isinstance(companies, list) or any(not isinstance(c, dict) for c in companies):
            raise ValueError("parameters.companies must be a list of company objects")
        tickers, company_terms = [], []
        for company in companies:
            for key in ("ticker", "name"):
                value = company.get(key)
                if value is not None and not isinstance(value, str):
                    raise ValueError("company ticker and name must be strings or null")
                if value:
                    company_terms.append(value)
            ticker = company.get("ticker")
            if ticker and ticker.upper() not in tickers:
                tickers.append(ticker.upper())
        evidence = [dict(row) for row in conn.execute(
            "SELECT id, name, run_id, created_at FROM chat_tool_results "
            "WHERE session_id = ? AND run_id = ? ORDER BY created_at, id", (session_id, run_id),
        ).fetchall()]
        archive_id = str(uuid4())
        dump = lambda value: json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        conn.execute(
            "INSERT INTO research_archives "
            "(id, session_id, run_id, skill_id, query, answer, parameters_json, scope_json, tickers_json, "
            "status, citations_json, artifacts_json, evidence_json, evidence_count, request_json, search_text, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (archive_id, session_id, run_id, skill_id, query, answer, dump(parameters), dump(scope),
             dump(tickers), status, dump(citations), dump(artifacts), dump(evidence), len(evidence), canonical,
             "\n".join([query, skill_id, *company_terms]).casefold(), _now()),
        )
        return archive_id


def _archive_date(value: str | None, name: str) -> date | None:
    if value is None:
        return None
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except (TypeError, ValueError):
        pass
    raise ValueError(f"{name} must be an ISO date YYYY-MM-DD")


def _archive_period_year_clause() -> str:
    """Match annual intervals only inside the archive's immutable evidence set.

    Both financial tools expose periods. Older duration facts can also identify
    an annual interval; instant facts alone cannot establish an annual period.
    Guard every JSON input so malformed legacy evidence fails closed.
    """
    return """
        EXISTS (
            SELECT 1 FROM json_each(
                CASE WHEN json_valid(a.evidence_json) THEN
                    CASE WHEN json_type(a.evidence_json) = 'array' THEN a.evidence_json ELSE '[]' END
                ELSE '[]' END
            ) e
            JOIN chat_tool_results t ON t.session_id = a.session_id AND t.run_id = a.run_id
                AND t.id = json_extract(CASE WHEN e.type = 'object' THEN e.value ELSE '{}' END, '$.id')
            WHERE t.name IN ('get_financials', 'analyze_financials') AND EXISTS (
                WITH document AS (
                    SELECT CASE WHEN json_valid(t.result_json) THEN t.result_json ELSE '{}' END AS body
                ), intervals AS (
                    SELECT
                        json_extract(CASE WHEN p.type = 'object' THEN p.value ELSE '{}' END, '$.start') AS start_date,
                        json_extract(CASE WHEN p.type = 'object' THEN p.value ELSE '{}' END, '$.end') AS end_date
                    FROM document, json_each(CASE WHEN json_type(body, '$.periods') = 'array'
                        THEN json_extract(body, '$.periods') ELSE '[]' END) p
                    WHERE t.name = 'analyze_financials' OR json_extract(body, '$.period') = 'annual'
                    UNION ALL
                    SELECT
                        json_extract(CASE WHEN f.type = 'object' THEN f.value ELSE '{}' END, '$.period_start'),
                        json_extract(CASE WHEN f.type = 'object' THEN f.value ELSE '{}' END, '$.period_end')
                    FROM document, json_each(CASE WHEN json_type(body, '$.facts') = 'array'
                        THEN json_extract(body, '$.facts') ELSE '[]' END) f
                    WHERE (t.name = 'analyze_financials' OR json_extract(body, '$.period') = 'annual')
                        AND json_extract(CASE WHEN f.type = 'object' THEN f.value ELSE '{}' END, '$.period_type') = 'duration'
                )
                SELECT 1 FROM intervals
                WHERE start_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                    AND end_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                    AND date(start_date, '+0 days') = start_date
                    AND date(end_date, '+0 days') = end_date
                    AND julianday(end_date) - julianday(start_date) + 1 BETWEEN 350 AND 380
                    AND CAST(substr(end_date, 1, 4) AS INTEGER) = ?
            )
        )
    """


def search_research_archives(
    user_id: str, *, query: str = "", ticker: Optional[str] = None,
    offset: int = 0, limit: int = 5,
    created_after: str | None = None, created_before: str | None = None,
    period_end_year: int | None = None,
    ranker: Callable[[float, str], float] | None = None,
) -> List[Dict]:
    """Search only owned metadata, ranked by literal term matches then recency.

    No full answer or raw tool evidence is selected. SQL applies filtering,
    ranking and paging, so even a broad search materializes at most limit rows.
    English matching uses casefold; Chinese company names remain literal.
    Created dates are inclusive UTC calendar dates, independent of financial
    period end years. A supplied pure ranker receives the matched-term fraction
    (1.0 for an empty query) and the original created_at, before SQL pagination.
    """
    _archive_text_id(user_id, "user_id")
    _validate_integer(offset, "offset")
    _validate_integer(limit, "limit", minimum=1, maximum=100)
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    if ticker is not None:
        _archive_text_id(ticker, "ticker")
    after = _archive_date(created_after, "created_after")
    before = _archive_date(created_before, "created_before")
    if after is not None and before is not None and after > before:
        raise ValueError("created_after must not exceed created_before")
    if period_end_year is not None:
        _validate_integer(period_end_year, "period_end_year", minimum=1000, maximum=9999)
    if ranker is not None and not callable(ranker):
        raise ValueError("ranker must be callable")
    if not _DB_PATH.is_file():
        return []
    # Use literal instr rather than LIKE/FTS syntax: %, quotes and CJK are safe.
    terms = list(dict.fromkeys(query.casefold().split()))
    clauses = ["s.user_id = ?"]
    params: List[Any] = [user_id]
    if terms:
        clauses.append("EXISTS (SELECT 1 FROM json_each(?) q WHERE instr(a.search_text, q.value) > 0)")
        params.append(json.dumps(terms, ensure_ascii=False))
    if ticker is not None:
        clauses.append("EXISTS (SELECT 1 FROM json_each(a.tickers_json) WHERE value = ?)")
        params.append(ticker.strip().upper())
    if after is not None:
        clauses.append("julianday(a.created_at) >= julianday(?)")
        params.append(after.isoformat())
    if before is not None:
        # SQL arithmetic also supports the inclusive maximum date 9999-12-31.
        clauses.append("julianday(a.created_at) < julianday(?) + 1")
        params.append(before.isoformat())
    if period_end_year is not None:
        clauses.append(_archive_period_year_clause())
        params.append(period_end_year)
    rank = "(SELECT count(*) FROM json_each(?) q WHERE instr(a.search_text, q.value) > 0)" if terms else "0.0"
    if ranker is not None:
        relevance = f"({rank}) * 1.0 / {len(terms)}" if terms else "1.0"
        rank = f"archive_rank({relevance}, a.created_at)"
    if terms:
        params.append(json.dumps(terms, ensure_ascii=False))
    params.extend((limit, offset))
    conn = _connect(existing_only=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        if ranker is not None:
            conn.create_function("archive_rank", 2, ranker)
        rows = conn.execute(
            "SELECT a.id, a.session_id, a.run_id, a.skill_id, a.query, a.tickers_json, "
            "a.parameters_json, a.status, a.created_at, a.evidence_count, a.request_json FROM research_archives a "
            "JOIN chat_sessions s ON s.session_id = a.session_id WHERE " + " AND ".join(clauses)
            + f" ORDER BY ({rank}) DESC, a.created_at DESC, a.id ASC LIMIT ? OFFSET ?", params,
        ).fetchall()
        results = []
        for row in rows:
            metadata = dict(row)
            metadata["tickers"] = json.loads(metadata.pop("tickers_json"))
            metadata["parameters"] = json.loads(metadata.pop("parameters_json"))
            snapshot = json.loads(metadata.pop("request_json"))
            if "acceptance" in snapshot:
                metadata["acceptance"] = snapshot["acceptance"]
            results.append(metadata)
        return results
    finally:
        conn.close()


def load_research_archive(user_id: str, archive_id: str) -> Optional[Dict]:
    """Return an owned historical snapshot, without loading raw evidence blobs."""
    _archive_text_id(user_id, "user_id")
    _archive_text_id(archive_id, "archive_id")
    if not _DB_PATH.is_file():
        return None
    conn = _connect(existing_only=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute(
            "SELECT a.id, a.session_id, a.run_id, a.skill_id, a.query, a.answer, a.parameters_json, "
            "a.scope_json, a.tickers_json, a.status, a.citations_json, a.artifacts_json, a.evidence_json, "
            "a.evidence_count, a.created_at, a.request_json FROM research_archives a "
            "JOIN chat_sessions s ON s.session_id = a.session_id WHERE a.id = ? AND s.user_id = ?",
            (archive_id, user_id),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        snapshot = json.loads(result.pop("request_json"))
        result["acceptance"] = snapshot.get("acceptance")
        for key in ("parameters", "scope", "tickers", "citations", "artifacts", "evidence"):
            result[key] = json.loads(result.pop(key + "_json"))
        return result
    finally:
        conn.close()


def load_archive_tool_result(user_id: str, archive_id: str, result_id: str) -> Optional[Dict]:
    """Resolve an exact evidence blob only through its owned archive membership."""
    for name, value in (("user_id", user_id), ("archive_id", archive_id), ("result_id", result_id)):
        _archive_text_id(value, name)
    if not _DB_PATH.is_file():
        return None
    conn = _connect(existing_only=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute(
            "SELECT t.id, t.name, t.run_id, t.arguments_json, t.result_json FROM research_archives a "
            "JOIN chat_sessions s ON s.session_id = a.session_id "
            "JOIN chat_tool_results t ON t.session_id = a.session_id AND t.run_id = a.run_id "
            "WHERE a.id = ? AND s.user_id = ? AND t.id = ? AND EXISTS "
            "(SELECT 1 FROM json_each(a.evidence_json) e WHERE json_extract(e.value, '$.id') = t.id)",
            (archive_id, user_id, result_id),
        ).fetchone()
        if row is None:
            return None
        return {"id": row["id"], "name": row["name"], "run_id": row["run_id"],
                "arguments": _load_json_object(row["arguments_json"], "arguments"),
                "result": _load_json_object(row["result_json"], "result")}
    finally:
        conn.close()


def load_history_page(
    session_id: str, user_id: str, *, after_id: int = 0,
    before_id: Optional[int] = None, limit: int = 20, query: str = "",
) -> List[Dict]:
    """Read whole original messages in chronological order, with exclusive cursors.

    after_id pages forward. If before_id is supplied, return the nearest preceding
    page (still chronological). query performs a literal, case-sensitive substring
    search; SQL wildcard characters have no special meaning.
    """
    _validate_integer(after_id, "after_id")
    if before_id is not None:
        _validate_integer(before_id, "before_id", minimum=1)
    _validate_integer(limit, "limit", minimum=1, maximum=100)
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    with _owned_connection(session_id, user_id) as conn:
        clauses = ["session_id = ?", "id > ?"]
        params: List[Any] = [session_id, after_id]
        if before_id is not None:
            clauses.append("id < ?")
            params.append(before_id)
        if query:
            clauses.append("instr(content, ?) > 0")
            params.append(query)
        params.append(limit)
        direction = "DESC" if before_id is not None else "ASC"
        rows = conn.execute(
            "SELECT id, role, content, created_at, scope_json, run_id FROM chat_messages WHERE "
            + " AND ".join(clauses) + f" ORDER BY id {direction} LIMIT ?", params,
        ).fetchall()
        if before_id is not None:
            rows.reverse()
        return [dict(row) for row in rows]


def _finish_task_team(conn, task, status: str) -> None:
    """Seal the derived team board inside the task's terminal transaction."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_runs'").fetchone():
        return
    board = conn.execute("SELECT status FROM team_runs WHERE run_id=? AND session_id=? AND user_id=?",
                         (task['task_id'], task['session_id'], task['user_id'])).fetchone()
    if board is None or board['status'] != 'running':
        return
    terminal = status if status in {'complete', 'partial', 'cancelled'} else 'failed'
    pending = 'cancelled' if terminal == 'cancelled' else 'failed'
    result = json.dumps({'value': {'reason': 'Root delivery ended before this task completed'}})
    conn.execute("UPDATE team_tasks SET status=?,revision=revision+1,result=? WHERE run_id=? AND status IN ('pending','running')",
                 (pending, result, task['task_id']))
    conn.execute("UPDATE team_runs SET status=? WHERE run_id=?", (terminal, task['task_id']))


def commit_turn(
    session_id: str, user_id: str, query: str, assistant_content: str,
    scope: Optional[Dict], run_id: str, *, memory_job_store=None,
    archive_payload: Optional[Dict] = None, memory_priority: bool = False,
    task_generation: int | None = None, db_path=None,
) -> Dict:
    """Commit a complete pair and its scope together, or leave all three absent.

    SQL NULL marks a legacy row. JSON null marks a new turn that explicitly
    clears inheritable scope, so answer text cannot override structured state.
    """
    from app.runtime.storage.task_store import TaskStore, TaskConflict
    _validate_owner_ids(session_id, user_id)
    _archive_text_id(run_id, "run_id")
    if not isinstance(query, str) or not isinstance(assistant_content, str):
        raise ValueError("query and assistant_content must be strings")
    serialized_scope = json.dumps(scope, ensure_ascii=False, allow_nan=False, sort_keys=True)
    payload_json = json.dumps({"query": query, "assistant_content": assistant_content,
                               "scope": scope, "archive": archive_payload},
                              ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    path = Path(db_path) if db_path is not None else _DB_PATH
    jobs = memory_job_store
    if jobs is None and archive_payload is not None:
        from app.runtime.storage.memory_jobs import MemoryJobStore
        jobs = MemoryJobStore(path)
    if jobs is not None and Path(jobs.db_path).resolve() != path.resolve():
        raise ValueError("Memory jobs must share the chat commit database")
    conn = _connect(db_path=path)
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            task = None
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_tasks'").fetchone():
                task = conn.execute("SELECT * FROM execution_tasks WHERE task_id=?", (run_id,)).fetchone()
            if task is not None:
                if (task["session_id"], task["user_id"]) != (session_id, user_id):
                    raise TaskConflict("Task commit identity differs from its admission")
                # A completed receipt wins a racing cancellation. A deleted
                # session still rejects retries, even for already completed work.
                if task["status"] != "completed" or task["cancel_requested"]:
                    TaskStore._live(conn, task, task_generation)
            _claim_session(conn, session_id, user_id, query[:30] or "New Chat")
            prior = conn.execute("SELECT * FROM chat_turn_receipts WHERE session_id=? AND run_id=?",
                                 (session_id, run_id)).fetchone()
            if prior is not None:
                if prior["user_id"] != user_id or prior["payload_json"] != payload_json:
                    raise TaskConflict("Run ID was already committed with different content")
                return json.loads(prior["receipt_json"])
            if task is not None:
                TaskStore._live(conn, task, task_generation)
                if task_generation is None:
                    raise TaskConflict("Durable finalization requires its attempt generation")
                prepared = conn.execute("SELECT value_json FROM execution_snapshots WHERE task_id=? AND key='result'", (run_id,)).fetchone()
                if prepared is None:
                    raise TaskConflict("Durable finalization requires a prepared result")
            # Existing inline turns predate receipts. Recognize exact complete
            # pairs on retry; never silently append to a partial or changed run.
            previous_pair = conn.execute("SELECT id,role,content,scope_json FROM chat_messages WHERE session_id=? AND run_id=? ORDER BY id", (session_id, run_id)).fetchall()
            if previous_pair:
                if (len(previous_pair) != 2 or previous_pair[0]["role"] != "user"
                        or previous_pair[1]["role"] != "assistant"
                        or previous_pair[0]["content"] != query
                        or previous_pair[1]["content"] != assistant_content
                        or json.loads(previous_pair[1]["scope_json"] or "null") != scope):
                    raise TaskConflict("Run ID already has a different or incomplete turn")
                receipt = {"run_id": run_id, "message_ids": [row["id"] for row in previous_pair]}
                conn.execute("INSERT INTO chat_turn_receipts VALUES(?,?,?,?,?)",
                             (session_id, run_id, user_id, payload_json, json.dumps(receipt)))
                return receipt
            now = _now()
            user_cursor = conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, created_at, run_id) "
                "VALUES (?, 'user', ?, ?, ?)", (session_id, query, now, run_id),
            )
            assistant_cursor = conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, created_at, scope_json, run_id) "
                "VALUES (?, 'assistant', ?, ?, ?, ?)",
                (session_id, assistant_content, now, serialized_scope, run_id),
            )
            conn.execute(
                "UPDATE chat_sessions SET preview = ?, last_active = ? WHERE session_id = ?",
                (query[:60], now, session_id),
            )
            if jobs is not None:
                jobs.enqueue_turn(conn, user_id, session_id, run_id,
                                  [user_cursor.lastrowid, assistant_cursor.lastrowid],
                                  archive_payload=archive_payload, priority=memory_priority)
            receipt = {"run_id": run_id, "message_ids": [user_cursor.lastrowid, assistant_cursor.lastrowid]}
            receipt_json = json.dumps(receipt, separators=(",", ":"))
            conn.execute("INSERT INTO chat_turn_receipts VALUES(?,?,?,?,?)",
                         (session_id, run_id, user_id, payload_json, receipt_json))
            if task is not None:
                _finish_task_team(conn, task, json.loads(prepared['value_json']).get('workflow_status'))
                conn.execute("UPDATE execution_tasks SET status='completed',commit_receipt_json=?,error_code=NULL,resume_requested=0,updated_at=? WHERE task_id=?",
                             (receipt_json, now, run_id))
            return receipt
    finally:
        conn.close()


# ------------------------------------------------------------------
# Sessions
# ------------------------------------------------------------------

def create_session(session_id: str, title: str = "New Chat") -> Optional[Dict]:
    try:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM memory_source_fences WHERE session_id=?", (session_id,)).fetchone():
                return None
            existing = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if existing:
                return dict(existing)
            now = _now()
            conn.execute(
                "INSERT INTO chat_sessions (session_id, title, preview, created_at, last_active) "
                "VALUES (?, ?, '', ?, ?)",
                (session_id, title, now, now),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()
    except Exception as e:
        logger.error("create_session failed: %s", e)
        return None


def list_sessions(*, user_id: str | None = None, allow_legacy: bool = False) -> List[Dict]:
    try:
        conn = _connect()
        try:
            clause = "" if user_id is None else "WHERE user_id = ? OR (? AND user_id IS NULL) "
            params = () if user_id is None else (user_id, allow_legacy)
            rows = conn.execute(
                "SELECT * FROM chat_sessions " + clause + "ORDER BY last_active DESC", params,
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
    except Exception as e:
        if user_id is not None:
            raise
        logger.error("list_sessions failed: %s", e)
        return []


@contextmanager
def _session_connection(session_id: str, user_id: str | None, *, write: bool = False, allow_legacy: bool = False):
    if user_id is not None:
        with _owned_connection(session_id, user_id, write=write, allow_legacy=allow_legacy) as conn:
            yield conn
        return
    conn = _connect()
    try:
        with conn:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def update_session(session_id: str, *, user_id: str | None = None, allow_legacy: bool = False, **fields) -> None:
    fields = {key: value for key, value in fields.items() if key in {"title", "preview"}}
    if not fields:
        return
    try:
        with _session_connection(session_id, user_id, write=True, allow_legacy=allow_legacy) as conn:
            fields["last_active"] = _now()
            cols = ", ".join(f"{k} = ?" for k in fields)
            params = list(fields.values()) + [session_id]
            conn.execute(
                f"UPDATE chat_sessions SET {cols} WHERE session_id = ?",
                params,
            )
    except Exception as e:
        if user_id is not None:
            raise
        logger.error("update_session failed: %s", e)


def delete_session(session_id: str, *, user_id: str | None = None, allow_legacy: bool = False) -> bool:
    try:
        with _session_connection(session_id, user_id, write=True, allow_legacy=allow_legacy) as conn:
            row = conn.execute("SELECT user_id FROM chat_sessions WHERE session_id=?", (session_id,)).fetchone()
            if row is not None:
                from app.runtime.storage.memory_jobs import MemoryJobStore
                # No second connection while holding the writer lock.
                jobs = object.__new__(MemoryJobStore)
                jobs.db_path, jobs.config = _DB_PATH, None
                jobs.fence_source(conn, row["user_id"] or "legacy", session_id)
                from app.runtime.storage.task_store import TaskStore
                TaskStore.fence_session(conn, session_id)
            conn.execute(
                "DELETE FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            )
        return True
    except Exception as e:
        if user_id is not None:
            raise
        logger.error("delete_session failed: %s", e)
        return False


# ------------------------------------------------------------------
# Messages
# ------------------------------------------------------------------

def save_message(session_id: str, role: str, content: str) -> None:
    try:
        conn = _connect()
        try:
            now = _now()
            conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, created_at) "
                "VALUES (?, ?, ?, ?)",
                (session_id, role, content, now),
            )
            updates: Dict[str, Any] = {"last_active": now}
            if role == "user":
                updates["preview"] = content[:60]
            cols = ", ".join(f"{k} = ?" for k in updates)
            params = list(updates.values()) + [session_id]
            conn.execute(
                f"UPDATE chat_sessions SET {cols} WHERE session_id = ?",
                params,
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.error("save_message failed: %s", e)


def get_messages(session_id: str, *, user_id: str | None = None, allow_legacy: bool = False) -> List[Dict]:
    try:
        with _session_connection(session_id, user_id, allow_legacy=allow_legacy) as conn:
            rows = conn.execute(
                "SELECT role, content, created_at, run_id FROM chat_messages "
                "WHERE session_id = ? ORDER BY created_at ASC, id ASC",
                (session_id,),
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        if user_id is not None:
            raise
        logger.error("get_messages failed: %s", e)
        return []
