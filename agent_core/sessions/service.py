"""Session lifecycle service.

A session groups tasks for one agent.  Sessions can be created, activated,
idled, closed or failed; transitions are validated by the session machine.
"""

from __future__ import annotations

from typing import Any

from ..clock import Clock, SystemClock
from ..errors import ConflictError, NotFoundError, ValidationError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..ids import session_id as new_session_id
from ..lifecycle.machines import session_machine
from ..models import AgentStatus, Session, SessionStatus
from ..persistence.repositories import UnitOfWork


class SessionService:
    def __init__(self, uow: UnitOfWork, *, events: EventBus, clock: Clock | None = None) -> None:
        self._uow = uow
        self._events = events
        self._clock = clock or SystemClock()

    def create(
        self,
        *,
        agent_id: str,
        title: str = "",
        metadata: dict[str, Any] | None = None,
        trace_id: str | None = None,
    ) -> Session:
        agent = self._uow.agents.get(agent_id)
        if agent is None:
            raise NotFoundError(f"agent not found: {agent_id}", details={"agent_id": agent_id})
        if agent.status in (AgentStatus.ARCHIVED, AgentStatus.SUSPENDED):
            raise ConflictError(
                f"agent {agent_id} is {agent.status.value}; cannot open a session",
                details={"agent_status": agent.status.value},
            )
        if len(title) > 200:
            raise ValidationError("title too long (max 200)", details={"field": "title"})
        now = self._clock.now()
        session = Session(
            id=new_session_id(),
            agent_id=agent_id,
            status=SessionStatus.CREATED,
            title=title,
            metadata=dict(metadata or {}),
            created_at=now,
            updated_at=now,
        )
        self._uow.sessions.add(session)
        self._events.emit(
            Event(
                event_type=EventType.SESSION_CREATED,
                aggregate_type="session",
                aggregate_id=session.id,
                payload={"agent_id": agent_id, "title": title},
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return session

    def transition(
        self,
        session_id: str,
        target: SessionStatus,
        *,
        reason: str | None = None,
        actor: str = "operator",
        trace_id: str | None = None,
    ) -> Session:
        session = self.get(session_id)
        session_machine().require(session.status, target)
        now = self._clock.now()
        updated = session.with_status(target, at=now, reason=reason)
        self._uow.sessions.update(updated)
        self._events.emit(
            Event(
                event_type=EventType.SESSION_STATUS_CHANGED,
                aggregate_type="session",
                aggregate_id=updated.id,
                payload={
                    "from": session.status.value,
                    "to": target.value,
                    "reason": reason,
                    "actor": actor,
                },
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return updated

    def activate(self, session_id: str, *, trace_id: str | None = None) -> Session:
        return self.transition(
            session_id, SessionStatus.ACTIVE, reason="activated", trace_id=trace_id
        )

    def idle(self, session_id: str, *, trace_id: str | None = None) -> Session:
        return self.transition(session_id, SessionStatus.IDLE, reason="idled", trace_id=trace_id)

    def close(
        self, session_id: str, *, reason: str | None = None, trace_id: str | None = None
    ) -> Session:
        return self.transition(
            session_id, SessionStatus.CLOSED, reason=reason or "closed", trace_id=trace_id
        )

    def fail(
        self, session_id: str, *, reason: str | None = None, trace_id: str | None = None
    ) -> Session:
        return self.transition(
            session_id, SessionStatus.FAILED, reason=reason or "failed", trace_id=trace_id
        )

    def get(self, session_id: str) -> Session:
        session = self._uow.sessions.get(session_id)
        if session is None:
            raise NotFoundError(
                f"session not found: {session_id}", details={"session_id": session_id}
            )
        return session

    def list(self, *, agent_id: str | None = None) -> list[Session]:
        return self._uow.sessions.list(agent_id=agent_id)
