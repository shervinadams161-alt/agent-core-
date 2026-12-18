"""Approval gate for delegated steps, built on the existing ApprovalService.

A step marked ``requires_approval`` is checked before the supervisor dispatches
it. The gate reuses :class:`agent_core.tasks.approvals.ApprovalService` (the
same single-use, expiring, atomically decided approvals used for tools); it
does not introduce a second approval system.

Outcomes:

* ``ALLOW``   -- an approval was granted. It is NOT consumed by the check. The
  supervisor calls :meth:`DelegationApprovalGate.commit` immediately before the
  worker runs, so a dispatch that fails before the worker starts keeps the approval.
* ``PENDING`` -- an approval request exists and is awaiting a decision. The
  step is parked as WAITING; resuming the mission later re-checks it.
* ``DENIED``  -- the latest approval was rejected, expired, cancelled, or was
  already consumed.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..errors import ApprovalExpiredError, ConflictError
from ..models import ApprovalStatus
from ..tasks.approvals import ApprovalService
from .contracts import DelegatedStep

TOOL_PREFIX = "delegate:"


class GateDecision(StrEnum):
    ALLOW = "allow"
    PENDING = "pending"
    DENIED = "denied"


@dataclass(frozen=True, slots=True)
class GateOutcome:
    decision: GateDecision
    reason: str
    approval_id: str | None = None


class DelegationApprovalGate:
    """Approval checks for delegated steps, bound to one task and session.

    ApprovalService requires real agent, session, and task rows, so the caller
    supplies a task that the approval attaches to.
    """

    def __init__(
        self,
        approvals: ApprovalService,
        *,
        requester_agent_id: str,
        session_id: str,
        task_id: str,
    ) -> None:
        self._approvals = approvals
        self._requester = requester_agent_id
        self._session_id = session_id
        self._task_id = task_id

    def pending(self, step: DelegatedStep, *, mission_id: str) -> bool:
        """Read-only: True when the latest approval for this step is still undecided."""
        tool = f"{TOOL_PREFIX}{step.required_capability}"
        arguments: dict[str, Any] = {"mission_id": mission_id, "step_id": step.step_id}
        latest = self._approvals.latest_for_task_tool(self._task_id, tool, arguments=arguments)
        return latest is not None and latest.status is ApprovalStatus.PENDING

    def check(self, step: DelegatedStep, *, mission_id: str) -> GateOutcome:
        tool = f"{TOOL_PREFIX}{step.required_capability}"
        arguments: dict[str, Any] = {"mission_id": mission_id, "step_id": step.step_id}
        latest = self._approvals.latest_for_task_tool(self._task_id, tool, arguments=arguments)
        if latest is None:
            request = self._approvals.request(
                agent_id=self._requester,
                session_id=self._session_id,
                task_id=self._task_id,
                tool_name=tool,
                arguments=arguments,
                reason=f"approve delegated step {step.step_id!r} in mission {mission_id!r}",
            )
            return GateOutcome(GateDecision.PENDING, "approval requested", request.id)
        status = latest.status
        if status is ApprovalStatus.PENDING:
            return GateOutcome(GateDecision.PENDING, "awaiting approval", latest.id)
        if status is ApprovalStatus.APPROVED:
            return GateOutcome(GateDecision.ALLOW, "approved", latest.id)
        return GateOutcome(GateDecision.DENIED, f"approval {status.value}", latest.id)

    def release(self, approval_id: str) -> bool:
        """Restore an approval consumed for a dispatch whose worker never started."""
        return self._approvals.release_unused(approval_id, actor=self._requester)

    def commit(self, approval_id: str) -> GateOutcome:
        """Consume an approved approval at the dispatch commit point (single use).

        Called only when the worker is about to run. If the approval expired,
        was cancelled, or was already consumed, the step must not run.
        """
        try:
            self._approvals.consume(approval_id, actor=self._requester)
        except (ConflictError, ApprovalExpiredError) as exc:
            return GateOutcome(GateDecision.DENIED, f"approval unusable: {exc}", approval_id)
        return GateOutcome(GateDecision.ALLOW, "approval consumed", approval_id)
