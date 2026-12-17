"""Session lifecycle service.

A session groups tasks for one agent.  Sessions can be created, activated,
idled, closed or failed; transitions are validated by the session machine.

A session may carry an absolute ``expires_at`` deadline.  Expiry is evaluated
lazily: when a task is created in the session, in every background-worker
cycle and through :meth:`SessionService.expire_due`.  An expired session is
closed with reason ``expired`` and refuses new tasks.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from ..clock import Clock, SystemClock, format_iso
from ..errors import ConflictError, NotFoundError, ValidationError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..ids import session_id as new_session_id
from ..lifecycle.machines import session_machine
from ..models import AgentStatus, Session, SessionStatus
from ..persistence.repositories import UnitOfWork

MAX_SESSION_TTL_SECONDS = 365 * 86400
#: ``list`` is a method name on the service, so annotations use this alias.
SessionList = list[Session]


class SessionService:
    def __init__(
        self,
        uow: UnitOfWork,
        *,
        events: EventBus,
        clock: Clock | None = None,
        default_ttl_seconds: int = 0,
    ) -> None:
        self._uow = uow
        self._events = events
        self._clock = clock or SystemClock()
        self._default_ttl = max(0, int(default_ttl_seconds))

    def create(
        self,
        *,
        agent_id: str,
        title: str = "",
        metadata: dict[str, Any] | None = None,
        trace_id: str | None = None,
        ttl_seconds: int | None = None,
        expires_at: datetime | None = None,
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
        deadline = self._deadline(now=now, ttl_seconds=ttl_seconds, expires_at=expires_at)
        session = Session(
            id=new_session_id(),
            agent_id=agent_id,
            status=SessionStatus.CREATED,
            title=title,
            metadata=dict(metadata or {}),
            created_at=now,
            updated_at=now,
            expires_at=deadline,
            last_activity_at=now,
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

    def _deadline(
        self, *, now: datetime, ttl_seconds: int | None, expires_at: datetime | None
    ) -> datetime | None:
        if ttl_seconds is not None and expires_at is not None:
            raise ValidationError(
                "ttl_seconds and expires_at are mutually exclusive",
                details={"fields": ["ttl_seconds", "expires_at"]},
            )
        if ttl_seconds is not None:
            if (
                isinstance(ttl_seconds, bool)
                or not isinstance(ttl_seconds, int)
                or not 1 <= ttl_seconds <= MAX_SESSION_TTL_SECONDS
            ):
                raise ValidationError(
                    f"ttl_seconds must be an integer between 1 and {MAX_SESSION_TTL_SECONDS}",
                    details={"field": "ttl_seconds"},
                )
            return now + timedelta(seconds=ttl_seconds)
        if expires_at is not None:
            if not isinstance(expires_at, datetime):
                raise ValidationError(
                    "expires_at must be a timestamp", details={"field": "expires_at"}
                )
            moment = expires_at.replace(tzinfo=UTC) if expires_at.tzinfo is None else expires_at
            moment = moment.astimezone(UTC)
            if moment <= now:
                raise ValidationError(
                    "expires_at must be in the future", details={"field": "expires_at"}
                )
            return moment
        if self._default_ttl > 0:
            return now + timedelta(seconds=self._default_ttl)
        return None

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

    def activate(
        self, session_id: str, *, actor: str = "operator", trace_id: str | None = None
    ) -> Session:
        return self.transition(
            session_id,
            SessionStatus.ACTIVE,
            reason="activated",
            actor=actor,
            trace_id=trace_id,
        )

    def idle(
        self, session_id: str, *, actor: str = "operator", trace_id: str | None = None
    ) -> Session:
        return self.transition(
            session_id, SessionStatus.IDLE, reason="idled", actor=actor, trace_id=trace_id
        )

    def close(
        self,
        session_id: str,
        *,
        reason: str | None = None,
        actor: str = "operator",
        trace_id: str | None = None,
    ) -> Session:
        return self.transition(
            session_id,
            SessionStatus.CLOSED,
            reason=reason or "closed",
            actor=actor,
            trace_id=trace_id,
        )

    def fail(
        self,
        session_id: str,
        *,
        reason: str | None = None,
        actor: str = "operator",
        trace_id: str | None = None,
    ) -> Session:
        return self.transition(
            session_id,
            SessionStatus.FAILED,
            reason=reason or "failed",
            actor=actor,
            trace_id=trace_id,
        )

    def get(self, session_id: str) -> Session:
        session = self._uow.sessions.get(session_id)
        if session is None:
            raise NotFoundError(
                f"session not found: {session_id}", details={"session_id": session_id}
            )
        return session

    def list(
        self, *, agent_id: str | None = None, limit: int | None = None, offset: int = 0
    ) -> list[Session]:
        """Sessions in creation order (oldest first), paged when asked."""
        return self._uow.sessions.list(agent_id=agent_id, limit=limit, offset=offset)

    def touch(self, session_id: str) -> Session:
        """Record activity in a session (does not change its status)."""
        session = self.get(session_id)
        updated = replace(session, last_activity_at=self._clock.now())
        self._uow.sessions.update(updated)
        return updated

    def expire_due(self, *, now: datetime | None = None) -> SessionList:
        """Close every open session whose deadline has passed."""
        moment = now or self._clock.now()
        expired: SessionList = []
        for session in self._uow.sessions.list():
            if not session.is_expired(now=moment):
                continue
            closed = self.transition(
                session.id,
                SessionStatus.CLOSED,
                reason="expired",
                actor="system",
            )
            self._events.emit(
                Event(
                    event_type=EventType.SESSION_EXPIRED,
                    aggregate_type="session",
                    aggregate_id=closed.id,
                    payload={
                        "agent_id": closed.agent_id,
                        "expired_at": format_iso(session.expires_at),
                    },
                    occurred_at=moment,
                )
            )
            expired.append(closed)
        return expired
