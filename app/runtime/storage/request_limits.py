"""Persistent request budgets and process-wide worker admission.

Public serving intentionally uses one backend worker. A lease belongs to the
actual synchronous operation, not to the browser connection that started it.
"""
from __future__ import annotations

import math
from pathlib import Path
import sqlite3
import threading
import time
import uuid

from app.config import settings


class AdmissionDenied(Exception):
    def __init__(self, message: str, retry_after: int = 60):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class RunLease:
    def __init__(self, semaphore):
        self._semaphore = semaphore
        self._lock = threading.Lock()
        self._released = False

    def release(self):
        with self._lock:
            if not self._released:
                self._released = True
                self._semaphore.release()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


_slots: dict[str, tuple[int, threading.BoundedSemaphore]] = {}
_slots_lock = threading.Lock()


class RunAdmission:
    def __init__(self, config=settings, *, clock=time.time):
        self.config, self.clock = config, clock
        self.path = Path(config.public_request_db_path).resolve()
        capacity = config.public_max_concurrent_runs
        with _slots_lock:
            entry = _slots.get(str(self.path))
            if entry is not None and entry[0] != capacity:
                raise ValueError('Restart the backend after changing concurrency limits')
            if entry is None:
                entry = (capacity, threading.BoundedSemaphore(capacity))
                _slots[str(self.path)] = entry
            self._semaphore = entry[1]

    def admit(self, owner: str) -> RunLease:
        if not isinstance(owner, str) or not owner or len(owner) > 256:
            raise ValueError('Invalid request owner')
        if not self._semaphore.acquire(blocking=False):
            raise AdmissionDenied('当前任务较多，请稍后再试。', retry_after=10)
        lease = RunLease(self._semaphore)
        try:
            self._reserve(owner)
            return lease
        except BaseException:
            lease.release()
            raise

    def _reserve(self, owner):
        now = float(self.clock())
        if not math.isfinite(now):
            raise ValueError('Invalid request time')
        day_start = math.floor(now / 86400) * 86400
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with sqlite3.connect(self.path, timeout=self.config.chat_db_timeout) as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS public_requests ('
                           'request_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, created_at REAL NOT NULL)')
                db.execute('CREATE INDEX IF NOT EXISTS public_requests_time ON public_requests(created_at)')
                db.execute('CREATE INDEX IF NOT EXISTS public_requests_user_time '
                           'ON public_requests(user_id, created_at)')
                db.execute('DELETE FROM public_requests WHERE created_at < ?', (now - 172800,))
                minute, daily, global_daily = db.execute(
                    'SELECT COALESCE(SUM(CASE WHEN user_id=? AND created_at>? THEN 1 ELSE 0 END),0), '
                    'COALESCE(SUM(CASE WHEN user_id=? AND created_at>=? THEN 1 ELSE 0 END),0), '
                    'COALESCE(SUM(CASE WHEN created_at>=? THEN 1 ELSE 0 END),0) '
                    'FROM public_requests WHERE created_at>=?',
                    (owner, now - 60, owner, day_start, day_start, min(now - 60, day_start)),
                ).fetchone()
                if minute >= self.config.public_requests_per_minute:
                    raise AdmissionDenied('请求过于频繁，请一分钟后再试。', 60)
                until_tomorrow = math.ceil(day_start + 86400 - now)
                if daily >= self.config.public_requests_per_day:
                    raise AdmissionDenied('今天的使用次数已用完，请明天再试。', until_tomorrow)
                if global_daily >= self.config.public_global_requests_per_day:
                    raise AdmissionDenied('服务今天的使用额度已用完，请明天再试。', until_tomorrow)
                db.execute('INSERT INTO public_requests VALUES (?, ?, ?)',
                           (uuid.uuid4().hex, owner, now))
        except sqlite3.Error as exc:
            raise OSError('Request budget storage is unavailable') from exc
