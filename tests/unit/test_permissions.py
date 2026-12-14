"""Permission policy tests: default-deny, sensitive tools, approvals."""

from __future__ import annotations

from datetime import timedelta

from agent_core.clock import utcnow
from agent_core.models import Agent, AgentStatus, Approval, ApprovalStatus
from agent_core.permissions.policy import ApprovalDecision, check_tool_permission
from agent_core.tools.base import ToolSpec
from agent_core.tools.builtin import MockPublishReportTool

ECHO_SPEC = ToolSpec(
    name="echo",
    description="echo",
    input_schema={"type": "object", "properties": {}},
    sensitive=False,
)
SENSITIVE_SPEC = MockPublishReportTool.spec


def _agent(allowed: set[str]) -> Agent:
    now = utcnow()
    return Agent(
        id="agt_test",
        name="perm-agent",
        description="",
        version="0.1.0",
        status=AgentStatus.READY,
        capabilities=(),
        allowed_tools=frozenset(allowed),
        max_tool_calls_per_task=10,
        created_at=now,
        updated_at=now,
    )


def _approval(
    status: ApprovalStatus, *, tool: str = "mock.publish_report", task_id: str = "tsk_1"
) -> Approval:
    now = utcnow()
    return Approval(
        id="apr_test",
        agent_id="agt_test",
        task_id=task_id,
        session_id="ses_test",
        tool_name=tool,
        arguments={},
        status=status,
        reason="test",
        requested_at=now,
        expires_at=now + timedelta(seconds=60),
    )


class TestDefaultDeny:
    def test_tool_not_granted_is_denied(self) -> None:
        decision = check_tool_permission(_agent(set()), ECHO_SPEC)
        assert decision.allowed is False
        assert decision.reason == "not_granted"

    def test_empty_grant_denies_everything(self) -> None:
        for spec in (ECHO_SPEC, SENSITIVE_SPEC):
            assert check_tool_permission(_agent(set()), spec).allowed is False

    def test_granted_non_sensitive_tool_allowed_without_approval(self) -> None:
        decision = check_tool_permission(_agent({"echo"}), ECHO_SPEC)
        assert decision.allowed is True
        assert decision.reason == "granted"
        assert decision.requires_approval is False

    def test_grant_of_one_tool_does_not_grant_another(self) -> None:
        decision = check_tool_permission(_agent({"echo"}), SENSITIVE_SPEC)
        assert decision.allowed is False
        assert decision.reason == "not_granted"


class TestSensitiveTools:
    def test_granted_sensitive_tool_requires_approval(self) -> None:
        decision = check_tool_permission(_agent({"mock.publish_report"}), SENSITIVE_SPEC)
        assert decision.allowed is False
        assert decision.reason == "approval_required"
        assert decision.requires_approval is True
        assert decision.approval is ApprovalDecision.PENDING

    def test_approved_approval_allows(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            approval=_approval(ApprovalStatus.APPROVED),
        )
        assert decision.allowed is True
        assert decision.reason == "approved"

    def test_pending_approval_does_not_allow(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            approval=_approval(ApprovalStatus.PENDING),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_required"

    def test_rejected_approval_denies(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            approval=_approval(ApprovalStatus.REJECTED),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_rejected"

    def test_expired_approval_denies(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            approval=_approval(ApprovalStatus.EXPIRED),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_expired"

    def test_approval_for_another_task_is_not_valid(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_OTHER",
            approval=_approval(ApprovalStatus.APPROVED, task_id="tsk_1"),
        )
        assert decision.allowed is False

    def test_approval_for_another_tool_is_not_valid(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            approval=_approval(ApprovalStatus.APPROVED, tool="echo"),
        )
        assert decision.allowed is False

    def test_consumed_approval_cannot_be_reused(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            approval=_approval(ApprovalStatus.CONSUMED),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_consumed"
