"""Approval gate for delegated steps, built on the persistent ApprovalService.

A flagged step is checked before any worker dispatch.  The canonical binding contains
mission, step, resolved agent, actual tool, payload, and exact arguments.  Checking does
not consume an approval; committing at the dispatch boundary consumes it once and returns
a one-time token that can only be used to release a proven pre-dispatch failure.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..errors import ApprovalExpiredError, ConflictError
from ..models import ApprovalStatus
from ..tasks.approvals import ApprovalService
from .approval_binding import (
    delegation_binding,
    legacy_delegation_arguments,
)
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
    # Internal one-time capability; never include this in API responses.
    commit_token: str | None = None


class DelegationApprovalGate:
    """Approve one exact delegated invocation through the shared approval store."""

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
        self._release_tokens: dict[str, str] = {}

    @staticmethod
    def _legacy_tool(step: DelegatedStep) -> str:
        return f"{TOOL_PREFIX}{step.required_capability}"

    @staticmethod
    def _has_exact_binding(approval: Any) -> bool:
        """Whether a row can be interpreted as an invocation-specific approval."""
        binding = approval.binding
        if not isinstance(binding, Mapping):
            return False
        required = ("mission_id", "step_id", "agent_id", "tool", "arguments", "payload")
        return all(key in binding for key in required) and binding.get("agent_id") not in (
            None,
            "",
            "unassigned",
        )

    def _binding(
        self,
        step: DelegatedStep,
        *,
        mission_id: str,
        agent_id: str,
        tool_name: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        binding = delegation_binding(
            step,
            mission_id=mission_id,
            agent_id=agent_id,
            tool_name=tool_name,
            arguments=arguments,
        )
        # Requester ownership is part of the authorization, not just the database
        # foreign keys.  It survives restart and is checked again at assignment commit.
        binding.update(
            {
                "requester_agent_id": self._requester,
                "session_id": self._session_id,
                "task_id": self._task_id,
            }
        )
        return binding

    def binding_for(
        self,
        step: DelegatedStep,
        *,
        mission_id: str,
        agent_id: str,
        tool_name: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Public canonical binding used by durable assignment commit."""
        return self._binding(
            step,
            mission_id=mission_id,
            agent_id=agent_id,
            tool_name=tool_name,
            arguments=arguments,
        )

    def _request(
        self,
        step: DelegatedStep,
        *,
        mission_id: str,
        binding: dict[str, Any],
        tool_name: str,
    ) -> Any:
        return self._approvals.request(
            agent_id=self._requester,
            session_id=self._session_id,
            task_id=self._task_id,
            tool_name=tool_name,
            # Keep the legacy lookup shape stable.  The complete identity lives in
            # ``binding`` and is what commit and durable dispatch validate.
            arguments=legacy_delegation_arguments(mission_id, step.step_id),
            binding=binding,
            reason=f"approve delegated step {step.step_id!r} in mission {mission_id!r}",
        )

    def _latest_legacy(self, step: DelegatedStep, mission_id: str) -> Any | None:
        """Find either the legacy delegate row or an exact actual-tool row."""
        expected = legacy_delegation_arguments(mission_id, step.step_id)
        matches = [
            approval
            for approval in self._approvals.list(task_id=self._task_id)
            if approval.arguments == expected
        ]
        return matches[-1] if matches else None

    def pending(
        self,
        step: DelegatedStep,
        *,
        mission_id: str,
        agent_id: str | None = None,
    ) -> bool:
        """Read-only: whether the matching latest approval is still pending."""
        if agent_id is None:
            latest = self._latest_legacy(step, mission_id)
        else:
            binding = self._binding(step, mission_id=mission_id, agent_id=agent_id)
            latest = self._approvals.latest_for_invocation(self._task_id, binding=binding)
        return latest is not None and latest.status is ApprovalStatus.PENDING

    def _supersede_placeholders(
        self, step: DelegatedStep, mission_id: str, binding: Mapping[str, Any]
    ) -> None:
        """Revoke anonymous pending requests when a concrete recipient is selected."""
        legacy_arguments = legacy_delegation_arguments(mission_id, step.step_id)
        for existing in self._approvals.list(task_id=self._task_id):
            if (
                existing.status is not ApprovalStatus.PENDING
                or existing.arguments != legacy_arguments
            ):
                continue
            old_binding = existing.binding
            if not isinstance(old_binding, Mapping):
                continue
            if (
                old_binding.get("mission_id") == mission_id
                and old_binding.get("step_id") == step.step_id
                and old_binding.get("agent_id") == "unassigned"
                and old_binding != binding
            ):
                with suppress(ConflictError):
                    # A concurrent decision won; the exact check still fails closed.
                    self._approvals.revoke(
                        existing.id,
                        actor=self._requester,
                        reason="superseded by exact recipient binding",
                    )

    def check(
        self,
        step: DelegatedStep,
        *,
        mission_id: str,
        agent_id: str | None = None,
        tool_name: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> GateOutcome:
        """Return ALLOW/PENDING/DENIED without consuming an approval.

        Omitting ``agent_id`` is a compatibility/read-only lookup.  Execution must use
        the full form; ``commit`` refuses to authorize without the complete binding.
        """
        legacy_tool = self._legacy_tool(step)
        if agent_id is None:
            latest = self._latest_legacy(step, mission_id)
            if latest is None:
                binding = self._binding(
                    step,
                    mission_id=mission_id,
                    agent_id=step.target_agent_id or "unassigned",
                    tool_name=tool_name,
                    arguments=arguments,
                )
                request = self._request(
                    step,
                    mission_id=mission_id,
                    binding=binding,
                    tool_name=legacy_tool,
                )
                return GateOutcome(GateDecision.PENDING, "approval requested", request.id)
            if latest.status is ApprovalStatus.APPROVED and not self._has_exact_binding(latest):
                # Legacy rows remain readable and decidable, but cannot authorize an
                # invocation without a concrete, exact binding.
                return GateOutcome(
                    GateDecision.DENIED,
                    "legacy approval lacks an exact invocation binding",
                    latest.id,
                )
        else:
            binding = self._binding(
                step,
                mission_id=mission_id,
                agent_id=agent_id,
                tool_name=tool_name,
                arguments=arguments,
            )
            latest = self._approvals.latest_for_invocation(self._task_id, binding=binding)
            if latest is None or latest.status is ApprovalStatus.CONSUMED:
                # A consumed approval authorizes no second invocation.  A new
                # invocation gets a fresh request; terminal denial states stay denied.
                self._supersede_placeholders(step, mission_id, binding)
                request = self._request(
                    step,
                    mission_id=mission_id,
                    binding=binding,
                    tool_name=legacy_tool,
                )
                return GateOutcome(GateDecision.PENDING, "approval requested", request.id)
        status = latest.status
        if status is ApprovalStatus.PENDING:
            return GateOutcome(GateDecision.PENDING, "awaiting approval", latest.id)
        if status is ApprovalStatus.APPROVED:
            return GateOutcome(GateDecision.ALLOW, "approved", latest.id)
        return GateOutcome(GateDecision.DENIED, f"approval {status.value}", latest.id)

    def commit(
        self,
        approval_id: str | None,
        *,
        step: DelegatedStep | None = None,
        mission_id: str | None = None,
        agent_id: str | None = None,
        tool_name: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> GateOutcome:
        """Consume an approval only for the exact binding being dispatched."""
        if approval_id is None or step is None or mission_id is None or agent_id is None:
            return GateOutcome(GateDecision.DENIED, "approval binding required", approval_id)
        binding = self._binding(
            step,
            mission_id=mission_id,
            agent_id=agent_id,
            tool_name=tool_name,
            arguments=arguments,
        )
        latest = self._approvals.latest_for_invocation(self._task_id, binding=binding)
        if (
            latest is None
            or latest.id != approval_id
            or latest.status is not ApprovalStatus.APPROVED
        ):
            return GateOutcome(
                GateDecision.DENIED,
                "approval binding or status mismatch",
                approval_id,
            )
        token = uuid.uuid4().hex
        try:
            self._approvals.consume(
                approval_id,
                actor=self._requester,
                consumption_token=token,
            )
        except (ConflictError, ApprovalExpiredError) as exc:
            return GateOutcome(GateDecision.DENIED, f"approval unusable: {exc}", approval_id)
        self._release_tokens[approval_id] = token
        return GateOutcome(GateDecision.ALLOW, "approval consumed", approval_id, token)

    def release(self, approval_id: str, *, consumption_token: str | None = None) -> bool:
        """Release only a token-bound consumption whose worker never started."""
        token = consumption_token or self._release_tokens.get(approval_id)
        if token is None:
            return False
        released = self._approvals.release_unused(
            approval_id,
            actor=self._requester,
            consumption_token=token,
        )
        if released:
            self._release_tokens.pop(approval_id, None)
        return released

    def forget(self, approval_id: str) -> None:
        """Forget a token after the durable assignment has committed it."""
        self._release_tokens.pop(approval_id, None)

    def invalidate(self, approval_id: str) -> None:
        """Retire a release capability when an attempt can no longer be undone.

        Durable assignment commit normally clears the database token first.  The
        in-process bus has no assignment row, so clearing the stored token here as
        well prevents a later caller from resurrecting a consumed approval.
        """
        token = self._release_tokens.pop(approval_id, None)
        if token is not None:
            self._approvals.clear_assignment_token(approval_id, token)


# Kept as a alias with a descriptive name for callers that used the old module.
__all__ = ["DelegationApprovalGate", "GateDecision", "GateOutcome"]
