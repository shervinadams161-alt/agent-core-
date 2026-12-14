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


# Arguments used by the policy tests; approvals must be bound to exactly these.
ARGS = {"title": "Report", "body": "Body text"}


def _approval(
    status: ApprovalStatus,
    *,
    tool: str = "mock.publish_report",
    task_id: str = "tsk_1",
    arguments: dict | None = None,
) -> Approval:
    now = utcnow()
    return Approval(
        id="apr_test",
        agent_id="agt_test",
        task_id=task_id,
        session_id="ses_test",
        tool_name=tool,
        arguments=dict(ARGS if arguments is None else arguments),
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
            arguments=ARGS,
            approval=_approval(ApprovalStatus.APPROVED),
        )
        assert decision.allowed is True
        assert decision.reason == "approved"

    def test_pending_approval_does_not_allow(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments=ARGS,
            approval=_approval(ApprovalStatus.PENDING),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_required"

    def test_rejected_approval_denies(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments=ARGS,
            approval=_approval(ApprovalStatus.REJECTED),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_rejected"

    def test_expired_approval_denies(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments=ARGS,
            approval=_approval(ApprovalStatus.EXPIRED),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_expired"

    def test_approval_for_another_task_is_not_valid(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_OTHER",
            arguments=ARGS,
            approval=_approval(ApprovalStatus.APPROVED, task_id="tsk_1"),
        )
        assert decision.allowed is False

    def test_approval_for_another_tool_is_not_valid(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments=ARGS,
            approval=_approval(ApprovalStatus.APPROVED, tool="echo"),
        )
        assert decision.allowed is False

    def test_consumed_approval_cannot_be_reused(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments=ARGS,
            approval=_approval(ApprovalStatus.CONSUMED),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_consumed"


class TestApprovalArgumentBinding:
    """An approval authorizes exactly one invocation with exactly these arguments."""

    def test_matching_arguments_allow(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments={"title": "Report", "body": "Body text"},
            approval=_approval(ApprovalStatus.APPROVED),
        )
        assert decision.allowed is True
        assert decision.reason == "approved"

    def test_different_argument_value_is_rejected(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments={"title": "Report", "body": "DIFFERENT body"},
            approval=_approval(ApprovalStatus.APPROVED),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_arguments_mismatch"
        assert decision.approval is ApprovalDecision.MISMATCH

    def test_missing_arguments_never_match(self) -> None:
        # The call supplies no arguments: must fail closed.
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments=None,
            approval=_approval(ApprovalStatus.APPROVED),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_arguments_mismatch"
        # An approval stored with no arguments must not match real arguments either.
        decision2 = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments=ARGS,
            approval=_approval(ApprovalStatus.APPROVED, arguments={}),
        )
        assert decision2.allowed is False
        assert decision2.reason == "approval_arguments_mismatch"

    def test_additional_argument_is_rejected(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments={"title": "Report", "body": "Body text", "channel": "mock-slack"},
            approval=_approval(ApprovalStatus.APPROVED),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_arguments_mismatch"

    def test_missing_argument_is_rejected(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments={"title": "Report"},
            approval=_approval(ApprovalStatus.APPROVED),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_arguments_mismatch"

    def test_reordered_json_object_keys_do_not_mismatch(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments={"body": "Body text", "title": "Report"},
            approval=_approval(ApprovalStatus.APPROVED),
        )
        assert decision.allowed is True
        assert decision.reason == "approved"

    def test_nested_objects_compare_structurally(self) -> None:
        approved = {"outer": {"b": [1, 2], "a": "x"}, "flag": True}
        reordered = {"flag": True, "outer": {"a": "x", "b": [1, 2]}}
        changed = {"flag": True, "outer": {"a": "x", "b": [2, 1]}}
        ok = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments=reordered,
            approval=_approval(ApprovalStatus.APPROVED, arguments=approved),
        )
        assert ok.allowed is True
        bad = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments=changed,
            approval=_approval(ApprovalStatus.APPROVED, arguments=approved),
        )
        assert bad.allowed is False
        assert bad.reason == "approval_arguments_mismatch"

    def test_type_strict_scalars_do_not_collide(self) -> None:
        # True != 1, 1 != 1.0, "1" != 1
        for approved_value, executed_value in [(True, 1), (1, 1.0), ("1", 1), (None, "None")]:
            decision = check_tool_permission(
                _agent({"mock.publish_report"}),
                SENSITIVE_SPEC,
                task_id="tsk_1",
                arguments={"v": executed_value},
                approval=_approval(ApprovalStatus.APPROVED, arguments={"v": approved_value}),
            )
            assert decision.allowed is False, (approved_value, executed_value)
            assert decision.reason == "approval_arguments_mismatch"

    def test_mismatch_beats_rejected_status(self) -> None:
        # A rejected approval for different arguments is still a mismatch
        # (not "rejected") so the runtime knows identity could not be verified.
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments={"title": "other", "body": "other"},
            approval=_approval(ApprovalStatus.REJECTED),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_arguments_mismatch"

    def test_arguments_equal_helper_is_deterministic(self) -> None:
        from agent_core.permissions.policy import arguments_equal

        assert arguments_equal({"a": 1, "b": 2}, {"b": 2, "a": 1}) is True
        assert arguments_equal({"a": [1, {"x": 1, "y": 2}]}, {"a": [1, {"y": 2, "x": 1}]}) is True
        assert arguments_equal({"a": 1}, {"a": 1, "b": 2}) is False
        assert arguments_equal(None, {}) is False
        assert arguments_equal({}, None) is False
        assert arguments_equal(True, 1) is False
        assert arguments_equal([1, 2], [2, 1]) is False


class TestApprovalScoping:
    def test_missing_task_id_fails_closed(self) -> None:
        # Without a task scope the approval cannot be verified -> fresh approval.
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id=None,
            arguments=ARGS,
            approval=_approval(ApprovalStatus.APPROVED),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_required"
        assert decision.requires_approval is True

    def test_approval_without_arguments_never_authorizes_supplied_arguments(self) -> None:
        decision = check_tool_permission(
            _agent({"mock.publish_report"}),
            SENSITIVE_SPEC,
            task_id="tsk_1",
            arguments=ARGS,
            approval=_approval(ApprovalStatus.APPROVED, arguments={}),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_arguments_mismatch"
