"""Permission policy evaluation.

Decision model (default-deny):

1. The agent must have the tool name in ``allowed_tools`` — otherwise
   ``denied`` with reason ``not_granted``.
2. Tools that require approval (``sensitive``, or risk ``high`` /
   ``critical``) additionally need an operator approval.  The approval must
   be in scope (same task, same tool) **and bound to the exact arguments
   being executed** — otherwise the request is denied.
3. Everything else is ``allowed`` with reason ``granted``.

The tool's risk level travels with the decision (``PermissionDecision.risk``)
so the runtime can record it on the approval request.

Argument binding
----------------
An approval authorizes exactly one invocation with exactly the approved
arguments.  Comparison is structural (:func:`arguments_equal`):

* JSON object key order is irrelevant (``{"a":1,"b":2} == {"b":2,"a":1}``);
* nested objects are compared recursively, arrays element-wise and ordered;
* scalar types are compared strictly — ``true`` never equals ``1`` and
  ``1`` never equals ``1.0``;
* a missing argument set (``None``) or a missing/extra key never matches.

No hashing or canonical serialization is involved: the comparison is a direct
recursive walk over the two JSON-like structures, deterministic and cheap.

The policy is pure: it takes the agent, the tool spec, the invocation
arguments and an optional approval and returns a decision.  Approval lifecycle
(request/decide/expire/consume) lives in :mod:`agent_core.tasks.approvals`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from ..models import Agent, Approval, ApprovalStatus
from ..tools.base import RiskLevel, ToolSpec


class ApprovalDecision(StrEnum):
    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    REVOKED = "revoked"
    MISMATCH = "mismatch"


@dataclass(frozen=True, slots=True)
class PermissionDecision:
    allowed: bool
    reason: str
    requires_approval: bool
    approval: ApprovalDecision = ApprovalDecision.NOT_REQUIRED
    risk: RiskLevel = RiskLevel.LOW

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "requires_approval": self.requires_approval,
            "approval": self.approval.value,
            "risk": self.risk.value,
        }


def arguments_equal(left: Mapping[str, Any] | None, right: Mapping[str, Any] | None) -> bool:
    """Return True iff two JSON-like argument objects are structurally identical.

    ``None`` (arguments not supplied) never matches.  Object key order is
    ignored; scalar comparison is type-strict so ``True != 1`` and
    ``1 != 1.0``.  This is the single equality primitive shared by the
    permission policy and the approval lookup, so both boundaries agree.
    """
    if left is None or right is None:
        return False
    if not isinstance(left, Mapping) or not isinstance(right, Mapping):
        return False
    return _values_equal(dict(left), dict(right))


def _values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left is right
    if left is None or right is None:
        return left is None and right is None
    if isinstance(left, int | float) and isinstance(right, int | float):
        return type(left) is type(right) and left == right
    if isinstance(left, str) and isinstance(right, str):
        return left == right
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if set(left.keys()) != set(right.keys()):
            return False
        return all(_values_equal(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return False
        return all(_values_equal(a, b) for a, b in zip(left, right, strict=True))
    return False


def check_tool_permission(
    agent: Agent,
    tool: ToolSpec,
    *,
    task_id: str | None = None,
    session_id: str | None = None,
    arguments: Mapping[str, Any] | None = None,
    approval: Approval | None = None,
    now: datetime | None = None,
) -> PermissionDecision:
    """Evaluate whether ``agent`` may use ``tool`` for this invocation.

    ``arguments`` are the arguments about to be executed.  When ``approval``
    is supplied it must belong to the same task and tool AND its stored
    arguments must equal ``arguments`` structurally; a caller that does not
    supply ``arguments`` (``None``) fails closed with
    ``approval_arguments_mismatch``.
    """
    risk = tool.risk
    # Rule 1: explicit grant only (default-deny).  An approval can never
    # substitute for a missing grant, so this is a flat denial.
    if tool.name not in agent.allowed_tools:
        return PermissionDecision(
            allowed=False,
            reason="not_granted",
            requires_approval=False,
            risk=risk,
        )

    if not tool.requires_approval:
        return PermissionDecision(
            allowed=True,
            reason="granted",
            requires_approval=False,
            risk=risk,
        )

    # Rule 2: approval-gated tools need a matching, still-valid approval.
    if approval is not None:
        # An approval is not a transferable permission grant.  Check the owner
        # fields even for legacy rows that predate the canonical binding document.
        if approval.agent_id != agent.id or (
            session_id is not None and approval.session_id != session_id
        ):
            return PermissionDecision(
                allowed=False,
                reason="approval_required",
                requires_approval=True,
                approval=ApprovalDecision.PENDING,
                risk=risk,
            )
        if approval.binding is not None:
            bound_agent = approval.binding.get("agent_id")
            bound_task = approval.binding.get("task_id")
            bound_tool = approval.binding.get("tool_name", approval.binding.get("tool"))
            if (
                (bound_agent is not None and bound_agent != agent.id)
                or (bound_task is not None and bound_task != task_id)
                or (bound_tool is not None and bound_tool != tool.name)
                or (
                    "arguments" in approval.binding
                    and not arguments_equal(approval.binding["arguments"], arguments)
                )
            ):
                return PermissionDecision(
                    allowed=False,
                    reason="approval_arguments_mismatch",
                    requires_approval=True,
                    approval=ApprovalDecision.MISMATCH,
                    risk=risk,
                )
        moment = now or datetime.now(UTC)
        if (
            approval.status in (ApprovalStatus.PENDING, ApprovalStatus.APPROVED)
            and moment >= approval.expires_at
        ):
            return PermissionDecision(
                allowed=False,
                reason="approval_expired",
                requires_approval=True,
                approval=ApprovalDecision.EXPIRED,
                risk=risk,
            )
    if approval is None:
        return PermissionDecision(
            allowed=False,
            reason="approval_required",
            requires_approval=True,
            approval=ApprovalDecision.PENDING,
            risk=risk,
        )

    if task_id is None or approval.task_id != task_id or approval.tool_name != tool.name:
        # An approval for another task/tool, or an unverifiable one, is never
        # valid for this invocation: a fresh approval is required.
        return PermissionDecision(
            allowed=False,
            reason="approval_required",
            requires_approval=True,
            approval=ApprovalDecision.PENDING,
            risk=risk,
        )

    if not arguments_equal(arguments, approval.arguments):
        # The approval was granted for a different argument set (or the caller
        # supplied none): it must not authorize this invocation.
        return PermissionDecision(
            allowed=False,
            reason="approval_arguments_mismatch",
            requires_approval=True,
            approval=ApprovalDecision.MISMATCH,
            risk=risk,
        )

    status = approval.status
    if status is ApprovalStatus.APPROVED:
        return PermissionDecision(
            allowed=True,
            reason="approved",
            requires_approval=True,
            approval=ApprovalDecision.APPROVED,
            risk=risk,
        )
    if status is ApprovalStatus.REJECTED:
        return PermissionDecision(
            allowed=False,
            reason="approval_rejected",
            requires_approval=True,
            approval=ApprovalDecision.REJECTED,
            risk=risk,
        )
    if status is ApprovalStatus.EXPIRED:
        return PermissionDecision(
            allowed=False,
            reason="approval_expired",
            requires_approval=True,
            approval=ApprovalDecision.EXPIRED,
            risk=risk,
        )
    if status is ApprovalStatus.CANCELLED:
        return PermissionDecision(
            allowed=False,
            reason="approval_cancelled",
            requires_approval=True,
            approval=ApprovalDecision.EXPIRED,
            risk=risk,
        )
    if status is ApprovalStatus.REVOKED:
        return PermissionDecision(
            allowed=False,
            reason="approval_revoked",
            requires_approval=True,
            approval=ApprovalDecision.REVOKED,
            risk=risk,
        )
    if status is ApprovalStatus.CONSUMED:
        return PermissionDecision(
            allowed=False,
            reason="approval_consumed",
            requires_approval=True,
            approval=ApprovalDecision.EXPIRED,
            risk=risk,
        )
    return PermissionDecision(
        allowed=False,
        reason="approval_required",
        requires_approval=True,
        approval=ApprovalDecision.PENDING,
        risk=risk,
    )


class PermissionPolicy:
    """Policy facade bound to the check function (kept for DI / future policies)."""

    def check(
        self,
        agent: Agent,
        tool: ToolSpec,
        *,
        task_id: str | None = None,
        session_id: str | None = None,
        arguments: Mapping[str, Any] | None = None,
        approval: Approval | None = None,
        now: datetime | None = None,
    ) -> PermissionDecision:
        return check_tool_permission(
            agent,
            tool,
            task_id=task_id,
            session_id=session_id,
            arguments=arguments,
            approval=approval,
            now=now,
        )
