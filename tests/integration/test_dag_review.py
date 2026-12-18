"""Durable independent review over an already-executed DAG plan."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container, build_container
from agent_core.config import Settings
from agent_core.multi_agent.decision import DecisionPolicy
from agent_core.multi_agent.review import ReviewPolicy
from agent_core.planning.budget import budget_from_record
from agent_core.planning.dag_review import DagReviewCoordinator
from agent_core.planning.spec import PlanStatus
from tests.integration.test_decision_integration import ResearchTool
from tests.integration.test_review_http import (
    SRC_A,
    SRC_B,
    SRC_C,
    SRC_D,
    ReviewerTool,
    SpecialistTool,
    _agent,
    _report,
)


class _SnapshotLedger:
    def __init__(self) -> None:
        self.exhausted = False

    def snapshot(self) -> Any:
        return SimpleNamespace(
            remaining_tokens=0 if self.exhausted else 1_000_000,
            remaining_cost_usd=1_000.0,
        )


def _setup(
    container: Container,
    *,
    sensitive_review: bool = False,
    reject: bool = False,
    idempotent: bool = False,
    pin_agents: bool = False,
    decision_policy: DecisionPolicy | None = None,
    max_plan_seconds: float | None = None,
) -> tuple[Any, Any, Any, Any, Any]:
    specialists = SpecialistTool()
    reviewers = ReviewerTool()
    if sensitive_review:
        reviewers.spec = replace(reviewers.spec, sensitive=True)
    container.registry.register(specialists)
    container.registry.register(reviewers)
    # Distinct capabilities make the two specialist assignments deterministic.  If both
    # steps share one capability, either worker may be selected for both steps; the
    # decision layer correctly collapses those outcomes to one specialist.
    specialist_ids = [
        _agent(container, "sp-a", "report.emit", "specialist-a"),
        _agent(container, "sp-b", "report.emit", "specialist-b"),
    ]
    reviewer_ids = [
        _agent(container, "rv-1", "review.emit", "reviewer"),
        _agent(container, "rv-2", "review.emit", "reviewer"),
    ]
    specialists.names.update(dict(zip(specialist_ids, ("sp-a", "sp-b"), strict=True)))
    specialists.initial.update({"sp-a": _report("X", SRC_A), "sp-b": _report("X", SRC_B)})
    reviewers.names.update(dict(zip(reviewer_ids, ("rv-1", "rv-2"), strict=True)))
    stance = "reject" if reject else "approve"
    reviewers.spec_by_name.update(
        {
            "rv-1": {"stance": stance, "sources": SRC_C},
            "rv-2": {"stance": stance, "sources": SRC_D},
        }
    )
    primary = container.agents.register(
        RegisterAgentRequest(name="planner", allowed_tools=frozenset({"echo"}))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=primary.id).id)
    plan = container.planning.create_plan(
        "decide and review",
        steps=[
            {
                "id": "s1",
                "tool": "report.emit",
                "arguments": {"report": {}},
                **(
                    {"agent_id": specialist_ids[0]}
                    if pin_agents
                    else {"capability": "specialist-a"}
                ),
                "idempotent": idempotent,
            },
            {
                "id": "s2",
                "tool": "report.emit",
                "arguments": {"report": {}},
                **(
                    {"agent_id": specialist_ids[1]}
                    if pin_agents
                    else {"capability": "specialist-b"}
                ),
                "idempotent": idempotent,
            },
        ],
        agent_id=primary.id,
        session_id=session.id,
        execution_mode="dag",
        max_concurrent=2,
        max_plan_seconds=max_plan_seconds,
        decision_policy=decision_policy
        or DecisionPolicy(min_specialists=2, min_voters=2, min_sources_per_key=2),
        review_policy=ReviewPolicy(
            review_tool="review.emit",
            reviewer_capability="reviewer",
            reviewers_per_kind=2,
            quorum=2,
        ),
    )
    return plan, specialists, reviewers, specialist_ids, reviewer_ids


def test_dag_review_is_durable_and_does_not_replay_specialists(container: Container) -> None:
    plan, specialists, reviewers, specialist_ids, _ = _setup(container)
    updated, _ = container.planning.execute_plan(plan.id)

    assert updated.status is PlanStatus.COMPLETED
    assert updated.result["decision"]["accepted"] is True
    assert updated.result["review_status"] == "approved"
    assert sorted(reviewers.calls) == ["rv-1", "rv-2"]
    assert sorted(name for name, revising in specialists.calls if not revising) == [
        "sp-a",
        "sp-b",
    ]
    assert all(not revising for _, revising in specialists.calls)
    bindings = {
        run.step_id: run.agent_id
        for run in container.planning._executor._dag._store.list_step_runs(plan.id, plan.revision)
    }
    assert bindings == {"s1": specialist_ids[0], "s2": specialist_ids[1]}

    mission = container.missions.mission(updated.result["review_mission_id"])
    assert mission.status == "completed"
    assert mission.state["decision"]["accepted"] is True
    assert mission.state["resolution"]["trail"][0]["type"] == "review"

    # A terminal checkpoint is a read-only replay, not another review dispatch.
    dag = container.planning._executor._dag
    runs = {run.step_id: run for run in dag._store.list_step_runs(plan.id, plan.revision)}
    budget = budget_from_record(
        updated.budget,
        ledger=container.budget_ledger,
        plan_id=plan.id,
        revision=plan.revision,
    )
    replay = DagReviewCoordinator(dag).run(
        updated, runs, budget=budget, trace_id=None, actor="test"
    )
    assert replay is not None and replay.decision is not None
    assert replay.decision.accepted is True
    assert sorted(reviewers.calls) == ["rv-1", "rv-2"]


def test_rejected_dag_review_blocks_plan_success(container: Container) -> None:
    plan, _, reviewers, _, _ = _setup(container, reject=True)
    updated, _ = container.planning.execute_plan(plan.id)

    assert updated.status is PlanStatus.FAILED
    assert updated.error["code"] == "decision_not_accepted"
    assert updated.result["decision"]["accepted"] is False
    assert updated.result["review_status"] == "rejected"
    assert sorted(reviewers.calls) == ["rv-1", "rv-2"]


@pytest.mark.parametrize("pin_agents", [False, True])
def test_idempotent_dag_revisions_use_canonical_tasks(
    container: Container, pin_agents: bool
) -> None:
    plan, specialists, reviewers, specialist_ids, _ = _setup(
        container, idempotent=True, pin_agents=pin_agents
    )
    specialists.initial["sp-b"] = _report("Y", SRC_B)
    specialists.revised.update({"sp-a": _report("X", SRC_A), "sp-b": _report("X", SRC_B)})

    updated, _ = container.planning.execute_plan(plan.id)

    assert updated.status is PlanStatus.COMPLETED, updated.error
    assert updated.result["decision"]["accepted"] is True
    assert updated.result["review_status"] == "approved"
    assert sorted(name for name, revising in specialists.calls if revising) == [
        "sp-a",
        "sp-b",
    ]
    # Each original task ran once; each targeted revision ran once on the same worker.
    assert sorted(name for name, revising in specialists.calls if not revising) == [
        "sp-a",
        "sp-b",
    ]
    bindings = {
        run.step_id: run.agent_id
        for run in container.planning._executor._dag._store.list_step_runs(plan.id, plan.revision)
    }
    assert bindings == {"s1": specialist_ids[0], "s2": specialist_ids[1]}
    mission = container.missions.mission(updated.result["review_mission_id"])
    rounds = [
        entry for entry in mission.state["resolution"]["trail"] if entry.get("type") == "round"
    ]
    assert rounds
    assert all(
        result["step_id"].startswith("revise-r")
        for entry in rounds
        for result in entry.get("revisions", {}).values()
    )


def test_non_idempotent_dag_step_is_never_revised(container: Container) -> None:
    plan, specialists, _, _, _ = _setup(container, idempotent=False)
    specialists.initial["sp-b"] = _report("Y", SRC_B)

    updated, _ = container.planning.execute_plan(plan.id)

    assert updated.status is PlanStatus.FAILED
    assert updated.result["decision"]["accepted"] is False
    assert not any(revising for _, revising in specialists.calls)
    mission = container.missions.mission(updated.result["review_mission_id"])
    rounds = [
        entry for entry in mission.state["resolution"]["trail"] if entry.get("type") == "round"
    ]
    assert any(
        refusal["reason"] == "revision_not_idempotent"
        for entry in rounds
        for refusal in entry.get("refused", [])
    )


def test_review_enabled_dag_research_uses_canonical_runtime(container: Container) -> None:
    research = ResearchTool()
    policy = DecisionPolicy(
        min_specialists=2,
        min_voters=2,
        min_sources_per_key=1,
        required_keys=("market",),
        research_capability="research",
        research_tool="research.lookup",
        max_research_rounds=1,
    )
    plan, specialists, reviewers, _, _ = _setup(container, decision_policy=policy)
    container.registry.register(research)
    _agent(container, "researcher", "research.lookup", "research")
    for name, sources in (("sp-a", SRC_A), ("sp-b", SRC_B)):
        report = _report("X", sources)
        report["evidence"][0]["claim_key"] = "other"
        specialists.initial[name] = report

    updated, _ = container.planning.execute_plan(plan.id)

    assert updated.status is PlanStatus.COMPLETED, updated.error
    assert research.calls == 1
    assert updated.result["decision"]["accepted"] is True
    mission = container.missions.mission(updated.result["review_mission_id"])
    research_entries = [
        entry for entry in mission.state["resolution"]["trail"] if entry.get("type") == "round"
    ]
    assert any(entry.get("research") for entry in research_entries)


def test_cancelling_waiting_dag_review_closes_generated_work(container: Container) -> None:
    plan, _, reviewers, _, _ = _setup(container, sensitive_review=True)
    waiting, _ = container.planning.execute_plan(plan.id)
    review_id = waiting.result["review_mission_id"]
    pending = container.approvals.list()
    assert len(pending) == 2
    generated = [
        task
        for task in container.tasks.list()
        if str((task.metadata or {}).get("plan_step_id", "")).startswith("review-")
    ]
    assert len(generated) == 2

    cancelled = container.planning.cancel_plan(plan.id, reason="stop review")

    assert cancelled.status is PlanStatus.CANCELLED
    assert container.missions.mission(review_id).status == "cancelled"
    assert all(container.tasks.get(task.id).status.value == "cancelled" for task in generated)
    assert all(
        container.approvals.get(approval.id).status.value == "cancelled" for approval in pending
    )
    container.mission_scheduler.tick(wait=True)
    assert reviewers.calls == []
    assert container.planning.get_plan(plan.id).status is PlanStatus.CANCELLED


def test_dag_review_budget_failure_is_not_hidden_as_no_quorum(
    container: Container,
) -> None:
    plan, specialists, reviewers, _, _ = _setup(container)
    ledger = _SnapshotLedger()
    container.planning._executor._dag._budget_ledger = ledger
    original_execute = specialists.execute
    lock = Lock()
    calls = 0

    def execute(arguments: Any, context: Any) -> Any:
        nonlocal calls
        result = original_execute(arguments, context)
        with lock:
            calls += 1
            if calls == 2:
                ledger.exhausted = True
        return result

    specialists.execute = execute
    updated, _ = container.planning.execute_plan(plan.id)

    assert updated.status is PlanStatus.FAILED
    assert updated.error["code"] == "budget_exhausted"
    assert reviewers.calls == []
    assert len(specialists.calls) == 2


def test_dag_review_deadline_closes_mission_and_generated_work(
    clock_container: Container, manual_clock: Any
) -> None:
    plan, _, reviewers, _, _ = _setup(clock_container, sensitive_review=True, max_plan_seconds=60)
    waiting, _ = clock_container.planning.execute_plan(plan.id)
    review_id = waiting.result["review_mission_id"]
    schedule = clock_container.db.query_one(
        "SELECT deadline_at FROM mission_schedule WHERE mission_id = ?", (review_id,)
    )
    assert schedule is not None and schedule["deadline_at"] is not None
    pending = clock_container.approvals.list()
    generated = [
        task
        for task in clock_container.tasks.list()
        if str((task.metadata or {}).get("plan_step_id", "")).startswith("review-")
    ]

    manual_clock.advance(61)
    report = clock_container.mission_scheduler.tick(wait=True)

    assert report.deadlines_failed == 1
    assert clock_container.missions.mission(review_id).status == "failed"
    assert clock_container.planning.get_plan(plan.id).status is PlanStatus.FAILED
    assert all(clock_container.tasks.get(task.id).status.value == "cancelled" for task in generated)
    assert all(
        clock_container.approvals.get(approval.id).status.value == "cancelled"
        for approval in pending
    )
    assert reviewers.calls == []


@pytest.mark.parametrize("sensitive_tool", [False, True])
def test_generated_review_approval_has_one_owner(
    container: Container, sensitive_tool: bool
) -> None:
    policy = DecisionPolicy(
        min_specialists=2,
        min_voters=2,
        min_sources_per_key=2,
        research_requires_approval=True,
    )
    plan, _, reviewers, _, _ = _setup(
        container, sensitive_review=sensitive_tool, decision_policy=policy
    )
    waiting, _ = container.planning.execute_plan(plan.id)
    assert waiting.status is PlanStatus.WAITING_APPROVAL
    approvals = container.approvals.list()
    assert len(approvals) == 2
    # Keep the legacy delegated row name for policy-only reviews, while the canonical
    # binding identifies the actual review tool in both approval schemas.
    expected_tool = "review.emit" if sensitive_tool else "delegate:reviewer"
    assert {approval.tool_name for approval in approvals} == {expected_tool}
    for approval in approvals:
        binding = approval.binding or {}
        assert binding.get("tool", binding.get("tool_name")) == "review.emit"
    assert reviewers.calls == []

    for approval in approvals:
        container.approvals.decide(approval.id, approve=True, actor="operator")
    completed, _ = container.planning.execute_plan(plan.id)
    assert completed.status is PlanStatus.COMPLETED, completed.error
    assert sorted(reviewers.calls) == ["rv-1", "rv-2"]
    assert all(approval.status.value == "consumed" for approval in container.approvals.list())


def test_successful_checkpoint_rechecks_expect_before_review(container: Container) -> None:
    plan, _, _, _, _ = _setup(container)
    updated, _ = container.planning.execute_plan(plan.id)
    dag = container.planning._executor._dag
    runs = {run.step_id: run for run in dag._store.list_step_runs(plan.id, plan.revision)}
    run = runs["s1"]
    step = next(item for item in updated.steps if item.id == "s1")
    gated = replace(step, expect=({"path": "conclusion", "equals": "X"},))
    task = container.tasks.get(run.task_id)
    forged = replace(task, result={"outputs": [_report("Y", SRC_A)]})

    synced = dag._sync_from_task(run, forged, step=gated)
    assert synced.status.value == "failed"
    assert synced.error["code"] == "expectation_failed"

    review_plan = replace(
        updated,
        steps=tuple(gated if item.id == "s1" else item for item in updated.steps),
    )
    runs["s1"] = replace(run, output=_report("Y", SRC_A))
    _, results = DagReviewCoordinator(dag)._original_steps(review_plan, runs)
    assert results["s1"].succeeded is False
    assert results["s1"].error_code == "expectation_failed"


def _restore_tools(
    container: Container,
    specialists: SpecialistTool,
    reviewers: ReviewerTool,
    specialist_ids: list[str],
    reviewer_ids: list[str],
) -> None:
    container.registry.register(specialists)
    container.registry.register(reviewers)
    specialists.names.update(dict(zip(specialist_ids, ("sp-a", "sp-b"), strict=True)))
    reviewers.names.update(dict(zip(reviewer_ids, ("rv-1", "rv-2"), strict=True)))
    reviewers.spec_by_name.update(
        {
            "rv-1": {"stance": "approve", "sources": SRC_C},
            "rv-2": {"stance": "approve", "sources": SRC_D},
        }
    )


@pytest.mark.parametrize("use_scheduler", [False, True])
def test_waiting_dag_review_resumes_after_container_restart(
    tmp_path: Path, use_scheduler: bool
) -> None:
    settings = Settings(
        db_path=str(tmp_path / "dag-review.db"),
        api_host="127.0.0.1",
        api_port=0,
        api_token="test-token",
        operator_key="test-operator-key",
        log_level="ERROR",
        model_provider="mock",
        model="mock-fast",
    )
    first = build_container(settings, env={})
    try:
        plan, specialists, reviewers, specialist_ids, reviewer_ids = _setup(
            first, sensitive_review=True
        )
        waiting, _ = first.planning.execute_plan(plan.id)
        assert waiting.status is PlanStatus.WAITING_APPROVAL
        pending = first.approvals.list()
        assert len(pending) == 2
        assert all(item.status.value == "pending" for item in pending)
        assert reviewers.calls == []
        approval_ids = [item.id for item in pending]
    finally:
        first.close()

    second = build_container(settings, env={})
    try:
        _restore_tools(second, specialists, reviewers, specialist_ids, reviewer_ids)
        for approval_id in approval_ids:
            second.approvals.decide(approval_id, approve=True, actor="operator")
        restored_plan = second.planning.get_plan(plan.id)
        assert restored_plan.status is PlanStatus.WAITING_APPROVAL
        if use_scheduler:
            second.mission_scheduler.tick(wait=True)
            completed = second.planning.get_plan(plan.id)
        else:
            completed, _ = second.planning.execute_plan(plan.id)
        assert completed.status is PlanStatus.COMPLETED, completed.error
        assert completed.result["review_status"] == "approved"
        assert sorted(reviewers.calls) == ["rv-1", "rv-2"]
    finally:
        second.close()
