"""Event type constants and the payload contract."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..clock import format_iso


class EventType:
    """Stable event type names (dotted, lower snake)."""

    AGENT_REGISTERED = "agent.registered"
    AGENT_STATUS_CHANGED = "agent.status_changed"
    AGENT_PERMISSIONS_CHANGED = "agent.permissions_changed"
    SESSION_CREATED = "session.created"
    SESSION_STATUS_CHANGED = "session.status_changed"
    TASK_CREATED = "task.created"
    TASK_STATUS_CHANGED = "task.status_changed"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_DECIDED = "approval.decided"
    TOOL_EXECUTED = "tool.executed"
    TOOL_DENIED = "tool.denied"


@dataclass(frozen=True, slots=True)
class Event:
    """An immutable event about a domain aggregate.

    ``payload`` must be JSON-serialisable.  ``trace_id`` optionally links the
    event to the request trace that caused it.
    """

    event_type: str
    aggregate_type: str
    aggregate_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    trace_id: str | None = None
    occurred_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.event_type,
            "aggregate_type": self.aggregate_type,
            "aggregate_id": self.aggregate_id,
            "payload": self.payload,
            "trace_id": self.trace_id,
            "occurred_at": format_iso(self.occurred_at),
        }
