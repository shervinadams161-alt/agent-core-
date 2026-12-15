"""In-process event bus with persistence and subscriber fan-out."""

from __future__ import annotations

import threading
from collections.abc import Callable, Collection
from typing import Any

from ..clock import Clock, SystemClock
from ..models import EventRecord
from ..persistence.repositories import EventRepository
from .contracts import Event

Subscriber = Callable[[EventRecord], None]


class EventBus:
    def __init__(
        self,
        repository: EventRepository,
        *,
        clock: Clock | None = None,
    ) -> None:
        self._repo = repository
        self._clock = clock or SystemClock()
        self._subscribers: list[Subscriber] = []
        self._lock = threading.Lock()

    def subscribe(self, subscriber: Subscriber) -> None:
        with self._lock:
            self._subscribers.append(subscriber)

    def emit(self, event: Event) -> EventRecord:
        occurred_at = event.occurred_at or self._clock.now()
        record = EventRecord(
            id=None,
            event_type=event.event_type,
            aggregate_type=event.aggregate_type,
            aggregate_id=event.aggregate_id,
            payload=event.payload,
            trace_id=event.trace_id,
            occurred_at=occurred_at,
        )
        stored = self._repo.add(record)
        with self._lock:
            subscribers = list(self._subscribers)
        for subscriber in subscribers:
            try:
                subscriber(stored)
            except Exception:
                continue
        return stored

    def list(
        self,
        *,
        aggregate_id: str | None = None,
        aggregate_type: str | None = None,
        event_type: str | None = None,
        event_types: Collection[str] | None = None,
        after_id: int | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        records = self._repo.list(
            aggregate_id=aggregate_id,
            aggregate_type=aggregate_type,
            event_type=event_type,
            event_types=event_types,
            after_id=after_id,
            limit=limit,
            offset=offset,
        )
        return [r.to_dict() for r in records]
