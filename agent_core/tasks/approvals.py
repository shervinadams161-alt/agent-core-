"""Operator approval requests for sensitive tool operations.

An approval is scoped to exactly one (agent, session, task, tool, **exact
arguments**) tuple and authorizes a single invocation.  Only an operator
decides it (the HTTP API requires the operator key); agents cannot decide
their own approvals.

The tool's risk level is copied onto the approval when it is requested, so a
decision can be audited with the context it was made in.

State transitions are **atomic conditional updates** over SQLite
(``UPDATE approvals ... WHERE id = ? AND status = ?``):

* of two concurrent decisions on one pending approval, exactly one wins and
  the other receives ``ConflictError`` (HTTP 409);
* an approval that has reached a terminal state (``rejected``, ``cancelled``,
  ``expired``, ``consumed``) can never be rewritten;
* an expired pending approval can never be approved — the decision path first
  attempts a conditional ``pending -> expired`` transition and fails with
  ``ApprovalExpiredError``.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from ..clock import Clock, SystemClock, format_iso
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
from ..permissions.policy import arguments_equal
from ..persistence.repositories import UnitOfWork
from ..tools.base import RiskLevel, parse_risk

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

    # -- creation -----------------------------------------------------------
    def request(
        self,
        *,
        agent_id: str,
        session_id: str,
        task_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        reason: str,
        risk: RiskLevel | str = RiskLevel.HIGH,
        ttl_seconds: int | None = None,
        trace_id: str | None = None,
    ) -> Approval:
        ttl = self._default_ttl if ttl_seconds is None else ttl_seconds
        risk_level = parse_risk(risk)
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
            risk=risk_level.value,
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
                    "risk": risk_level.value,
                    "expires_at": format_iso(approval.expires_at),
                },
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return approval

    # -- queries ------------------------------------------------------------
    def get(self, approval_id: str) -> Approval:
        approval = self._uow.approvals.get(approval_id)
        if approval is None:
            raise ApprovalNotFoundError(
                f"approval not found: {approval_id}", details={"approval_id": approval_id}
            )
        return self._expire_if_needed(approval)

    def latest_for_task_tool(
        self, task_id: str, tool_name: str, *, arguments: dict[str, Any] | None = None
    ) -> Approval | None:
        """Return the most recent approval for (task, tool) — optionally for exact arguments.

        When ``arguments`` is given, only approvals whose stored arguments match
        structurally (see :func:`agent_core.permissions.policy.arguments_equal`)
        are considered, so an approval for one argument set is never returned
        for another.
        """
        approvals = self._uow.approvals.list(task_id=task_id)
        matches = [
            self._expire_if_needed(a)
            for a in approvals
            if a.tool_name == tool_name
            and (arguments is None or arguments_equal(a.arguments, arguments))
        ]
        return matches[-1] if matches else None

    def pending_for_task(
        self, task_id: str, *, tool_name: str | None = None, arguments: dict[str, Any] | None = None
    ) -> Approval | None:
        """Return a still-pending (and unexpired) approval for the task.

        Optionally narrowed to one tool and one exact argument set.
        """
        for approval in self._uow.approvals.list(task_id=task_id, status=ApprovalStatus.PENDING):
            current = self._expire_if_needed(approval)
            if current.status is not ApprovalStatus.PENDING:
                continue
            if tool_name is not None and current.tool_name != tool_name:
                continue
            if arguments is not None and not arguments_equal(current.arguments, arguments):
                continue
            return current
        return None

    def list(
        self,
        *,
        task_id: str | None = None,
        agent_id: str | None = None,
        status: ApprovalStatus | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Approval]:
        """Approvals in request order (oldest first), paged when asked."""
        approvals = self._uow.approvals.list(
            task_id=task_id,
            agent_id=agent_id,
            status=status,
            limit=limit,
            offset=offset,
        )
        return [self._expire_if_needed(a) for a in approvals]

    # -- atomic state transitions --------------------------------------------
    def release_unused(self, approval_id: str, *, actor: str = "runtime") -> bool:
        """Return a consumed approval to APPROVED because its worker never started.

        Only the runtime calls this, when a worker reports (before any side effect)
        that it did not run. It is refused once the approval has expired, so an
        expired approval stays consumed. Returns True iff this call restored it.
        """
        approval = self.get(approval_id)
        if approval.status is not ApprovalStatus.CONSUMED:
            return False
        now = self._clock.now()
        if now >= approval.expires_at:
            return False
        return self._transition(
            approval,
            from_status=ApprovalStatus.CONSUMED,
            to_status=ApprovalStatus.APPROVED,
            decided_at=format_iso(approval.decided_at) if approval.decided_at else None,
            decided_by=approval.decided_by,
            decision_reason=f"released by {actor}: worker did not start",
        )

    def _transition(
        self,
        approval: Approval,
        *,
        from_status: ApprovalStatus,
        to_status: ApprovalStatus,
        decided_at: str | None = None,
        decided_by: str | None = None,
        decision_reason: str | None = None,
    ) -> bool:
        """Attempt a conditional status change; True iff this caller won it."""
        return self._uow.approvals.transition_status(
            approval.id,
            from_status=from_status,
            to_status=to_status,
            decided_at=decided_at,
            decided_by=decided_by,
            decision_reason=decision_reason,
        )

    def _expire_if_needed(self, approval: Approval) -> Approval:
        if approval.status is not ApprovalStatus.PENDING:
            return approval
        if self._clock.now() < approval.expires_at:
            return approval
        now = self._clock.now()
        self._transition(
            approval,
            from_status=ApprovalStatus.PENDING,
            to_status=ApprovalStatus.EXPIRED,
            decided_at=format_iso(now),
            decided_by="system",
            decision_reason="expired before decision",
        )
        # Re-read: the value is authoritative whether this call won the race or not.
        return self._uow.approvals.get(approval.id) or approval

    def decide(
        self,
        approval_id: str,
        *,
        approve: bool,
        actor: str,
        decision_reason: str | None = None,
        trace_id: str | None = None,
    ) -> Approval:
        """Atomically decide a pending approval.

        Exactly one concurrent caller transitions ``pending -> approved|
        rejected``; everyone else gets a structured conflict (409) or
        ``ApprovalExpiredError`` when the approval has expired.
        """
        approval = self.get(approval_id)  # may lazily expire it
        now = self._clock.now()

        if approval.status is ApprovalStatus.EXPIRED:
            raise ApprovalExpiredError(
                f"approval expired: {approval_id}", details={"approval_id": approval_id}
            )
        if approval.status is ApprovalStatus.PENDING and now >= approval.expires_at:
            # Expired but not swept yet: attempt the pending -> expired CAS,
            # then fail with the dedicated error regardless of who won.
            self._transition(
                approval,
                from_status=ApprovalStatus.PENDING,
                to_status=ApprovalStatus.EXPIRED,
                decided_at=format_iso(now),
                decided_by="system",
                decision_reason="expired before decision",
            )
            raise ApprovalExpiredError(
                f"approval expired: {approval_id}", details={"approval_id": approval_id}
            )
        if approval.status is not ApprovalStatus.PENDING:
            raise self._already_decided(approval)

        target = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
        won = self._transition(
            approval,
            from_status=ApprovalStatus.PENDING,
            to_status=target,
            decided_at=format_iso(now),
            decided_by=actor,
            decision_reason=decision_reason,
        )
        if not won:
            # Lost the race: re-read and report what the winner decided.
            current = self._uow.approvals.get(approval_id)
            if current is None:
                raise ApprovalNotFoundError(
                    f"approval not found: {approval_id}", details={"approval_id": approval_id}
                )
            if current.status is ApprovalStatus.EXPIRED:
                raise ApprovalExpiredError(
                    f"approval expired: {approval_id}", details={"approval_id": approval_id}
                )
            raise self._already_decided(current)

        decided = self._uow.approvals.get(approval_id)
        if decided is None:  # pragma: no cover - defensive
            raise ApprovalNotFoundError(
                f"approval not found: {approval_id}", details={"approval_id": approval_id}
            )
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

    @staticmethod
    def _already_decided(approval: Approval) -> ConflictError:
        return ConflictError(
            f"approval already decided: {approval.status.value}",
            details={"approval_id": approval.id, "status": approval.status.value},
        )

    def consume(self, approval_id: str, *, actor: str = "runtime") -> Approval:
        """Mark an approved, single-use approval as consumed after execution.

        Atomic: two concurrent consumers cannot both succeed.
        """
        approval = self.get(approval_id)
        now = self._clock.now()
        if approval.status is not ApprovalStatus.APPROVED:
            raise ConflictError(
                f"only an approved approval can be consumed (status={approval.status.value})",
                details={"approval_id": approval_id},
            )
        won = self._transition(
            approval,
            from_status=ApprovalStatus.APPROVED,
            to_status=ApprovalStatus.CONSUMED,
            decided_at=format_iso(now),
            decided_by=approval.decided_by,
            decision_reason=approval.decision_reason,
        )
        if not won:
            current = self._uow.approvals.get(approval_id)
            raise ConflictError(
                "approval is no longer approved: consumed concurrently",
                details={
                    "approval_id": approval_id,
                    "status": current.status.value if current else "unknown",
                },
            )
        consumed = self._uow.approvals.get(approval_id)
        if consumed is None:  # pragma: no cover - defensive
            raise ApprovalNotFoundError(
                f"approval not found: {approval_id}", details={"approval_id": approval_id}
            )
        return consumed

    def cancel_pending_for_task(self, task_id: str, *, actor: str = "system") -> int:
        """Cancel all pending approvals of a task atomically, one CAS per row."""
        now = self._clock.now()
        cancelled = 0
        for approval in self._uow.approvals.list(task_id=task_id, status=ApprovalStatus.PENDING):
            # A pending row that is already past its expiry is expired, not
            # cancelled: sweep it first so the terminal state is truthful.
            current = self._expire_if_needed(approval)
            if current.status is not ApprovalStatus.PENDING:
                continue
            won = self._transition(
                current,
                from_status=ApprovalStatus.PENDING,
                to_status=ApprovalStatus.CANCELLED,
                decided_at=format_iso(now),
                decided_by=actor,
                decision_reason="task cancelled",
            )
            if won:
                cancelled += 1
        return cancelled
