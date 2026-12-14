"""Bounded, content-free audit records for memory operations."""

from __future__ import annotations

import math
import threading
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from agent_core.errors import ValidationError
from agent_core.memory_types import _freeze, _sanitize_json, _thaw


@dataclass(frozen=True, slots=True)
class MemoryAuditEvent:
    """Metadata-only record of a memory operation; never contains memory text."""

    operation: str
    owner_id: str | None
    occurred_at: float
    record_ids: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.operation, str) or not self.operation.strip():
            raise ValidationError("memory audit operation must be a non-empty string")
        if self.owner_id is not None and not isinstance(self.owner_id, str):
            raise ValidationError("memory audit owner_id must be a string or None")
        if isinstance(self.occurred_at, bool) or not isinstance(self.occurred_at, (int, float)):
            raise ValidationError("memory audit timestamp must be numeric")
        if not math.isfinite(float(self.occurred_at)) or self.occurred_at < 0:
            raise ValidationError("memory audit timestamp must be finite and non-negative")
        ids = tuple(self.record_ids)
        if len(ids) > 1000 or any(not isinstance(item, str) for item in ids):
            raise ValidationError("memory audit record_ids must contain at most 1000 strings")
        if not isinstance(self.details, Mapping):
            raise ValidationError("memory audit details must be a mapping")
        object.__setattr__(self, "occurred_at", float(self.occurred_at))
        object.__setattr__(self, "record_ids", ids)
        object.__setattr__(self, "details", _freeze(_sanitize_json(self.details)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "owner_id": self.owner_id,
            "occurred_at": self.occurred_at,
            "record_ids": list(self.record_ids),
            "details": _thaw(self.details),
        }


class MemoryAuditSink(Protocol):
    """Pluggable sink for metadata-only memory audit events."""

    def record(self, event: MemoryAuditEvent) -> None: ...


class MemoryAuditLog:
    """Thread-safe bounded in-process audit sink.

    The default audit history is intentionally process-local and may be lost on
    restart. Applications that need durable auditing can provide their own
    ``MemoryAuditSink`` implementation.
    """

    def __init__(self, max_events: int = 10_000):
        if isinstance(max_events, bool) or not isinstance(max_events, int) or max_events < 1:
            raise ValidationError("max_events must be a positive integer")
        self._events: deque[MemoryAuditEvent] = deque(maxlen=max_events)
        self._lock = threading.Lock()

    @property
    def max_events(self) -> int:
        return self._events.maxlen or 0

    def record(self, event: MemoryAuditEvent) -> None:
        if not isinstance(event, MemoryAuditEvent):
            raise ValidationError("audit sink accepts MemoryAuditEvent values")
        with self._lock:
            self._events.append(event)

    def events(self, owner_id: str | None = None) -> tuple[MemoryAuditEvent, ...]:
        """Return immutable events, optionally scoped to one owner."""
        with self._lock:
            items = tuple(self._events)
        if owner_id is None:
            return items
        return tuple(event for event in items if event.owner_id == owner_id)

    def clear(self) -> int:
        with self._lock:
            count = len(self._events)
            self._events.clear()
            return count


__all__ = ["MemoryAuditEvent", "MemoryAuditLog", "MemoryAuditSink"]
