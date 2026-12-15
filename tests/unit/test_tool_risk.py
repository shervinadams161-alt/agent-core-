"""Risk levels: a tool needs operator approval when it is ``sensitive`` OR risky.

The matrix under test::

    risk      sensitive   approval required
    low       no          no
    medium    no          no
    high      no          yes
    critical  no          yes
    any       yes         yes

A missing grant is always a flat denial, whatever the risk level.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.clock import utcnow
from agent_core.errors import ValidationError
from agent_core.models import Agent, AgentStatus, Approval, ApprovalStatus, TaskStatus
from agent_core.permissions.policy import check_tool_permission
from agent_core.tools.base import (
    RiskLevel,
    ToolContext,
    ToolResult,
    ToolSpec,
    parse_risk,
    risk_at_least,
)
from agent_core.tools.builtin import make_default_registry

ARGS: dict[str, Any] = {}


def _spec(risk: RiskLevel | str, *, sensitive: bool = False, name: str = "risk.tool") -> ToolSpec:
    return ToolSpec(
        name=name,
        description="risk test tool",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        sensitive=sensitive,
        risk=risk,
    )


def _agent(allowed: set[str]) -> Agent:
    now = utcnow()
    return Agent(
        id="agt_test",
        name="risk-agent",
        description="",
        version="0.1.0",
        status=AgentStatus.READY,
        capabilities=(),
        allowed_tools=frozenset(allowed),
        max_tool_calls_per_task=10,
        created_at=now,
        updated_at=now,
    )


def _approval(status: ApprovalStatus, *, risk: str = "high") -> Approval:
    now = utcnow()
    return Approval(
        id="apr_test",
        agent_id="agt_test",
        task_id="tsk_1",
        session_id="ses_test",
        tool_name="risk.tool",
        arguments=dict(ARGS),
        status=status,
        reason="test",
        requested_at=now,
        expires_at=now + timedelta(seconds=60),
        risk=risk,
    )


class TestRiskLevel:
    def test_ordering(self) -> None:
        assert risk_at_least(RiskLevel.LOW, RiskLevel.LOW)
        assert not risk_at_least(RiskLevel.LOW, RiskLevel.MEDIUM)
        assert risk_at_least(RiskLevel.MEDIUM, RiskLevel.LOW)
        assert risk_at_least(RiskLevel.HIGH, RiskLevel.HIGH)
        assert not risk_at_least(RiskLevel.HIGH, RiskLevel.CRITICAL)
        assert risk_at_least(RiskLevel.CRITICAL, RiskLevel.HIGH)

    def test_values_are_stable_strings(self) -> None:
        assert [level.value for level in RiskLevel] == ["low", "medium", "high", "critical"]

    def test_parse_accepts_strings_and_members(self) -> None:
        assert parse_risk("high") is RiskLevel.HIGH
        assert parse_risk(RiskLevel.CRITICAL) is RiskLevel.CRITICAL

    @pytest.mark.parametrize("raw", ["", "severe", "HIGH", None, 3])
    def test_parse_rejects_unknown_levels(self, raw: Any) -> None:
        with pytest.raises(ValidationError) as exc_info:
            parse_risk(raw)
        assert exc_info.value.details["field"] == "risk"
        assert exc_info.value.details["allowed"] == ["low", "medium", "high", "critical"]

    def test_spec_defaults_to_low_and_coerces_strings(self) -> None:
        assert ToolSpec(name="t", description="", input_schema={}).risk is RiskLevel.LOW
        assert _spec("critical").risk is RiskLevel.CRITICAL

    def test_spec_rejects_an_unknown_level(self) -> None:
        with pytest.raises(ValidationError):
            _spec("extreme")

    @pytest.mark.parametrize(
        ("risk", "sensitive", "gated"),
        [
            ("low", False, False),
            ("medium", False, False),
            ("high", False, True),
            ("critical", False, True),
            ("low", True, True),
            ("critical", True, True),
        ],
    )
    def test_requires_approval(self, risk: str, sensitive: bool, gated: bool) -> None:
        assert _spec(risk, sensitive=sensitive).requires_approval is gated

    def test_to_dict_reports_risk_and_the_gate(self) -> None:
        payload = _spec("critical").to_dict()
        assert payload["risk"] == "critical"
        assert payload["requires_approval"] is True
        assert _spec("medium").to_dict()["requires_approval"] is False


class TestRiskMatrix:
    @pytest.mark.parametrize(
        ("risk", "allowed", "reason"),
        [
            ("low", True, "granted"),
            ("medium", True, "granted"),
            ("high", False, "approval_required"),
            ("critical", False, "approval_required"),
        ],
    )
    def test_granted_tool_without_approval(self, risk: str, allowed: bool, reason: str) -> None:
        decision = check_tool_permission(_agent({"risk.tool"}), _spec(risk))
        assert decision.allowed is allowed
        assert decision.reason == reason
        assert decision.risk.value == risk

    def test_sensitive_flag_still_gates_a_low_risk_tool(self) -> None:
        decision = check_tool_permission(_agent({"risk.tool"}), _spec("low", sensitive=True))
        assert decision.allowed is False
        assert decision.reason == "approval_required"
        assert decision.requires_approval is True
        assert decision.risk is RiskLevel.LOW

    @pytest.mark.parametrize("risk", ["low", "medium", "high", "critical"])
    def test_missing_grant_is_a_flat_denial_at_every_level(self, risk: str) -> None:
        decision = check_tool_permission(_agent(set()), _spec(risk), approval=_approval("approved"))
        assert decision.allowed is False
        assert decision.reason == "not_granted"
        assert decision.requires_approval is False

    @pytest.mark.parametrize(
        ("status", "allowed", "reason"),
        [
            (ApprovalStatus.APPROVED, True, "approved"),
            (ApprovalStatus.PENDING, False, "approval_required"),
            (ApprovalStatus.REJECTED, False, "approval_rejected"),
            (ApprovalStatus.EXPIRED, False, "approval_expired"),
            (ApprovalStatus.CANCELLED, False, "approval_cancelled"),
            (ApprovalStatus.CONSUMED, False, "approval_consumed"),
        ],
    )
    def test_high_risk_tool_follows_the_approval_status(
        self, status: ApprovalStatus, allowed: bool, reason: str
    ) -> None:
        decision = check_tool_permission(
            _agent({"risk.tool"}),
            _spec("high"),
            task_id="tsk_1",
            arguments=ARGS,
            approval=_approval(status),
        )
        assert decision.allowed is allowed
        assert decision.reason == reason
        assert decision.requires_approval is True
        assert decision.risk is RiskLevel.HIGH

    def test_approval_for_other_arguments_does_not_authorize(self) -> None:
        decision = check_tool_permission(
            _agent({"risk.tool"}),
            _spec("critical"),
            task_id="tsk_1",
            arguments={"other": 1},
            approval=_approval(ApprovalStatus.APPROVED),
        )
        assert decision.allowed is False
        assert decision.reason == "approval_arguments_mismatch"

    def test_decision_to_dict_carries_the_risk(self) -> None:
        payload = check_tool_permission(_agent({"risk.tool"}), _spec("medium")).to_dict()
        assert payload["risk"] == "medium"
        assert payload["allowed"] is True


class TestBuiltinRiskLevels:
    def test_builtin_levels(self) -> None:
        registry = make_default_registry()
        assert registry.spec("echo").risk is RiskLevel.LOW
        assert registry.spec("time.now").risk is RiskLevel.LOW
        assert registry.spec("math.evaluate").risk is RiskLevel.LOW
        assert registry.spec("text.summarize").risk is RiskLevel.LOW
        publish = registry.spec("mock.publish_report")
        assert publish.risk is RiskLevel.HIGH
        assert publish.sensitive is True
        assert publish.requires_approval is True

    def test_memory_tools_are_not_approval_gated(self, container: Container) -> None:
        remember = container.registry.spec("memory.remember")
        recall = container.registry.spec("memory.recall")
        assert remember.risk is RiskLevel.MEDIUM
        assert recall.risk is RiskLevel.LOW
        assert remember.requires_approval is False
        assert recall.requires_approval is False


class _RiskTool:
    def __init__(self, name: str, risk: RiskLevel | str, *, sensitive: bool = False) -> None:
        self.calls = 0
        self.spec = _spec(risk, sensitive=sensitive, name=name)

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        self.calls += 1
        return ToolResult.success({"ran": True})


def _setup(container: Container, allowed: set[str]):
    agent = container.agents.register(
        RegisterAgentRequest(name="risk-agent", allowed_tools=frozenset(allowed))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
    return agent, session


def _run(container: Container, agent: Any, session: Any, tool: str):
    task = container.tasks.create(
        agent_id=agent.id,
        session_id=session.id,
        title="risk",
        input={"tool": tool, "arguments": {}},
    )
    container.tasks.enqueue(task.id)
    return task, container.runtime.execute(task.id)


class TestRuntimeRecordsRisk:
    def test_high_risk_tool_is_parked_and_the_approval_records_the_level(
        self, container: Container
    ) -> None:
        tool = _RiskTool("risk.high", "high")
        container.registry.register(tool)
        agent, session = _setup(container, {"risk.high"})

        task, parked = _run(container, agent, session, "risk.high")
        assert parked.task.status is TaskStatus.WAITING_APPROVAL
        approval_id = parked.pending_approval_id
        assert approval_id is not None
        approval = container.approvals.get(approval_id)
        assert approval.risk == "high"
        assert "risk: high" in approval.reason
        assert tool.calls == 0  # nothing ran before the operator decided

        requested = container.events.list(aggregate_id=approval_id, event_type="approval.requested")
        assert [event["payload"]["risk"] for event in requested] == ["high"]

        container.approvals.decide(approval_id, approve=True, actor="operator")
        resumed = container.runtime.resume_after_approval(task.id)
        assert resumed.task.status is TaskStatus.SUCCEEDED
        assert tool.calls == 1
        assert container.approvals.get(approval_id).risk == "high"

    def test_critical_risk_tool_without_approval_never_executes(self, container: Container) -> None:
        tool = _RiskTool("risk.critical", RiskLevel.CRITICAL)
        container.registry.register(tool)
        agent, session = _setup(container, {"risk.critical"})
        task, parked = _run(container, agent, session, "risk.critical")
        assert parked.task.status is TaskStatus.WAITING_APPROVAL
        approval_id = parked.pending_approval_id
        assert approval_id is not None
        assert container.approvals.get(approval_id).risk == "critical"

        container.approvals.decide(approval_id, approve=False, actor="operator")
        resumed = container.runtime.resume_after_approval(task.id)
        assert resumed.task.status is TaskStatus.FAILED
        assert tool.calls == 0

    def test_medium_risk_tool_runs_without_an_approval(self, container: Container) -> None:
        tool = _RiskTool("risk.medium", "medium")
        container.registry.register(tool)
        agent, session = _setup(container, {"risk.medium"})
        task, report = _run(container, agent, session, "risk.medium")
        assert report.task.status is TaskStatus.SUCCEEDED
        assert tool.calls == 1
        assert container.approvals.list(task_id=task.id) == []

    def test_sensitive_low_risk_tool_is_still_parked(self, container: Container) -> None:
        tool = _RiskTool("risk.sensitive", "low", sensitive=True)
        container.registry.register(tool)
        agent, session = _setup(container, {"risk.sensitive"})
        _, parked = _run(container, agent, session, "risk.sensitive")
        assert parked.task.status is TaskStatus.WAITING_APPROVAL
        approval_id = parked.pending_approval_id
        assert approval_id is not None
        assert container.approvals.get(approval_id).risk == "low"
        assert tool.calls == 0
