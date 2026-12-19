"""Approval gates for delegated steps, against the real ApprovalService."""

from __future__ import annotations

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.models import ApprovalStatus
from agent_core.multi_agent import (
    AgentMessageBus,
    AgentProfile,
    AgentRole,
    CapabilityRegistry,
    DelegatedStep,
    SupervisorAgent,
)
from agent_core.multi_agent.approval_gate import DelegationApprovalGate
from agent_core.multi_agent.contracts import WorkerCrashedError
from agent_core.multi_agent.durable import MissionStatus, MissionStore


def _gate(container: Container) -> DelegationApprovalGate:
    agent = container.agents.register(RegisterAgentRequest(name="supervisor-gate"))
    session = container.sessions.create(agent_id=agent.id)
    container.sessions.activate(session.id)
    task = container.tasks.create(
        agent_id=agent.id,
        session_id=session.id,
        title="delegation approvals",
        input={"tool": "none", "arguments": {}},
    )
    return DelegationApprovalGate(
        container.approvals,
        requester_agent_id=agent.id,
        session_id=session.id,
        task_id=task.id,
    )


def _sup(container: Container) -> SupervisorAgent:
    reg = CapabilityRegistry()
    reg.register(
        AgentProfile(
            agent_id="worker-1",
            role=AgentRole.EXECUTOR,
            capabilities=frozenset({"deploy"}),
            max_concurrent=2,
        )
    )
    return SupervisorAgent(
        "sup-gate", reg, AgentMessageBus(), mission_store=MissionStore(container.db)
    )


class Recorder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, agent, step_id, payload) -> str:
        self.calls.append(step_id)
        return f"out-{step_id}"


def _steps() -> list[DelegatedStep]:
    return [
        DelegatedStep(step_id="gated", required_capability="deploy", requires_approval=True),
        DelegatedStep(step_id="after", required_capability="deploy", depends_on=("gated",)),
    ]


def test_gated_step_without_a_gate_fails_closed(container: Container) -> None:
    rec = Recorder()
    report = _sup(container).coordinate(_steps(), rec)
    assert rec.calls == []
    assert report.results["gated"].error_code == "approval_gate_missing"
    assert report.results["gated"].side_effects_possible is False


def test_pending_approval_parks_the_step_and_its_dependents(container: Container) -> None:
    gate = _gate(container)
    sup = _sup(container)
    rec = Recorder()
    report = sup.coordinate(_steps(), rec, coordination_id="gate-pending", approval_gate=gate)

    assert rec.calls == []
    assert report.waiting_steps == ("gated", "after")
    assert report.results["gated"].error_code == "approval_pending"
    assert report.results["after"].error_code == "dependency_waiting"
    assert sup._missions.get("gate-pending").status == MissionStatus.ACTIVE


def test_approved_step_runs_once_on_resume_and_the_approval_is_consumed(
    container: Container,
) -> None:
    gate = _gate(container)
    sup = _sup(container)
    sup.coordinate(_steps(), Recorder(), coordination_id="gate-approve", approval_gate=gate)
    approval = container.approvals.latest_for_task_tool(
        gate._task_id,
        "delegate:deploy",
        arguments={"mission_id": "gate-approve", "step_id": "gated"},
    )
    assert approval is not None
    container.approvals.decide(approval.id, approve=True, actor="operator-1")

    rec = Recorder()
    report = sup.coordinate(_steps(), rec, resume_mission_id="gate-approve", approval_gate=gate)
    assert rec.calls == ["gated", "after"]
    assert report.succeeded is True
    assert container.approvals.get(approval.id).status is ApprovalStatus.CONSUMED
    assert not gate.release(approval.id)
    assert container.approvals.get(approval.id).status is ApprovalStatus.CONSUMED
    token_row = container.db.query_one(
        "SELECT consumption_token FROM approvals WHERE id = ?", (approval.id,)
    )
    assert token_row is not None and token_row["consumption_token"] is None
    assert sup._missions.get("gate-approve").status == MissionStatus.COMPLETED


def test_rejected_approval_fails_the_step_and_the_mission(container: Container) -> None:
    gate = _gate(container)
    sup = _sup(container)
    sup.coordinate(_steps(), Recorder(), coordination_id="gate-reject", approval_gate=gate)
    approval = container.approvals.latest_for_task_tool(
        gate._task_id,
        "delegate:deploy",
        arguments={"mission_id": "gate-reject", "step_id": "gated"},
    )
    assert approval is not None
    container.approvals.decide(approval.id, approve=False, actor="operator-1")

    rec = Recorder()
    report = sup.coordinate(_steps(), rec, resume_mission_id="gate-reject", approval_gate=gate)
    assert rec.calls == []
    assert report.results["gated"].error_code == "approval_denied"
    assert sup._missions.get("gate-reject").status == MissionStatus.FAILED


def test_a_second_check_while_pending_does_not_create_a_second_request(
    container: Container,
) -> None:
    gate = _gate(container)
    sup = _sup(container)
    sup.coordinate(_steps(), Recorder(), coordination_id="gate-once", approval_gate=gate)
    sup.coordinate(_steps(), Recorder(), resume_mission_id="gate-once", approval_gate=gate)
    rows = container.db.query_all(
        "SELECT id FROM approvals WHERE task_id = ? AND tool_name = ?",
        (gate._task_id, "delegate:deploy"),
    )
    assert len(rows) == 1


@pytest.mark.parametrize("approve", [True, False])
def test_decisions_are_auditable_on_the_approval_record(
    container: Container, approve: bool
) -> None:
    gate = _gate(container)
    sup = _sup(container)
    cid = f"gate-audit-{approve}"
    sup.coordinate(_steps(), Recorder(), coordination_id=cid, approval_gate=gate)
    approval = container.approvals.latest_for_task_tool(
        gate._task_id, "delegate:deploy", arguments={"mission_id": cid, "step_id": "gated"}
    )
    assert approval is not None
    decided = container.approvals.decide(
        approval.id, approve=approve, actor="operator-audit", decision_reason="reviewed"
    )
    assert decided.decided_by == "operator-audit"
    assert decided.decision_reason == "reviewed"


# -------------------------------------------- consumption happens at dispatch only


def _approve_gated(container: Container, gate, mission_id: str) -> str:
    approval = container.approvals.latest_for_task_tool(
        gate._task_id,
        "delegate:deploy",
        arguments={"mission_id": mission_id, "step_id": "gated"},
    )
    assert approval is not None
    container.approvals.decide(approval.id, approve=True, actor="operator-1")
    return approval.id


def test_checking_an_approval_does_not_consume_it(container: Container) -> None:
    gate = _gate(container)
    sup = _sup(container)
    sup.coordinate(_steps(), Recorder(), coordination_id="gate-check", approval_gate=gate)
    approval_id = _approve_gated(container, gate, "gate-check")

    outcome = gate.check(_steps()[0], mission_id="gate-check")

    assert outcome.decision.value == "allow"
    # The check alone must not spend the approval; only the dispatch does.
    assert container.approvals.get(approval_id).status is ApprovalStatus.APPROVED


def test_dispatch_failure_before_the_worker_runs_keeps_the_approval(
    container: Container,
) -> None:
    from agent_core.multi_agent.contracts import PreExecutionError

    gate = _gate(container)
    sup = _sup(container)
    sup.coordinate(_steps(), Recorder(), coordination_id="gate-prefail", approval_gate=gate)
    approval_id = _approve_gated(container, gate, "gate-prefail")

    def unavailable(agent, step_id, payload) -> str:
        raise PreExecutionError("worker not reachable")

    report = sup.coordinate(
        _steps(),
        unavailable,
        resume_mission_id="gate-prefail",
        approval_gate=gate,
    )

    assert report.results["gated"].side_effects_possible is False
    # Nothing ran, so the approval is restored rather than spent on a dispatch that failed.
    assert container.approvals.get(approval_id).status is ApprovalStatus.APPROVED
    assert sup._missions.get("gate-prefail").status == MissionStatus.FAILED


def test_idempotent_retry_requires_a_new_exact_recipient_approval(container: Container) -> None:
    gate = _gate(container)
    registry = CapabilityRegistry(cooldown_seconds=3600, unhealthy_threshold=1)
    for agent_id in ("worker-1", "worker-2"):
        registry.register(
            AgentProfile(
                agent_id=agent_id,
                role=AgentRole.EXECUTOR,
                capabilities=frozenset({"deploy"}),
                max_concurrent=1,
            )
        )
    sup = SupervisorAgent(
        "sup-gate-retry", registry, AgentMessageBus(), mission_store=MissionStore(container.db)
    )
    step = DelegatedStep(
        step_id="gated",
        required_capability="deploy",
        requires_approval=True,
        idempotent=True,
    )
    sup.coordinate([step], Recorder(), coordination_id="gate-retry", approval_gate=gate)
    first = container.approvals.latest_for_task_tool(
        gate._task_id,
        "delegate:deploy",
        arguments={"mission_id": "gate-retry", "step_id": "gated"},
    )
    assert first is not None
    container.approvals.decide(first.id, approve=True, actor="operator-1")

    calls: list[str] = []

    def crash_then_succeed(agent, step_id, payload) -> str:
        calls.append(agent.agent_id)
        if agent.agent_id == "worker-1":
            # Keep this recipient out of the next selection, as a real health
            # transition would, while leaving worker-2 available.
            registry.record_failure("worker-1", unhealthy_threshold=1)
            raise WorkerCrashedError("worker lost")
        return "ok"

    parked = sup.coordinate(
        [step], crash_then_succeed, resume_mission_id="gate-retry", approval_gate=gate
    )

    assert calls == ["worker-1"]
    assert parked.results["gated"].error_code == "approval_pending"
    assert not gate.release(first.id)
    assert container.approvals.get(first.id).status is ApprovalStatus.CONSUMED
    # Locate the new request by its recipient rather than relying on a legacy
    # lookup, whose arguments intentionally remain the stable legacy shape.
    second = next(
        approval
        for approval in container.approvals.list(task_id=gate._task_id)
        if approval.binding and approval.binding.get("agent_id") == "worker-2"
    )
    assert second.id != first.id
    assert second.status is ApprovalStatus.PENDING
    container.approvals.decide(second.id, approve=True, actor="operator-2")

    finished = sup.coordinate(
        [step], crash_then_succeed, resume_mission_id="gate-retry", approval_gate=gate
    )

    assert finished.succeeded is True
    assert calls == ["worker-1", "worker-2"]
    assert container.approvals.get(first.id).status is ApprovalStatus.CONSUMED
    assert container.approvals.get(second.id).status is ApprovalStatus.CONSUMED
    assert not gate.release(second.id)
    assert container.approvals.get(second.id).status is ApprovalStatus.CONSUMED
