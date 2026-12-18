"""Persistent, single-use operator approvals for sensitive operations.

An approval is scoped to one agent/session/task/tool/argument invocation.  The
legacy fields remain compatible with the canonical tool runtime; delegated work
also stores a canonical ``binding`` document containing mission, step, agent,
tool, payload, and resolved arguments.

All state changes are atomic conditional SQLite updates.  In particular, an
approved approval expires like a pending one, revocation is possible before
consumption, and a consumed approval cannot be restored without the one-time
capability issued by the delegation dispatch commit.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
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
from ..models import Approval, ApprovalStatus, TaskStatus
from ..permissions.policy import arguments_equal
from ..persistence.repositories import UnitOfWork
from ..tools.base import RiskLevel, parse_risk

DEFAULT_APPROVAL_TTL_SECONDS = 900

_STATE_LABELS: dict[tuple[ApprovalStatus, ApprovalStatus], str] = {
    (ApprovalStatus.PENDING, ApprovalStatus.EXPIRED): "expired",
    (ApprovalStatus.APPROVED, ApprovalStatus.EXPIRED): "expired",
    (ApprovalStatus.PENDING, ApprovalStatus.CANCELLED): "cancelled",
    (ApprovalStatus.APPROVED, ApprovalStatus.CANCELLED): "cancelled",
    (ApprovalStatus.PENDING, ApprovalStatus.REVOKED): "revoked",
    (ApprovalStatus.APPROVED, ApprovalStatus.REVOKED): "revoked",
    (ApprovalStatus.APPROVED, ApprovalStatus.CONSUMED): "consumed",
    (ApprovalStatus.CONSUMED, ApprovalStatus.APPROVED): "released",
}


def _binding_digest(binding: Mapping[str, Any] | None) -> str | None:
    if binding is None:
        return None
    encoded = json.dumps(binding, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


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
    def _validate_ownership(self, *, agent_id: str, session_id: str, task_id: str) -> None:
        task = self._uow.tasks.get(task_id)
        agent = self._uow.agents.get(agent_id)
        session = self._uow.sessions.get(session_id)
        if task is None or agent is None or session is None:
            raise ValidationError("approval agent, session, and task must exist")
        if (
            task.agent_id != agent_id
            or task.session_id != session_id
            or session.agent_id != agent_id
        ):
            raise ValidationError(
                "approval agent, session, and task must belong to one owner",
                details={"task_id": task_id, "agent_id": agent_id, "session_id": session_id},
            )
        if task.status in (
            TaskStatus.SUCCEEDED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
            TaskStatus.TIMED_OUT,
        ):
            raise ConflictError("cannot request an approval for a terminal task")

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
        binding: Mapping[str, Any] | None = None,
    ) -> Approval:
        ttl = self._default_ttl if ttl_seconds is None else ttl_seconds
        risk_level = parse_risk(risk)
        if ttl <= 0 or ttl > 86400:
            raise ValidationError(
                "ttl_seconds must be between 1 and 86400", details={"field": "ttl_seconds"}
            )
        self._validate_ownership(agent_id=agent_id, session_id=session_id, task_id=task_id)
        binding_doc = (
            dict(binding)
            if binding is not None
            else {
                "agent_id": agent_id,
                "session_id": session_id,
                "task_id": task_id,
                "tool_name": tool_name,
                "arguments": dict(arguments),
            }
        )
        # A caller may supply the richer delegated document, but it cannot claim a
        # different requester, session, task, canonical tool, or canonical arguments.
        # Delegated ``agent_id`` is the resolved worker and is intentionally not the
        # requester; ``requester_agent_id`` carries the owner in that schema.
        for key, expected in (
            ("requester_agent_id", agent_id),
            ("session_id", session_id),
            ("task_id", task_id),
        ):
            if key in binding_doc and binding_doc[key] != expected:
                raise ValidationError(
                    "approval binding owner does not match the request",
                    details={"field": key},
                )
        if "tool_name" in binding_doc and binding_doc["tool_name"] != tool_name:
            raise ValidationError("approval binding tool does not match the request")
        if "tool_name" in binding_doc and not arguments_equal(
            binding_doc.get("arguments"), arguments
        ):
            raise ValidationError("approval binding arguments do not match the request")
        now = self._clock.now()
        with self._uow.transaction():
            # BEGIN IMMEDIATE makes the check-and-insert one dedupe boundary across
            # threads and across SQLite connections.  Only an identical still-pending
            # request is reused; consumed/rejected/expired rows never block a new one.
            for existing in self._uow.approvals.list(task_id=task_id):
                if existing.tool_name != tool_name or existing.status is not ApprovalStatus.PENDING:
                    continue
                if now >= existing.expires_at or not arguments_equal(existing.arguments, arguments):
                    continue
                if not arguments_equal(existing.binding, binding_doc):
                    continue
                return existing
            approval = Approval(
                id=new_approval_id(),
                agent_id=agent_id,
                session_id=session_id,
                task_id=task_id,
                tool_name=tool_name,
                arguments=dict(arguments),
                status=ApprovalStatus.PENDING,
                reason=reason,
                risk=risk_level.value,
                requested_at=now,
                expires_at=now + timedelta(seconds=ttl),
                binding=binding_doc,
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
                    "binding_sha256": _binding_digest(binding_doc),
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
        """Return the latest exact task/tool/argument approval, if one exists."""
        approvals = self._uow.approvals.list(task_id=task_id)
        matches = [
            self._expire_if_needed(a)
            for a in approvals
            if a.tool_name == tool_name
            and (arguments is None or arguments_equal(a.arguments, arguments))
        ]
        return matches[-1] if matches else None

    def latest_for_binding(
        self, task_id: str, tool_name: str, *, binding: Mapping[str, Any]
    ) -> Approval | None:
        """Return the latest approval for one canonical delegated binding."""
        matches = []
        for approval in self._uow.approvals.list(task_id=task_id):
            current = self._expire_if_needed(approval)
            if current.tool_name == tool_name and arguments_equal(current.binding, binding):
                matches.append(current)
        return matches[-1] if matches else None

    def latest_for_invocation(self, task_id: str, *, binding: Mapping[str, Any]) -> Approval | None:
        """Return the latest row for one exact delegated invocation.

        The legacy ``tool_name``/``arguments`` columns intentionally retain their
        old delegated shape.  The canonical binding, rather than those columns,
        is the authority for exact delegated lookup.
        """
        matches = []
        for approval in self._uow.approvals.list(task_id=task_id):
            current = self._expire_if_needed(approval)
            if arguments_equal(current.binding, binding):
                matches.append(current)
        return matches[-1] if matches else None

    def pending_for_task(
        self, task_id: str, *, tool_name: str | None = None, arguments: dict[str, Any] | None = None
    ) -> Approval | None:
        """Return a still-pending, unexpired approval for the task."""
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
        approvals = self._uow.approvals.list(
            task_id=task_id,
            agent_id=agent_id,
            status=status,
            limit=limit,
            offset=offset,
        )
        return [self._expire_if_needed(a) for a in approvals]

    # -- atomic state transitions--------------------------------------------
    def release_unused(
        self,
        approval_id: str,
        *,
        actor: str = "runtime",
        consumption_token: str | None = None,
    ) -> bool:
        """Release only the exact pre-dispatch consumption capability.

        A normal tool approval has no token and can never be resurrected.  A
        delegation approval is releasable only with the secret token returned by
        its commit, and only while that token is still stored on the consumed row.
        """
        if not consumption_token:
            return False
        approval = self.get(approval_id)
        if approval.status is not ApprovalStatus.CONSUMED:
            return False
        if not approval.consumption_token or not hmac.compare_digest(
            approval.consumption_token, consumption_token
        ):
            return False
        now = self._clock.now()
        if now >= approval.expires_at:
            return False
        db = getattr(self._uow, "db", None)
        if db is None:
            return False
        # The token and deadline predicates are part of the UPDATE itself.  A
        # concurrent assignment commit can clear the token after the read above,
        # but it can no longer be bypassed by a later consumed->approved CAS.
        reason = f"released by {actor}: worker did not start"
        result = db.execute(
            "UPDATE approvals SET status = ?, decision_reason = ?, consumption_token = NULL "
            "WHERE id = ? AND status = ? AND consumption_token = ? AND expires_at > ?",
            (
                ApprovalStatus.APPROVED.value,
                reason,
                approval_id,
                ApprovalStatus.CONSUMED.value,
                consumption_token,
                format_iso(now),
            ),
        )
        if result.rowcount != 1:
            return False
        self._emit_state(approval_id, "released", actor, reason, now, binding=approval.binding)
        return True

    def _transition(
        self,
        approval: Approval,
        *,
        from_status: ApprovalStatus,
        to_status: ApprovalStatus,
        decided_at: str | None = None,
        decided_by: str | None = None,
        decision_reason: str | None = None,
        actor: str = "system",
        occurred_at: datetime | None = None,
        consumption_token: str | None = None,
    ) -> bool:
        won = self._uow.approvals.transition_status(
            approval.id,
            from_status=from_status,
            to_status=to_status,
            decided_at=decided_at,
            decided_by=decided_by,
            decision_reason=decision_reason,
            consumption_token=consumption_token,
        )
        label = _STATE_LABELS.get((from_status, to_status))
        if won and label is not None:
            self._emit_state(
                approval.id,
                label,
                actor,
                decision_reason or label,
                occurred_at or self._clock.now(),
                binding=approval.binding,
            )
        return won

    def _expire_if_needed(self, approval: Approval) -> Approval:
        if approval.status not in (ApprovalStatus.PENDING, ApprovalStatus.APPROVED):
            return approval
        if self._clock.now() < approval.expires_at:
            return approval
        now = self._clock.now()
        self._transition(
            approval,
            from_status=approval.status,
            to_status=ApprovalStatus.EXPIRED,
            decided_at=format_iso(now),
            decided_by="system",
            decision_reason="expired before use",
            occurred_at=now,
        )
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
        """Atomically decide one pending approval; exactly one caller wins."""
        approval = self.get(approval_id)
        now = self._clock.now()
        if approval.status is ApprovalStatus.EXPIRED:
            raise ApprovalExpiredError(
                f"approval expired: {approval_id}", details={"approval_id": approval_id}
            )
        if approval.status is ApprovalStatus.PENDING and now >= approval.expires_at:
            self._transition(
                approval,
                from_status=ApprovalStatus.PENDING,
                to_status=ApprovalStatus.EXPIRED,
                decided_at=format_iso(now),
                decided_by="system",
                decision_reason="expired before decision",
                occurred_at=now,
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
                    "binding_sha256": _binding_digest(decided.binding),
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

    def authorize_assignment(
        self,
        approval_id: str,
        *,
        binding: Mapping[str, Any],
        consumption_token: str | None = None,
    ) -> str:
        """Authorize one durable assignment inside the caller's transaction.

        An approved row is consumed here with a fresh one-time token.  A row already
        consumed by the supervisor requires that exact token.  The token is cleared by
        :meth:`clear_assignment_token` only after the assignment row is committed.
        """
        approval = self._uow.approvals.get(approval_id)
        if approval is None:
            raise ApprovalNotFoundError(
                f"approval not found: {approval_id}", details={"approval_id": approval_id}
            )
        if approval.binding is None or not arguments_equal(approval.binding, binding):
            raise ConflictError(
                "approval binding does not match the assignment",
                details={"approval_id": approval_id},
            )
        # Bind requester, session, and task as well as the delegated invocation.  These
        # fields are present in canonical delegated bindings and prevent a copied approval
        # from being attached to a different mission owner.
        for key, value in (
            ("requester_agent_id", approval.agent_id),
            ("session_id", approval.session_id),
            ("task_id", approval.task_id),
        ):
            if binding.get(key) != value:
                raise ConflictError(
                    "approval owner does not match the assignment",
                    details={"approval_id": approval_id, "field": key},
                )
        now = self._clock.now()
        if now >= approval.expires_at:
            if approval.status in (ApprovalStatus.PENDING, ApprovalStatus.APPROVED):
                self._transition(
                    approval,
                    from_status=approval.status,
                    to_status=ApprovalStatus.EXPIRED,
                    decided_at=format_iso(now),
                    decided_by="system",
                    decision_reason="expired before assignment",
                    occurred_at=now,
                )
            raise ApprovalExpiredError(
                f"approval expired: {approval_id}", details={"approval_id": approval_id}
            )
        if approval.status is ApprovalStatus.APPROVED:
            if consumption_token is not None and not hmac.compare_digest(
                approval.consumption_token or "", consumption_token
            ):
                raise ConflictError("approval consumption token mismatch")
            token = uuid.uuid4().hex
            won = self._transition(
                approval,
                from_status=ApprovalStatus.APPROVED,
                to_status=ApprovalStatus.CONSUMED,
                decided_at=format_iso(now),
                decided_by=approval.decided_by,
                decision_reason=approval.decision_reason,
                actor="assignment",
                consumption_token=token,
            )
            if not won:
                raise ConflictError(
                    "approval changed concurrently", details={"approval_id": approval_id}
                )
            return token
        if approval.status is ApprovalStatus.CONSUMED:
            if (
                not consumption_token
                or not approval.consumption_token
                or not hmac.compare_digest(approval.consumption_token, consumption_token)
            ):
                raise ConflictError(
                    "a consumed approval requires its original one-time token",
                    details={"approval_id": approval_id},
                )
            return consumption_token
        raise ConflictError(
            f"approval is not authorized for assignment (status={approval.status.value})",
            details={"approval_id": approval_id},
        )

    def clear_assignment_token(self, approval_id: str, consumption_token: str) -> bool:
        """Clear a dispatch capability after its assignment row is durable."""
        # The token predicate prevents clearing a different attempt's capability.
        db = getattr(self._uow, "db", None)
        if db is None:
            return False
        result = db.execute(
            "UPDATE approvals SET consumption_token = NULL "
            "WHERE id = ? AND status = ? AND consumption_token = ?",
            (approval_id, ApprovalStatus.CONSUMED.value, consumption_token),
        )
        return result.rowcount == 1

    def assignment_authorized(self, approval_id: str, *, binding: Mapping[str, Any]) -> bool:
        """Check durable assignment metadata without changing approval state."""
        approval = self._uow.approvals.get(approval_id)
        return bool(
            approval is not None
            and approval.status is ApprovalStatus.CONSUMED
            and approval.binding is not None
            and arguments_equal(approval.binding, binding)
            and binding.get("requester_agent_id") == approval.agent_id
            and binding.get("session_id") == approval.session_id
            and binding.get("task_id") == approval.task_id
        )

    def consume(
        self,
        approval_id: str,
        *,
        actor: str = "runtime",
        consumption_token: str | None = None,
    ) -> Approval:
        """Atomically consume an approved, unexpired, single-use approval."""
        approval = self.get(approval_id)
        if approval.status is ApprovalStatus.EXPIRED:
            raise ApprovalExpiredError(
                f"approval expired: {approval_id}", details={"approval_id": approval_id}
            )
        if approval.status is not ApprovalStatus.APPROVED:
            raise ConflictError(
                f"only an approved approval can be consumed (status={approval.status.value})",
                details={"approval_id": approval_id},
            )
        won = self._transition(
            approval,
            from_status=ApprovalStatus.APPROVED,
            to_status=ApprovalStatus.CONSUMED,
            decided_at=format_iso(self._clock.now()),
            decided_by=approval.decided_by,
            decision_reason=approval.decision_reason,
            actor=actor,
            consumption_token=consumption_token,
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

    # -- lifecycle over HTTP ------------------------------------------------
    def _cancel_to(
        self,
        approval_id: str,
        *,
        actor: str,
        reason: str,
        target: ApprovalStatus,
        allow_approved: bool = True,
    ) -> Approval:
        approval = self.get(approval_id)
        if approval.status is ApprovalStatus.EXPIRED:
            raise ApprovalExpiredError(
                f"approval expired: {approval_id}", details={"approval_id": approval_id}
            )
        allowed_statuses = (
            (ApprovalStatus.PENDING, ApprovalStatus.APPROVED)
            if allow_approved
            else (ApprovalStatus.PENDING,)
        )
        if approval.status not in allowed_statuses:
            raise self._already_decided(approval)
        now = self._clock.now()
        won = self._transition(
            approval,
            from_status=approval.status,
            to_status=target,
            decided_at=format_iso(now),
            decided_by=actor,
            decision_reason=reason or target.value,
            actor=actor,
        )
        if not won:
            current = self._uow.approvals.get(approval_id)
            if current is not None and current.status is ApprovalStatus.EXPIRED:
                raise ApprovalExpiredError(
                    f"approval expired: {approval_id}", details={"approval_id": approval_id}
                )
            raise (
                self._already_decided(current)
                if current
                else ConflictError(
                    "approval changed concurrently", details={"approval_id": approval_id}
                )
            )
        return self._uow.approvals.get(approval_id) or approval

    def cancel(self, approval_id: str, *, actor: str, reason: str = "") -> Approval:
        """Cancel/revoke a pending or approved-but-unconsumed approval."""
        return self._cancel_to(
            approval_id,
            actor=actor,
            reason=reason or "cancelled",
            target=ApprovalStatus.CANCELLED,
            allow_approved=False,
        )

    def revoke(self, approval_id: str, *, actor: str, reason: str = "") -> Approval:
        """Explicitly revoke an approval before it is consumed."""
        return self._cancel_to(
            approval_id, actor=actor, reason=reason or "revoked", target=ApprovalStatus.REVOKED
        )

    def expire_due(self) -> int:
        """Expire every pending or approved approval past its deadline."""
        now = self._clock.now()
        moved = 0
        for status in (ApprovalStatus.PENDING, ApprovalStatus.APPROVED):
            for approval in self._uow.approvals.list(status=status):
                if now < approval.expires_at:
                    continue
                won = self._transition(
                    approval,
                    from_status=status,
                    to_status=ApprovalStatus.EXPIRED,
                    decided_at=format_iso(now),
                    decided_by="system",
                    decision_reason="expired before use",
                    occurred_at=now,
                )
                if won:
                    moved += 1
        return moved

    def history(self, approval_id: str) -> Sequence[dict[str, Any]]:
        """Ordered state changes of one approval, read from the persisted event log."""
        self.get(approval_id)
        from ..events.contracts import EventType as _ET

        records = self._uow.events.list(
            aggregate_type="approval",
            aggregate_id=approval_id,
            event_types=(
                _ET.APPROVAL_REQUESTED,
                _ET.APPROVAL_DECIDED,
                _ET.APPROVAL_STATE_CHANGED,
            ),
        )
        return [
            {
                "event_type": record.event_type,
                "occurred_at": format_iso(record.occurred_at),
                "payload": dict(record.payload),
            }
            for record in records
        ]

    def _emit_state(
        self,
        approval_id: str,
        status: str,
        actor: str,
        reason: str,
        now: datetime,
        *,
        binding: Mapping[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "status": status,
            "actor": actor,
            "decision_reason": reason,
        }
        digest = _binding_digest(binding)
        if digest is not None:
            payload["binding_sha256"] = digest
        self._events.emit(
            Event(
                event_type=EventType.APPROVAL_STATE_CHANGED,
                aggregate_type="approval",
                aggregate_id=approval_id,
                payload=payload,
                occurred_at=now,
            )
        )

    def _cancel_unconsumed_for_task(
        self, task_id: str, *, actor: str, target: ApprovalStatus
    ) -> int:
        now = self._clock.now()
        cancelled = 0
        for status in (ApprovalStatus.PENDING, ApprovalStatus.APPROVED):
            for approval in self._uow.approvals.list(task_id=task_id, status=status):
                current = self._expire_if_needed(approval)
                if current.status is not status:
                    continue
                won = self._transition(
                    current,
                    from_status=status,
                    to_status=target,
                    decided_at=format_iso(now),
                    decided_by=actor,
                    decision_reason="task or mission cancelled",
                    actor=actor,
                )
                if won:
                    cancelled += 1
        return cancelled

    def cancel_pending_for_task(self, task_id: str, *, actor: str = "system") -> int:
        """Cancel all still-pending approvals of a task (legacy operation)."""
        return self._cancel_unconsumed_for_task(
            task_id, actor=actor, target=ApprovalStatus.CANCELLED
        )

    def cancel_unconsumed_for_task(self, task_id: str, *, actor: str = "system") -> int:
        """Cancel pending and approved-but-unconsumed approvals on task/mission end."""
        return self._cancel_unconsumed_for_task(
            task_id, actor=actor, target=ApprovalStatus.CANCELLED
        )

    def revoke_unconsumed_for_task(self, task_id: str, *, actor: str = "system") -> int:
        """Explicitly revoke every unconsumed approval owned by a task."""
        return self._cancel_unconsumed_for_task(task_id, actor=actor, target=ApprovalStatus.REVOKED)
