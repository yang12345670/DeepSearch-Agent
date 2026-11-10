"""Pure, bounded time weighting for memory retrieval; never changes evidence."""

from __future__ import annotations

from datetime import date, datetime, timezone
import math
from numbers import Real


def timestamp(value: object) -> float | None:
    """Parse finite epoch seconds or ISO dates, treating naive dates as UTC."""
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, Real):
            result = float(value)
        else:
            if isinstance(value, str):
                value = datetime.fromisoformat(value.strip())
            elif isinstance(value, date) and not isinstance(value, datetime):
                value = datetime.combine(value, datetime.min.time())
            if not isinstance(value, datetime):
                return None
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            result = value.timestamp()
        return result if math.isfinite(result) else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def decay_factor(*, created_at: float | None, now: float, half_life_days: float,
                 blend: float, evergreen: bool = False) -> float:
    """Blend a half-life decay with a retained floor; future dates have zero age.

    Missing or invalid timestamps get the floor. Explicit authoritative defaults
    can opt out through ``evergreen`` independently of their evidence age.
    """
    if not math.isfinite(half_life_days) or half_life_days <= 0:
        raise ValueError('Memory half-life must be finite and positive')
    if not math.isfinite(blend) or not 0 <= blend <= 1:
        raise ValueError('Memory time blend must be between zero and one')
    if evergreen:
        return 1.0
    created = timestamp(created_at)
    current = timestamp(now)
    floor = 1.0 - blend
    if created is None or current is None:
        return floor
    age_days = max(0.0, (current - created) / 86400.0)
    return floor + blend * 2.0 ** (-age_days / half_life_days)
