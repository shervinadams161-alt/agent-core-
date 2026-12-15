"""Agent lifecycle event emission.

One place decides what an agent status change means for the event log, so the
agent service, the runtime and task recovery cannot drift apart: every status
change emits ``agent.status_changed`` (the state machine record) and, when the
target status has one, the matching lifecycle event (``agent.ready``,
``agent.failed``, ``agent.suspended``, ``agent.archived``).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..events.bus import EventBus
from ..events.contracts import Event, EventType, agent_status_lifecycle_event_type
from ..models import AgentStatus


def emit_agent_status_changed(
    events: EventBus,
    *,
    agent_id: str,
    previous: AgentStatus,
    target: AgentStatus,
    reason: str | None,
    actor: str,
    trace_id: str | None,
    occurred_at: datetime,
) -> None:
    """Record ``previous -> target`` and its lifecycle event, if any."""
    payload: dict[str, Any] = {
        "from": previous.value,
        "to": target.value,
        "reason": reason,
        "actor": actor,
    }
    events.emit(
        Event(
            event_type=EventType.AGENT_STATUS_CHANGED,
            aggregate_type="agent",
            aggregate_id=agent_id,
            payload=payload,
            trace_id=trace_id,
            occurred_at=occurred_at,
        )
    )
    lifecycle = agent_status_lifecycle_event_type(target)
    if lifecycle is not None:
        events.emit(
            Event(
                event_type=lifecycle,
                aggregate_type="agent",
                aggregate_id=agent_id,
                payload=dict(payload),
                trace_id=trace_id,
                occurred_at=occurred_at,
            )
        )


def emit_agent_degraded(
    events: EventBus,
    *,
    agent_id: str,
    task_id: str,
    error_code: str | None,
    trace_id: str | None,
    occurred_at: datetime,
) -> None:
    """Record that an active agent's task failed terminally.

    Emitted once per terminal task failure while the agent is ``ready`` or
    ``busy``; the next ``agent.ready`` closes the episode.
    """
    events.emit(
        Event(
            event_type=EventType.AGENT_DEGRADED,
            aggregate_type="agent",
            aggregate_id=agent_id,
            payload={"task_id": task_id, "error_code": error_code},
            trace_id=trace_id,
            occurred_at=occurred_at,
        )
    )


__all__ = ["emit_agent_degraded", "emit_agent_status_changed"]
