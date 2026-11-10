"""Atomic record/vector persistence, including one-time legacy file import.

The single SQLite transaction replaces separate JSON/NumPy/FAISS writes, which
could lose another request's updates or leave vectors out of sync with records.
No memory selection, extraction or deduplication policy lives in this adapter.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from app.config import settings


@dataclass
class VectorSnapshot:
    records: list[dict]
    vectors: np.ndarray


class VectorMemoryStore:
    def __init__(self, index_dir: str, embedding_dim: int, timeout: float | None = None):
        self.index_dir = Path(index_dir)
        self.index_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.index_dir / "memory.sqlite3"
        self.embedding_dim = embedding_dim
        self.timeout = settings.chat_db_timeout if timeout is None else timeout
        connection = self._connect()
        try:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS memory_records "
                    "(position INTEGER PRIMARY KEY, payload TEXT NOT NULL, vector BLOB NOT NULL)"
                )
                connection.execute("CREATE TABLE IF NOT EXISTS memory_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                self._import_legacy(connection)
        finally:
            connection.close()

    def _connect(self):
        return sqlite3.connect(str(self.path), timeout=self.timeout)

    def _import_legacy(self, connection) -> None:
        if connection.execute("SELECT value FROM memory_meta WHERE key = 'legacy_imported'").fetchone():
            return
        records_path = self.index_dir / "records.json"
        vectors_path = self.index_dir / "vectors.npy"
        if records_path.exists() or vectors_path.exists():
            if not (records_path.exists() and vectors_path.exists()):
                raise ValueError("Legacy memory records and vectors must both exist")
            records = json.loads(records_path.read_text(encoding="utf-8"))
            vectors = np.asarray(np.load(vectors_path, allow_pickle=False), dtype=np.float32)
            self._write(connection, VectorSnapshot(records, vectors))
        connection.execute("INSERT INTO memory_meta (key, value) VALUES ('legacy_imported', '1')")

    def _read(self, connection) -> VectorSnapshot:
        rows = connection.execute("SELECT payload, vector FROM memory_records ORDER BY position").fetchall()
        records = [json.loads(row[0]) for row in rows]
        vectors = [np.frombuffer(row[1], dtype=np.float32).copy() for row in rows]
        if any(vector.shape != (self.embedding_dim,) for vector in vectors):
            raise ValueError("Memory embedding dimension changed; rebuild its index explicitly")
        return VectorSnapshot(records, np.vstack(vectors) if vectors else np.zeros((0, self.embedding_dim), dtype=np.float32))

    def _write(self, connection, snapshot: VectorSnapshot) -> None:
        vectors = np.asarray(snapshot.vectors, dtype=np.float32)
        if vectors.shape != (len(snapshot.records), self.embedding_dim) or not np.isfinite(vectors).all():
            raise ValueError("Memory records and vectors must be aligned and finite")
        if not all(isinstance(record, dict) for record in snapshot.records):
            raise ValueError("Memory records must be dictionaries")
        rows = [
            (index, json.dumps(record, ensure_ascii=False, allow_nan=False), vector.tobytes())
            for index, (record, vector) in enumerate(zip(snapshot.records, vectors))
        ]
        connection.execute("DELETE FROM memory_records")
        connection.executemany("INSERT INTO memory_records (position, payload, vector) VALUES (?, ?, ?)", rows)

    def load(self) -> VectorSnapshot:
        connection = self._connect()
        try:
            return self._read(connection)
        finally:
            connection.close()

    @contextmanager
    def transaction(self):
        """Serialize read/modify/write across threads and worker processes."""
        connection = self._connect()
        try:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                snapshot = self._read(connection)
                yield snapshot
                self._write(connection, snapshot)
        finally:
            connection.close()
