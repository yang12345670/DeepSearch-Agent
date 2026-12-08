"""Shared pre-call budget for offline proposal and evaluation model requests."""
from __future__ import annotations

from threading import Lock


class BudgetExceeded(RuntimeError):
    """No further request may start after this exception."""


class ModelCallBudget:
    def __init__(self, limit: int):
        if type(limit) is not int or limit < 0:
            raise ValueError('Budget must be a nonnegative integer')
        self.limit = limit
        self.used = 0
        self.events: list[dict] = []
        self._lock = Lock()

    def consume(self, stage: str = 'evaluation', count: int = 1) -> None:
        if type(count) is not int or count < 0:
            raise ValueError('Budget consumption must be a nonnegative integer')
        with self._lock:
            if self.used + count > self.limit:
                raise BudgetExceeded('Offline experiment budget exhausted')
            self.used += count
            self.events.append({'stage': stage, 'count': count, 'used': self.used})

    @property
    def remaining(self) -> int:
        return self.limit - self.used

    def snapshot(self) -> dict:
        with self._lock:
            return {'limit': self.limit, 'used': self.used, 'events': list(self.events)}
