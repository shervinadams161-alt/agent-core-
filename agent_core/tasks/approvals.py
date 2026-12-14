"""Operator approval requests for sensitive tool operations.

An approval is scoped to exactly one (agent, session, task, tool, arguments)
tuple.  Only an operator decides it (the HTTP API requires the operator key);
agents cannot decide their own approvals.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from ..clock import Clock, SystemClock
from ..errors import (
    ApprovalExpiredError,
    ApprovalNotFoundError,
    ConflictError,
    ValidationError,
)
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..ids import approval_id as new_approval_id
from ..models import Approval, ApprovalStatus
from ..persistence.repositories import UnitOfWork

DEFAULT_APPROVAL_TTL_SECONDS = 900


class ApprovalService:
    def __init__(
        self,
        uow: UnitOfWork,
        *,
        events: EventBus,
        clock: Clock | None = None,
        default_ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
    ) -> None:
        self._uow = uow
        self._events = events
        self._clock = clock or SystemClock()
        self._default_ttl = default_ttl_seconds

    def request(
        self,
        *,
        agent_id: str,
        session_id: str,
        task_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        reason: str,
        ttl_seconds: int | None = None,
        trace_id: str | None = None,
    ) -> Approval:
        ttl = self._default_ttl if ttl_seconds is None else ttl_seconds
        if ttl <= 0 or ttl > 86400:
            raise ValidationError(
                "ttl_seconds must be between 1 and 86400", details={"field": "ttl_seconds"}
            )
        now = self._clock.now()
        approval = Approval(
            id=new_approval_id(),
            agent_id=agent_id,
            task_id=task_id,
            session_id=session_id,
            tool_name=tool_name,
            arguments=dict(arguments),
            status=ApprovalStatus.PENDING,
            reason=reason,
            requested_at=now,
            expires_at=now + timedelta(seconds=ttl),
        )
        self._uow.approvals.add(approval)
        self._events.emit(
            Event(
                event_type=EventType.APPROVAL_REQUESTED,
                aggregate_type="approval",
                aggregate_id=approval.id,
                payload={
                    "task_id": task_id,
                    "agent_id": agent_id,
                    "tool_name": tool_name,
                    "expires_at": approval.expires_at.isoformat(),
                },
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return approval

    def get(self, approval_id: str) -> Approval:
        approval = self._uow.approvals.get(approval_id)
        if approval is None:
            raise ApprovalNotFoundError(
                f"approval not found: {approval_id}", details={"approval_id": approval_id}
            )
        return self._expire_if_needed(approval)

    def latest_for_task_tool(self, task_id: str, tool_name: str) -> Approval | None:
        approvals = self._uow.approvals.list(task_id=task_id)
        matching = [self._expire_if_needed(a) for a in approvals if a.tool_name == tool_name]
        return matching[-1] if matching else None

    def pending_for_task(self, task_id: str) -> Approval | None:
        """Return a still-pending (and unexpired) approval for the task, if any."""
        for approval in self._uow.approvals.list(task_id=task_id, status=ApprovalStatus.PENDING):
            if self._expire_if_needed(approval).status is ApprovalStatus.PENDING:
                return approval
        return None

    def consume(self, approval_id: str, *, actor: str = "runtime") -> Approval:
        """Mark an approved, single-use approval as consumed after execution."""
        approval = self.get(approval_id)
        if approval.status is not ApprovalStatus.APPROVED:
            raise ConflictError(
                f"only an approved approval can be consumed (status={approval.status.value})",
                details={"approval_id": approval_id},
            )
        consumed = Approval(
            id=approval.id,
            agent_id=approval.agent_id,
            task_id=approval.task_id,
            session_id=approval.session_id,
            tool_name=approval.tool_name,
            arguments=approval.arguments,
            status=ApprovalStatus.CONSUMED,
            reason=approval.reason,
            requested_at=approval.requested_at,
            expires_at=approval.expires_at,
            decided_at=approval.decided_at,
            decided_by=approval.decided_by,
            decision_reason=approval.decision_reason,
        )
        self._uow.approvals.update(consumed)
        return consumed

    def _expire_if_needed(self, approval: Approval) -> Approval:
        if approval.status is ApprovalStatus.PENDING and self._clock.now() >= approval.expires_at:
            expired = Approval(
                id=approval.id,
                agent_id=approval.agent_id,
                task_id=approval.task_id,
                session_id=approval.session_id,
                tool_name=approval.tool_name,
                arguments=approval.arguments,
                status=ApprovalStatus.EXPIRED,
                reason=approval.reason,
                requested_at=approval.requested_at,
                expires_at=approval.expires_at,
                decided_at=self._clock.now(),
                decided_by="system",
                decision_reason="expired before decision",
            )
            self._uow.approvals.update(expired)
            return expired
        return approval

    def decide(
        self,
        approval_id: str,
        *,
        approve: bool,
        actor: str,
        decision_reason: str | None = None,
        trace_id: str | None = None,
    ) -> Approval:
        approval = self._expire_if_needed(self.get(approval_id))
        if approval.status is ApprovalStatus.EXPIRED:
            raise ApprovalExpiredError(
                f"approval expired: {approval_id}", details={"approval_id": approval_id}
            )
        if approval.status is not ApprovalStatus.PENDING:
            raise ConflictError(
                f"approval already decided: {approval.status.value}",
                details={"approval_id": approval_id, "status": approval.status.value},
            )
        now = self._clock.now()
        decided = Approval(
            id=approval.id,
            agent_id=approval.agent_id,
            task_id=approval.task_id,
            session_id=approval.session_id,
            tool_name=approval.tool_name,
            arguments=approval.arguments,
            status=ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED,
            reason=approval.reason,
            requested_at=approval.requested_at,
            expires_at=approval.expires_at,
            decided_at=now,
            decided_by=actor,
            decision_reason=decision_reason,
        )
        self._uow.approvals.update(decided)
        self._events.emit(
            Event(
                event_type=EventType.APPROVAL_DECIDED,
                aggregate_type="approval",
                aggregate_id=decided.id,
                payload={
                    "task_id": decided.task_id,
                    "tool_name": decided.tool_name,
                    "status": decided.status.value,
                    "actor": actor,
                    "decision_reason": decision_reason,
                },
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return decided

    def cancel_pending_for_task(self, task_id: str, *, actor: str = "system") -> int:
        now = self._clock.now()
        cancelled = 0
        for approval in self._uow.approvals.list(task_id=task_id, status=ApprovalStatus.PENDING):
            updated = Approval(
                id=approval.id,
                agent_id=approval.agent_id,
                task_id=approval.task_id,
                session_id=approval.session_id,
                tool_name=approval.tool_name,
                arguments=approval.arguments,
                status=ApprovalStatus.CANCELLED,
                reason=approval.reason,
                requested_at=approval.requested_at,
                expires_at=approval.expires_at,
                decided_at=now,
                decided_by=actor,
                decision_reason="task cancelled",
            )
            self._uow.approvals.update(updated)
            cancelled += 1
        return cancelled

    def list(
        self, *, task_id: str | None = None, status: ApprovalStatus | None = None
    ) -> list[Approval]:
        approvals = self._uow.approvals.list(task_id=task_id, status=status)
        return [self._expire_if_needed(a) for a in approvals]
