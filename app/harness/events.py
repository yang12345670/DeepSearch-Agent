"""Small observability boundary; subscribers can forward events to Opik later."""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Protocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunEvent:
    run_id: str
    kind: str
    sequence: int
    attributes: dict = field(default_factory=dict)
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class EventSink(Protocol):
    def emit(self, event: RunEvent) -> None: ...


class LoggingEventSink:
    def emit(self, event: RunEvent) -> None:
        value = asdict(event)
        # Model-written explanations can quote user content. Keep them out of
        # unconditional logs without mutating the event used by other sinks.
        value['attributes'].pop('decision_summary', None)
        logger.info("harness_event %s", value)
