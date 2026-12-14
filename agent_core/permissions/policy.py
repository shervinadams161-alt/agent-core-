"""Permission policy evaluation.

Decision model (default-deny):

1. The agent must have the tool name in ``allowed_tools`` — otherwise
   ``denied`` with reason ``not_granted``.
2. Sensitive tools additionally require an operator approval — ``approval_required``
   unless a valid, approved, in-scope approval exists for this task/tool.
3. Everything else is ``allowed`` with reason ``granted``.

The policy is pure: it takes the agent, the tool spec and an optional approval
and returns a decision.  Approval lifecycle (request/decide/expire) lives in
:mod:`agent_core.tasks.approvals`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ..models import Agent, Approval, ApprovalStatus
from ..tools.base import ToolSpec


class ApprovalDecision(StrEnum):
    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class PermissionDecision:
    allowed: bool
    reason: str
    requires_approval: bool
    approval: ApprovalDecision = ApprovalDecision.NOT_REQUIRED

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "requires_approval": self.requires_approval,
            "approval": self.approval.value,
        }


def check_tool_permission(
    agent: Agent,
    tool: ToolSpec,
    *,
    task_id: str | None = None,
    approval: Approval | None = None,
) -> PermissionDecision:
    """Evaluate whether ``agent`` may use ``tool``.

    ``approval`` is the latest approval row for this task/tool, when one exists.
    When ``task_id`` is given, an approval belonging to a different task is
    never accepted.
    """
    # Rule 1: explicit grant only (default-deny).  An approval can never
    # substitute for a missing grant, so this is a flat denial.
    if tool.name not in agent.allowed_tools:
        return PermissionDecision(
            allowed=False,
            reason="not_granted",
            requires_approval=False,
        )

    if not tool.sensitive:
        return PermissionDecision(
            allowed=True,
            reason="granted",
            requires_approval=False,
        )

    # Rule 2: sensitive tools need a matching, still-valid approval.
    if approval is None:
        return PermissionDecision(
            allowed=False,
            reason="approval_required",
            requires_approval=True,
            approval=ApprovalDecision.PENDING,
        )

    if approval.tool_name != tool.name or (task_id is not None and approval.task_id != task_id):
        # An approval for another tool/task is never valid for this one.
        return PermissionDecision(
            allowed=False,
            reason="approval_required",
            requires_approval=True,
            approval=ApprovalDecision.PENDING,
        )

    status = approval.status
    if status is ApprovalStatus.APPROVED:
        return PermissionDecision(
            allowed=True,
            reason="approved",
            requires_approval=True,
            approval=ApprovalDecision.APPROVED,
        )
    if status is ApprovalStatus.REJECTED:
        return PermissionDecision(
            allowed=False,
            reason="approval_rejected",
            requires_approval=True,
            approval=ApprovalDecision.REJECTED,
        )
    if status is ApprovalStatus.EXPIRED:
        return PermissionDecision(
            allowed=False,
            reason="approval_expired",
            requires_approval=True,
            approval=ApprovalDecision.EXPIRED,
        )
    if status is ApprovalStatus.CANCELLED:
        return PermissionDecision(
            allowed=False,
            reason="approval_cancelled",
            requires_approval=True,
            approval=ApprovalDecision.EXPIRED,
        )
    if status is ApprovalStatus.CONSUMED:
        return PermissionDecision(
            allowed=False,
            reason="approval_consumed",
            requires_approval=True,
            approval=ApprovalDecision.EXPIRED,
        )
    return PermissionDecision(
        allowed=False,
        reason="approval_required",
        requires_approval=True,
        approval=ApprovalDecision.PENDING,
    )


class PermissionPolicy:
    """Policy facade bound to the check function (kept for DI / future policies)."""

    def check(
        self,
        agent: Agent,
        tool: ToolSpec,
        *,
        task_id: str | None = None,
        approval: Approval | None = None,
    ) -> PermissionDecision:
        return check_tool_permission(agent, tool, task_id=task_id, approval=approval)
