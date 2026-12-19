"""Mission 2 adversarial coverage for the unified approval lifecycle."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.errors import (
    ApprovalExpiredError,
    ConflictError,
    PermissionDeniedError,
    ValidationError,
)
from agent_core.models import ApprovalStatus
from agent_core.multi_agent import DelegatedStep
from agent_core.multi_agent.approval_gate import DelegationApprovalGate, GateDecision
from agent_core.multi_agent.gate_context import CoordinationGateContexts
from agent_core.tools.base import ToolContext, ToolResult, ToolSpec


def _owner(container, name: str = "mission2-owner"):
    agent = container.agents.register(RegisterAgentRequest(name=name))
    session = container.sessions.create(agent_id=agent.id)
    container.sessions.activate(session.id)
    task = container.tasks.create(
        agent_id=agent.id,
        session_id=session.id,
        title="Mission 2 approval owner",
        input={"tool": "none", "arguments": {}},
    )
    return agent, session, task


def _gate(container, owner):
    agent, session, task = owner
    return DelegationApprovalGate(
        container.approvals,
        requester_agent_id=agent.id,
        session_id=session.id,
        task_id=task.id,
    )


def _commit_exact_gate(container, gate, step, mission_id: str, agent_id: str, arguments: dict):
    pending = gate.check(
        step,
        mission_id=mission_id,
        agent_id=agent_id,
        tool_name=step.required_tool,
        arguments=arguments,
    )
    assert pending.decision is GateDecision.PENDING
    approval = container.approvals.get(pending.approval_id)
    container.approvals.decide(approval.id, approve=True, actor="operator")
    committed = gate.commit(
        approval.id,
        step=step,
        mission_id=mission_id,
        agent_id=agent_id,
        tool_name=step.required_tool,
        arguments=arguments,
    )
    assert committed.decision is GateDecision.ALLOW
    assert committed.commit_token
    return approval, committed


def test_request_rejects_mismatched_owner_tuple(container) -> None:
    agent, session, task = _owner(container)
    other = container.agents.register(RegisterAgentRequest(name="mission2-other"))
    with pytest.raises(ValidationError):
        container.approvals.request(
            agent_id=other.id,
            session_id=session.id,
            task_id=task.id,
            tool_name="deploy",
            arguments={"x": 1},
            reason="wrong owner",
        )
    with pytest.raises(ValidationError):
        container.approvals.request(
            agent_id=agent.id,
            session_id=session.id,
            task_id=task.id + "missing",
            tool_name="deploy",
            arguments={"x": 1},
            reason="missing task",
        )


def test_approved_approval_expires_and_cannot_be_consumed(clock_container) -> None:
    container = clock_container
    agent, session, task = _owner(container)
    approval = container.approvals.request(
        agent_id=agent.id,
        session_id=session.id,
        task_id=task.id,
        tool_name="deploy",
        arguments={"x": 1},
        reason="short lived",
        ttl_seconds=1,
    )
    container.approvals.decide(approval.id, approve=True, actor="operator")
    container.clock.advance(2)
    assert container.approvals.get(approval.id).status is ApprovalStatus.EXPIRED
    with pytest.raises(ApprovalExpiredError):
        container.approvals.consume(approval.id)


def test_approved_approval_can_be_explicitly_revoked(container) -> None:
    agent, session, task = _owner(container)
    approval = container.approvals.request(
        agent_id=agent.id,
        session_id=session.id,
        task_id=task.id,
        tool_name="deploy",
        arguments={"x": 1},
        reason="revoke me",
    )
    container.approvals.decide(approval.id, approve=True, actor="operator")
    revoked = container.approvals.revoke(approval.id, actor="operator", reason="changed")
    assert revoked.status is ApprovalStatus.REVOKED
    with pytest.raises(ConflictError):
        container.approvals.consume(approval.id)


def test_identical_pending_requests_are_atomic(container) -> None:
    agent, session, task = _owner(container)

    def request(_: int):
        return container.approvals.request(
            agent_id=agent.id,
            session_id=session.id,
            task_id=task.id,
            tool_name="deploy",
            arguments={"x": 1},
            reason="dedupe",
        ).id

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(request, range(16)))
    assert len(set(ids)) == 1
    assert len(container.approvals.list(task_id=task.id)) == 1


def test_gate_binding_covers_agent_tool_and_exact_payload(container) -> None:
    owner = _owner(container)
    gate = _gate(container, owner)
    step = DelegatedStep(
        step_id="gated",
        required_capability="deploy",
        required_tool="deploy.tool",
        payload={"value": 1},
        requires_approval=True,
    )
    arguments = {"value": 1}
    pending = gate.check(
        step,
        mission_id="mission-1",
        agent_id="worker-a",
        arguments=arguments,
    )
    assert pending.decision is GateDecision.PENDING
    approval = container.approvals.get(pending.approval_id)
    assert approval.binding["agent_id"] == "worker-a"
    assert approval.binding["tool"] == "deploy.tool"
    container.approvals.decide(approval.id, approve=True, actor="operator")

    changed = gate.commit(
        approval.id,
        step=step,
        mission_id="mission-1",
        agent_id="worker-b",
        arguments=arguments,
    )
    assert changed.decision is GateDecision.DENIED
    assert container.approvals.get(approval.id).status is ApprovalStatus.APPROVED

    exact = gate.commit(
        approval.id,
        step=step,
        mission_id="mission-1",
        agent_id="worker-a",
        arguments=arguments,
    )
    assert exact.decision is GateDecision.ALLOW
    assert container.approvals.get(approval.id).status is ApprovalStatus.CONSUMED


def test_direct_gated_assignment_is_fail_closed(container) -> None:
    worker = container.agents.register(
        RegisterAgentRequest(name="mission2-worker", capabilities={"deploy"})
    )
    mission_id = container.missions.create(
        [DelegatedStep(step_id="g", required_capability="deploy", requires_approval=True)],
        trace_id="mission2-test",
    )
    with pytest.raises(PermissionDeniedError):
        container.mission_requests.open_assignment(mission_id, "g", worker.id)


class _SensitiveTool:
    spec = ToolSpec(
        name="mission2.sensitive",
        description="sensitive test tool",
        input_schema={"type": "object"},
        sensitive=True,
    )

    def execute(self, arguments, context):
        return ToolResult.success({"ran": True})


def test_direct_assignment_requires_and_consumes_exact_approval(container) -> None:
    container.agents.register(
        RegisterAgentRequest(name="mission2-direct-worker", capabilities={"deploy"})
    )
    mission_id = container.missions.create(
        [DelegatedStep(step_id="g", required_capability="deploy", requires_approval=True)],
        trace_id="direct-assignment-test",
    )
    container.missions.run(mission_id)
    approval = container.approvals.list()[0]
    container.approvals.decide(approval.id, approve=True, actor="operator")
    assignment = container.mission_requests.open_assignment(
        mission_id,
        "g",
        approval.binding["agent_id"],
        approval_id=approval.id,
        approval_binding=approval.binding,
    )
    assert assignment["approval_id"] == approval.id
    assert container.approvals.get(approval.id).status is ApprovalStatus.CONSUMED
    # Replaying the same authorized assignment is a continuation, not a second consume.
    replay = container.mission_requests.open_assignment(
        mission_id,
        "g",
        approval.binding["agent_id"],
        approval_id=approval.id,
        approval_binding=approval.binding,
    )
    assert replay["request_id"] == assignment["request_id"]


def test_coordinate_runtime_resumes_same_invocation(container) -> None:
    container.agents.register(
        RegisterAgentRequest(
            name="mission2-runtime-worker",
            capabilities={"deploy"},
            allowed_tools={"echo"},
        )
    )
    coordination_id = "mission2-coordination"
    gate = CoordinationGateContexts(
        db=container.db,
        agents=container.agents,
        sessions=container.sessions,
        tasks=container.tasks,
        approvals=container.approvals,
    ).gate(coordination_id, create=True)
    step = DelegatedStep(
        step_id="s",
        required_capability="deploy",
        payload={"tool": "echo", "arguments": {"message": "hello"}},
        requires_approval=True,
    )
    kwargs = {
        "agent_service": container.agents,
        "session_service": container.sessions,
        "task_service": container.tasks,
        "runtime": container.runtime,
        "coordination_id": coordination_id,
        "approval_gate": gate,
    }
    first = container.supervisor.coordinate_runtime([step], **kwargs)
    assert first.results["s"].error_code == "approval_pending"
    assert not [
        task
        for task in container.tasks.list()
        if task.metadata.get("coordination_id") == coordination_id
        and task.metadata.get("delegated_step_id")
    ]
    approval = container.approvals.list()[0]
    container.approvals.decide(approval.id, approve=True, actor="operator")
    second = container.supervisor.coordinate_runtime(
        [step], resume_mission_id=coordination_id, **kwargs
    )
    assert second.succeeded
    tasks = [
        task
        for task in container.tasks.list()
        if task.metadata.get("coordination_id") == coordination_id
        and task.metadata.get("delegated_step_id")
    ]
    assert len(tasks) == 1
    assert tasks[0].status.value == "succeeded"


def test_coordination_cancel_closes_gate_task_and_approvals(container) -> None:
    coordination_id = "mission2-coordination-cancel"
    contexts = CoordinationGateContexts(
        db=container.db,
        agents=container.agents,
        sessions=container.sessions,
        tasks=container.tasks,
        approvals=container.approvals,
    )
    gate = contexts.gate(coordination_id, create=True)
    assert gate is not None
    step = DelegatedStep(step_id="s", required_capability="deploy", requires_approval=True)
    report = container.supervisor.coordinate(
        [step],
        lambda *_: "must not run",
        coordination_id=coordination_id,
        approval_gate=gate,
    )
    assert report.results["s"].error_code == "approval_pending"
    approval = container.approvals.list(task_id=gate._task_id)[0]
    container.approvals.decide(approval.id, approve=True, actor="operator")

    container.missions.cancel(coordination_id, actor="operator")

    assert container.approvals.get(approval.id).status is ApprovalStatus.CANCELLED
    assert container.tasks.get(gate._task_id).status.value == "cancelled"


def test_deadline_closes_approved_gate_approval(clock_container) -> None:
    container = clock_container
    mission_id = container.missions.create(
        [DelegatedStep(step_id="s", required_capability="deploy", requires_approval=True)],
        trace_id="deadline-gate-cleanup",
        deadline_seconds=60,
    )
    report = container.missions.run(mission_id)
    assert report.results["s"].error_code == "approval_pending"
    approval = container.approvals.list()[0]
    container.approvals.decide(approval.id, approve=True, actor="operator")
    gate_task = container.db.query_one(
        "SELECT task_id FROM mission_gate_contexts WHERE mission_id = ?", (mission_id,)
    )
    assert gate_task is not None

    container.clock.advance(61)
    container.mission_scheduler.tick(wait=True)

    assert container.missions.mission(mission_id).status == "failed"
    assert container.approvals.get(approval.id).status is ApprovalStatus.CANCELLED
    assert container.tasks.get(gate_task["task_id"]).status.value == "cancelled"


def test_pruned_coordination_does_not_reuse_gate_context(container) -> None:
    coordination_id = "mission2-pruned-coordination"
    contexts = CoordinationGateContexts(
        db=container.db,
        agents=container.agents,
        sessions=container.sessions,
        tasks=container.tasks,
        approvals=container.approvals,
    )
    old_gate = contexts.gate(coordination_id, create=True)
    assert old_gate is not None
    step = DelegatedStep(step_id="s", required_capability="deploy", requires_approval=True)
    container.supervisor.coordinate(
        [step],
        lambda *_: "must not run",
        coordination_id=coordination_id,
        approval_gate=old_gate,
    )
    old_approval = container.approvals.list(task_id=old_gate._task_id)[0]
    container.missions.cancel(coordination_id, actor="operator")
    container.db.execute(
        "UPDATE coordination_missions SET updated_at = ? WHERE mission_id = ?",
        ("2026-01-01T00:00:00Z", coordination_id),
    )

    container.mission_store.prune(updated_before="2026-02-01T00:00:00Z")

    assert (
        container.db.query_one(
            "SELECT 1 FROM coordination_gate_contexts WHERE coordination_id = ?",
            (coordination_id,),
        )
        is None
    )
    new_gate = contexts.gate(coordination_id, create=True)
    assert new_gate is not None
    assert new_gate._task_id != old_gate._task_id
    report = container.supervisor.coordinate(
        [step],
        lambda *_: "must not run",
        coordination_id=coordination_id,
        approval_gate=new_gate,
    )
    assert report.results["s"].error_code == "approval_pending"
    new_approvals = container.approvals.list(task_id=new_gate._task_id)
    assert len(new_approvals) == 1
    assert new_approvals[0].id != old_approval.id


def test_handoff_requires_approval_for_new_recipient(container) -> None:
    first = container.agents.register(
        RegisterAgentRequest(name="mission2-handoff-a", capabilities={"deploy"})
    )
    second = container.agents.register(
        RegisterAgentRequest(name="mission2-handoff-b", capabilities={"review"})
    )
    mission_id = container.missions.create(
        [
            DelegatedStep(
                step_id="s",
                required_capability="deploy",
                allowed_handoffs=("review",),
                requires_approval=True,
                idempotent=True,
            )
        ],
        trace_id="handoff-test",
    )
    container.missions.run(mission_id)
    original = container.approvals.list()[0]
    container.approvals.decide(original.id, approve=True, actor="operator")
    container.missions.run(mission_id)
    assignment = container.mission_requests.latest_assignment(mission_id, "s")
    container.mission_requests.create_handoff(
        mission_id,
        "s",
        assignment["agent_id"],
        correlation_id="handoff-1",
        capability="review",
        reason="",
        allowed_handoffs=("review",),
        base_capability="deploy",
        known_capabilities=frozenset({"deploy", "review"}),
    )
    parked = container.missions.run(mission_id)
    assert parked.results["s"].error_code == "approval_pending"
    pending = [a for a in container.approvals.list() if a.status.value == "pending"]
    assert len(pending) == 1
    assert pending[0].binding["agent_id"] == second.id
    assert pending[0].binding["agent_id"] != first.id
    container.approvals.decide(pending[0].id, approve=True, actor="operator")
    container.missions.run(mission_id)
    moved = container.mission_requests.latest_assignment(mission_id, "s")
    assert moved["agent_id"] == second.id
    assert moved["approval_id"] == pending[0].id


def test_registry_requires_runtime_capability(container) -> None:
    container.registry.register(_SensitiveTool())
    context = ToolContext(task_id="t", agent_id="a", session_id="s")
    result, _ = container.registry.execute("mission2.sensitive", {}, context)
    assert not result.ok
    assert result.error["code"] == "approval_required"
    capability = container.registry._grant_execution("mission2.sensitive")
    result, _ = container.registry.execute(
        "mission2.sensitive", {}, context, execution_capability=capability
    )
    assert result.ok
    result, _ = container.registry.execute(
        "mission2.sensitive", {}, context, execution_capability=capability
    )
    assert not result.ok


def test_assignment_recipient_mismatch_is_rejected_before_consumption(container) -> None:
    first = container.agents.register(
        RegisterAgentRequest(name="mission2-recipient-a", capabilities={"deploy"})
    )
    second = container.agents.register(
        RegisterAgentRequest(name="mission2-recipient-b", capabilities={"deploy"})
    )
    mission_id = container.missions.create(
        [DelegatedStep(step_id="g", required_capability="deploy", requires_approval=True)],
        trace_id="recipient-mismatch",
    )
    container.missions.run(mission_id)
    approval = container.approvals.list()[0]
    container.approvals.decide(approval.id, approve=True, actor="operator")

    other = second if approval.binding["agent_id"] == first.id else first
    with pytest.raises(PermissionDeniedError):
        container.mission_requests.open_assignment(
            mission_id,
            "g",
            other.id,
            approval_id=approval.id,
            approval_binding=approval.binding,
        )
    assert container.approvals.get(approval.id).status is ApprovalStatus.APPROVED
    assert container.mission_requests.latest_assignment(mission_id, "g") is None
    assert first.id != second.id


def test_legacy_approved_row_cannot_authorize_an_exact_invocation(container) -> None:
    owner = _owner(container)
    gate = _gate(container, owner)
    step = DelegatedStep(
        step_id="gated",
        required_capability="deploy",
        requires_approval=True,
    )
    legacy = container.approvals.request(
        agent_id=owner[0].id,
        session_id=owner[1].id,
        task_id=owner[2].id,
        tool_name="delegate:deploy",
        arguments={"mission_id": "legacy-mission", "step_id": "gated"},
        reason="legacy row",
    )
    container.db.execute("UPDATE approvals SET binding_json = NULL WHERE id = ?", (legacy.id,))
    container.approvals.decide(legacy.id, approve=True, actor="operator")

    compatibility = gate.check(step, mission_id="legacy-mission")
    assert compatibility.decision is GateDecision.DENIED
    exact = gate.check(
        step,
        mission_id="legacy-mission",
        agent_id="worker-a",
        arguments={},
    )
    assert exact.decision is GateDecision.PENDING
    assert exact.approval_id != legacy.id
    committed = gate.commit(
        legacy.id,
        step=step,
        mission_id="legacy-mission",
        agent_id="worker-a",
        arguments={},
    )
    assert committed.decision is GateDecision.DENIED
    assert container.approvals.get(legacy.id).status is ApprovalStatus.APPROVED


def test_expired_assignment_redispatch_requires_a_fresh_approval(clock_container) -> None:
    container = clock_container
    first = container.agents.register(
        RegisterAgentRequest(name="mission2-redispatch-a", capabilities={"deploy"})
    )
    second = container.agents.register(
        RegisterAgentRequest(name="mission2-redispatch-b", capabilities={"deploy"})
    )
    mission_id = container.missions.create(
        [
            DelegatedStep(
                step_id="g",
                required_capability="deploy",
                requires_approval=True,
                idempotent=True,
            )
        ],
        trace_id="redispatch-approval",
    )
    container.missions.run(mission_id)
    original = container.approvals.list()[0]
    container.approvals.decide(original.id, approve=True, actor="operator")
    container.missions.run(mission_id)
    assignment = container.mission_requests.latest_assignment(mission_id, "g")
    assert assignment is not None

    container.clock.advance(61)
    container.mission_requests.expire_overdue_leases()
    parked = container.missions.run(mission_id)
    assert parked.results["g"].error_code == "approval_pending"
    pending = [a for a in container.approvals.list() if a.status.value == "pending"]
    assert len(pending) == 1
    assert pending[0].id != original.id
    assert pending[0].binding["agent_id"] != assignment["agent_id"]
    assert container.approvals.get(original.id).status is ApprovalStatus.CONSUMED

    container.approvals.decide(pending[0].id, approve=True, actor="operator")
    container.missions.run(mission_id)
    reassigned = container.mission_requests.latest_assignment(mission_id, "g")
    assert reassigned is not None
    assert reassigned["agent_id"] == pending[0].binding["agent_id"]
    assert reassigned["approval_id"] == pending[0].id
    assert {first.id, second.id} == {assignment["agent_id"], reassigned["agent_id"]}


def test_worker_cannot_report_on_tampered_gated_assignment(container) -> None:
    worker = container.agents.register(
        RegisterAgentRequest(name="mission2-tampered-worker", capabilities={"deploy"})
    )
    mission_id = container.missions.create(
        [DelegatedStep(step_id="g", required_capability="deploy", requires_approval=True)],
        trace_id="tampered-assignment",
    )
    container.missions.run(mission_id)
    approval = container.approvals.list()[0]
    container.approvals.decide(approval.id, approve=True, actor="operator")
    assignment = container.mission_requests.open_assignment(
        mission_id,
        "g",
        approval.binding["agent_id"],
        approval_id=approval.id,
        approval_binding=approval.binding,
    )
    container.db.execute(
        "UPDATE mission_requests SET approval_binding_json = ? WHERE request_id = ?",
        ("{}", assignment["request_id"]),
    )

    with pytest.raises(PermissionDeniedError):
        container.mission_requests.record_worker_result(
            mission_id,
            "g",
            assignment["agent_id"],
            correlation_id="tampered-result",
            outcome="succeeded",
            output="must not be accepted",
        )
    assert container.mission_requests.get(assignment["request_id"])["state"] == "open"
    assert assignment["agent_id"] == worker.id


def test_approved_gate_expiry_fails_closed_before_assignment(clock_container) -> None:
    container = clock_container
    container.agents.register(
        RegisterAgentRequest(name="mission2-expiry-worker", capabilities={"deploy"})
    )
    mission_id = container.missions.create(
        [DelegatedStep(step_id="g", required_capability="deploy", requires_approval=True)],
        trace_id="approved-expiry",
    )
    container.missions.run(mission_id)
    approval = container.approvals.list()[0]
    container.approvals.decide(approval.id, approve=True, actor="operator")
    container.clock.advance(901)

    report = container.missions.run(mission_id)
    assert report.results["g"].error_code == "approval_denied"
    assert container.approvals.get(approval.id).status is ApprovalStatus.EXPIRED
    assert container.mission_requests.latest_assignment(mission_id, "g") is None


def test_revoked_gate_cannot_dispatch_or_be_reused(container) -> None:
    container.agents.register(
        RegisterAgentRequest(name="mission2-revoke-worker", capabilities={"deploy"})
    )
    mission_id = container.missions.create(
        [DelegatedStep(step_id="g", required_capability="deploy", requires_approval=True)],
        trace_id="revoked-gate",
    )
    container.missions.run(mission_id)
    approval = container.approvals.list()[0]
    container.approvals.decide(approval.id, approve=True, actor="operator")
    container.approvals.revoke(approval.id, actor="operator", reason="invocation changed")

    report = container.missions.run(mission_id)
    assert report.results["g"].error_code == "approval_denied"
    assert container.approvals.get(approval.id).status is ApprovalStatus.REVOKED
    assert container.mission_requests.latest_assignment(mission_id, "g") is None


def test_missing_stored_definition_invalidates_gated_assignment(container) -> None:
    container.agents.register(
        RegisterAgentRequest(name="mission2-missing-definition-worker", capabilities={"deploy"})
    )
    mission_id = container.missions.create(
        [DelegatedStep(step_id="g", required_capability="deploy", requires_approval=True)],
        trace_id="missing-definition",
    )
    container.missions.run(mission_id)
    approval = container.approvals.list()[0]
    container.approvals.decide(approval.id, approve=True, actor="operator")
    assignment = container.mission_requests.open_assignment(
        mission_id,
        "g",
        approval.binding["agent_id"],
        approval_id=approval.id,
        approval_binding=approval.binding,
    )
    container.db.execute(
        "DELETE FROM mission_steps WHERE mission_id = ? AND step_id = ?", (mission_id, "g")
    )

    with pytest.raises(PermissionDeniedError):
        container.mission_requests.record_worker_result(
            mission_id,
            "g",
            assignment["agent_id"],
            correlation_id="missing-definition-result",
            outcome="succeeded",
            output="must not be accepted",
        )
    assert container.mission_requests.get(assignment["request_id"])["state"] == "open"


def test_pre_dispatch_release_is_single_use(container) -> None:
    owner = _owner(container)
    gate = _gate(container, owner)
    step = DelegatedStep(
        step_id="release",
        required_capability="deploy",
        payload={"value": 1},
        requires_approval=True,
    )
    approval, committed = _commit_exact_gate(
        container, gate, step, "release-mission", "worker-a", {"value": 1}
    )

    assert not gate.release(approval.id, consumption_token="wrong-token")
    assert container.approvals.get(approval.id).status is ApprovalStatus.CONSUMED
    assert gate.release(approval.id)
    assert container.approvals.get(approval.id).status is ApprovalStatus.APPROVED
    assert not gate.release(approval.id, consumption_token=committed.commit_token)


def test_release_token_is_checked_at_the_atomic_update(container, monkeypatch) -> None:
    owner = _owner(container)
    gate = _gate(container, owner)
    step = DelegatedStep(
        step_id="release-race",
        required_capability="deploy",
        payload={"value": 1},
        requires_approval=True,
    )
    approval, committed = _commit_exact_gate(
        container, gate, step, "release-race-mission", "worker-a", {"value": 1}
    )
    service = container.approvals
    original_get = service.get

    def clear_token_after_read(approval_id: str):
        current = original_get(approval_id)
        container.db.execute(
            "UPDATE approvals SET consumption_token = NULL WHERE id = ?", (approval_id,)
        )
        return current

    monkeypatch.setattr(service, "get", clear_token_after_read)
    assert not service.release_unused(approval.id, consumption_token=committed.commit_token)
    monkeypatch.setattr(service, "get", original_get)
    assert container.approvals.get(approval.id).status is ApprovalStatus.CONSUMED
    assert not gate.release(approval.id, consumption_token=committed.commit_token)


def test_expired_consumed_approval_cannot_be_released(clock_container) -> None:
    container = clock_container
    owner = _owner(container)
    gate = _gate(container, owner)
    step = DelegatedStep(
        step_id="release-expiry",
        required_capability="deploy",
        payload={"value": 1},
        requires_approval=True,
    )
    approval, committed = _commit_exact_gate(
        container, gate, step, "release-expiry-mission", "worker-a", {"value": 1}
    )
    container.clock.advance(901)

    assert not gate.release(approval.id, consumption_token=committed.commit_token)
    assert container.approvals.get(approval.id).status is ApprovalStatus.CONSUMED


def test_audit_history_links_the_exact_binding_and_assignment(container) -> None:
    container.agents.register(
        RegisterAgentRequest(name="mission2-audit-worker", capabilities={"deploy"})
    )
    mission_id = container.missions.create(
        [DelegatedStep(step_id="g", required_capability="deploy", requires_approval=True)],
        trace_id="approval-audit-binding",
    )
    container.missions.run(mission_id)
    approval = container.approvals.list()[0]
    container.approvals.decide(approval.id, approve=True, actor="operator")
    assignment = container.mission_requests.open_assignment(
        mission_id,
        "g",
        approval.binding["agent_id"],
        approval_id=approval.id,
        approval_binding=approval.binding,
    )

    approval_events = container.approvals.history(approval.id)
    requested = next(
        event for event in approval_events if event["event_type"] == "approval.requested"
    )
    digest = requested["payload"]["binding_sha256"]
    for event in approval_events:
        if event["event_type"] in {"approval.decided", "approval.state_changed"}:
            assert event["payload"]["binding_sha256"] == digest

    request_events = container.mission_requests.history(assignment["request_id"])
    assert request_events[0]["detail"]["approval_id"] == approval.id
    assert request_events[0]["detail"]["approval_binding_sha256"] == digest


def test_pending_approval_is_recorded_in_the_durable_checkpoint(container) -> None:
    container.agents.register(
        RegisterAgentRequest(name="mission2-checkpoint-worker", capabilities={"deploy"})
    )
    mission_id = container.missions.create(
        [DelegatedStep(step_id="g", required_capability="deploy", requires_approval=True)],
        trace_id="checkpoint-approval",
    )
    report = container.missions.run(mission_id)
    approval = container.approvals.list()[0]

    assert list(report.waiting_steps) == ["g"]
    state = container.missions.mission(mission_id).state
    assert state["approvals"]["g"] == approval.id
    assert state["graph"]["g"]["requires_approval"] is True
