"""Execution-scoped business time and stable publication identity.

Wall time still governs transport deadlines. This clock freezes only business
interpretation ("today", inherited scope), never lease or cancellation checks.
"""
from contextvars import ContextVar
from datetime import datetime, timezone
import time

business_timestamp: ContextVar[float | None] = ContextVar('business_timestamp', default=None)
publication_identity: ContextVar[str | None] = ContextVar('publication_identity', default=None)


def business_time():
    value = business_timestamp.get()
    return time.time() if value is None else value


def today_utc():
    return datetime.fromtimestamp(business_time(), timezone.utc).date()
