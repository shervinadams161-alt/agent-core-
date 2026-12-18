"""Mission-backed plan execution (``execution_mode="mission"``).

Runs through the real container: real planning, real mission service, real tool registry.
Nothing is mocked. The bridge only creates and mirrors a mission. Worker dispatch and the
scheduler's timing are covered by the mission scheduler tests.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import ValidationError
from agent_core.multi_agent.decision import DecisionPolicy
from agent_core.multi_agent.durable import MissionStatus
from agent_core.multi_agent.review import ReviewPolicy
from agent_core.planning.spec import PlanStatus, StepRunStatus


def _context(c: Container, name: str) -> tuple[str, str]:
    agent = c.agents.register(
        RegisterAgentRequest(name=name, allowed_tools=["echo"], activate=True)
    )
    session = c.sessions.create(agent_id=agent.id)
    c.sessions.activate(session.id)
    return agent.id, session.id


def _step(
    step_id: str, *, depends_on: list[str] | None = None, capability: str | None = None
) -> dict[str, Any]:
    step: dict[str, Any] = {
        "id": step_id,
        "tool": "echo",
        "arguments": {"message": step_id},
    }
    if depends_on:
        step["depends_on"] = depends_on
    if capability is not None:
        step["capability"] = capability
    return step


def _worker(c: Container, name: str, capability: str) -> None:
    """A live worker that holds the echo grant and advertises the capability (once per name)."""
    if any(agent.name == name for agent in c.agents.list()):
        return
    c.agents.register(
        RegisterAgentRequest(
            name=name,
            allowed_tools=frozenset({"echo"}),
            capabilities=frozenset({capability}),
        )
    )


def _plan(
    c: Container, name: str, steps: list[dict[str, Any]], *, mode: str = "mission", **kwargs: Any
) -> Any:
    for step in steps:
        if step.get("capability"):
            safe = step["capability"].replace(".", "-")
            _worker(c, f"worker-{name}-{safe}", step["capability"])
    agent_id, session_id = _context(c, name)
    return c.planning.create_plan(
        goal=f"goal {name}",
        steps=steps,
        strategy="deterministic",
        agent_id=agent_id,
        session_id=session_id,
        execution_mode=mode,
        **kwargs,
    )


def test_mission_mode_is_a_valid_execution_mode(container: Container) -> None:
    created = _plan(container, "mode-ok", [_step("a", capability="echo.worker")])
    assert created.execution_mode == "mission"


def test_validate_refuses_steps_without_a_capability(container: Container) -> None:
    c = container
    bridge = c.mission_plan_bridge
    assert bridge is not None
    delegated = _plan(c, "validate-ok", [_step("solo", capability="echo.worker")])
    bridge.validate(c.planning.get_plan(delegated.id))  # accepted

    plain = _plan(c, "validate-bad", [_step("plain")])
    with pytest.raises(ValidationError):
        bridge.validate(c.planning.get_plan(plain.id))


def test_start_creates_one_mission_per_plan_revision(container: Container) -> None:
    c = container
    bridge = c.mission_plan_bridge
    assert bridge is not None
    created = _plan(
        c,
        "one-mission",
        [
            _step("first", capability="echo.worker"),
            _step("second", depends_on=["first"], capability="echo.worker"),
        ],
    )
    plan = c.planning.get_plan(created.id)

    bridge.start(plan, trace_id="trace-1")
    mission_id = bridge.mission_id(plan.id, plan.revision)
    assert mission_id is not None
    assert bridge.plan_for_mission(mission_id) == (plan.id, plan.revision)

    # A duplicate start, including from a retried request, reuses the same mission.
    bridge.start(plan, trace_id="trace-2")
    assert bridge.mission_id(plan.id, plan.revision) == mission_id
    row = c.db.query_one("SELECT COUNT(*) AS n FROM plan_missions WHERE plan_id = ?", (plan.id,))
    assert row is not None and row["n"] == 1
    assert c.missions is not None
    assert c.missions.mission(mission_id).status == MissionStatus.ACTIVE


def test_plan_without_a_mission_is_not_touched_by_the_mirror(container: Container) -> None:
    c = container
    bridge = c.mission_plan_bridge
    assert bridge is not None
    created = _plan(c, "no-mission", [_step("x", capability="echo.worker")])
    plan = c.planning.get_plan(created.id)
    assert bridge.mission_id(plan.id, plan.revision) is None
    assert bridge.sync(plan.id).status == plan.status
    assert plan.status in {PlanStatus.READY, PlanStatus.EXECUTING}


def _worker_id(c: Container, name: str) -> str:
    matches = [agent.id for agent in c.agents.list() if agent.name == name]
    assert len(matches) == 1, f"expected one worker named {name}"
    return matches[0]


def _report_open(c: Container, mission_id: str, step_id: str, agent_id: str, output: str) -> None:
    """A worker reports success for its open assignment (the real worker-result path)."""
    assert c.mission_requests is not None
    rows = c.mission_requests.list_for_mission(mission_id, kind="assignment")
    open_rows = [r for r in rows if r["state"] == "open" and r["step_id"] == step_id]
    assert open_rows, f"no open assignment for {step_id}"
    c.mission_requests.record_worker_result(
        mission_id,
        step_id,
        agent_id,
        correlation_id=f"corr-{step_id}",
        outcome="succeeded",
        output=output,
    )


def test_scheduler_drives_a_mission_plan_to_completion_and_mirrors_it(container: Container) -> None:
    c = container
    bridge = c.mission_plan_bridge
    assert bridge is not None and c.missions is not None
    created = _plan(
        c,
        "e2e",
        [
            _step("first", capability="echo.worker"),
            _step("second", depends_on=["first"], capability="echo.worker"),
        ],
    )
    plan = c.planning.get_plan(created.id)
    bridge.start(plan, trace_id="e2e")
    mission_id = bridge.mission_id(plan.id, plan.revision)
    assert mission_id is not None

    worker = _worker_id(c, "worker-e2e-echo-worker")
    # The first step has an assignment; report it, then let the scheduler advance the mission.
    _report_open(c, mission_id, "first", worker, "first-output")
    c.mission_scheduler.tick(wait=True)
    mirrored = c.planning.get_plan(plan.id)
    runs = {r.step_id: r for r in c.plan_store.list_step_runs(plan.id, plan.revision)}
    assert runs["first"].status is StepRunStatus.SUCCEEDED
    assert runs["first"].output == "first-output"
    # The second step is still waiting on the first, so the plan is not finished yet.
    assert mirrored.status is not PlanStatus.COMPLETED

    _report_open(c, mission_id, "second", worker, "second-output")
    c.mission_scheduler.tick(wait=True)
    final = c.planning.get_plan(plan.id)
    runs = {r.step_id: r for r in c.plan_store.list_step_runs(plan.id, plan.revision)}
    assert runs["second"].status is StepRunStatus.SUCCEEDED
    assert c.missions.mission(mission_id).status == MissionStatus.COMPLETED
    assert final.status is PlanStatus.COMPLETED


class _SensitiveEcho:
    """An echo-like tool that the policy marks as needing operator approval."""

    def __init__(self) -> None:
        from agent_core.tools.base import ToolSpec

        self.spec = ToolSpec(
            name="gated.echo",
            description="approval-gated echo",
            input_schema={"type": "object", "properties": {}, "additionalProperties": True},
            sensitive=True,
        )

    def execute(self, arguments: Any, context: Any) -> Any:
        from agent_core.tools.base import ToolResult

        return ToolResult.success({"echoed": dict(arguments)})


def _gated_plan(c: Container, name: str) -> Any:
    if not c.registry.has("gated.echo"):
        c.registry.register(_SensitiveEcho())
    worker_name = f"worker-{name}-gate"
    c.agents.register(
        RegisterAgentRequest(
            name=worker_name,
            allowed_tools=frozenset({"gated.echo"}),
            capabilities=frozenset({"gate"}),
        )
    )
    agent_id, session_id = _context(c, name)
    step = {"id": "g", "tool": "gated.echo", "arguments": {"message": "go"}, "capability": "gate"}
    return c.planning.create_plan(
        goal=f"goal {name}",
        steps=[step],
        strategy="deterministic",
        agent_id=agent_id,
        session_id=session_id,
        execution_mode="mission",
    )


def test_approval_gated_mission_step_waits_then_resumes_after_approval(
    clock_container: Container,
) -> None:
    c = clock_container
    created = _gated_plan(c, "gate-ok")
    plan = c.planning.get_plan(created.id)
    c.mission_plan_bridge.start(plan, trace_id="gate")
    mission_id = c.mission_plan_bridge.mission_id(plan.id, plan.revision)
    assert mission_id is not None

    # The step is gated by the durable approval system, and the mirror shows the wait.
    c.mission_scheduler.tick(wait=True)
    pending = [a for a in c.approvals.list() if a.status.value == "pending"]
    assert len(pending) == 1
    runs = {r.step_id: r for r in c.plan_store.list_step_runs(plan.id, plan.revision)}
    assert runs["g"].status is StepRunStatus.WAITING_APPROVAL
    assert c.planning.get_plan(plan.id).status is PlanStatus.WAITING_APPROVAL

    # Approving the durable request lets the mission proceed to dispatch.
    c.approvals.decide(pending[0].id, approve=True, actor="operator")
    c.clock.advance(120)  # the hold is a due-time backoff; the scheduler re-runs after it
    c.mission_scheduler.tick(wait=True)
    runs = {r.step_id: r for r in c.plan_store.list_step_runs(plan.id, plan.revision)}
    assert runs["g"].status is not StepRunStatus.WAITING_APPROVAL


def test_denied_approval_fails_the_step_and_does_not_run_the_tool(
    clock_container: Container,
) -> None:
    c = clock_container
    created = _gated_plan(c, "gate-no")
    plan = c.planning.get_plan(created.id)
    c.mission_plan_bridge.start(plan, trace_id="gate-no")
    mission_id = c.mission_plan_bridge.mission_id(plan.id, plan.revision)
    assert mission_id is not None
    c.mission_scheduler.tick(wait=True)
    pending = [a for a in c.approvals.list() if a.status.value == "pending"]
    assert len(pending) == 1
    c.approvals.decide(pending[0].id, approve=False, actor="operator")
    c.clock.advance(120)
    c.mission_scheduler.tick(wait=True)
    runs = {r.step_id: r for r in c.plan_store.list_step_runs(plan.id, plan.revision)}
    # A denied approval is a terminal failure of the step, and the tool body never ran.
    assert runs["g"].status is StepRunStatus.FAILED
    assert runs["g"].output is None
    assert c.missions.mission(mission_id).status == MissionStatus.FAILED
    assert c.planning.get_plan(plan.id).status is PlanStatus.FAILED


def test_cancelling_a_mission_plan_cancels_its_mission(container: Container) -> None:
    c = container
    created = _plan(c, "cancel-me", [_step("only", capability="echo.worker")])
    plan = c.planning.get_plan(created.id)
    c.mission_plan_bridge.start(plan, trace_id="cancel")
    mission_id = c.mission_plan_bridge.mission_id(plan.id, plan.revision)
    assert mission_id is not None

    c.planning.cancel_plan(plan.id, reason="stop", actor="operator")
    assert c.missions.mission(mission_id).status == MissionStatus.CANCELLED
    assert c.planning.get_plan(plan.id).status is PlanStatus.CANCELLED


def test_failed_worker_step_fails_the_mission_and_plan_without_running_dependents(
    container: Container,
) -> None:
    c = container
    created = _plan(
        c,
        "failing",
        [
            _step("first", capability="echo.worker"),
            _step("second", depends_on=["first"], capability="echo.worker"),
        ],
    )
    plan = c.planning.get_plan(created.id)
    c.mission_plan_bridge.start(plan, trace_id="fail")
    mission_id = c.mission_plan_bridge.mission_id(plan.id, plan.revision)
    assert mission_id is not None
    worker = _worker_id(c, "worker-failing-echo-worker")

    rows = c.mission_requests.list_for_mission(mission_id, kind="assignment")
    open_rows = [r for r in rows if r["state"] == "open" and r["step_id"] == "first"]
    assert open_rows
    c.mission_requests.record_worker_result(
        mission_id,
        "first",
        worker,
        correlation_id="corr-fail-first",
        outcome="failed",
        error="upstream rejected the request",
    )
    c.mission_scheduler.tick(wait=True)

    runs = {r.step_id: r for r in c.plan_store.list_step_runs(plan.id, plan.revision)}
    assert runs["first"].status is StepRunStatus.FAILED
    assert runs["first"].error is not None
    assert runs["first"].error["message"].startswith("upstream rejected")
    # The mission fails the dependent with dependency_failed, so it never ran (no output).
    assert runs["second"].status is StepRunStatus.FAILED
    assert runs["second"].error is not None
    assert runs["second"].error["code"] == "dependency_failed"
    assert runs["second"].output is None
    assert c.missions.mission(mission_id).status == MissionStatus.FAILED
    assert c.planning.get_plan(plan.id).status is PlanStatus.FAILED


def test_plan_deadline_fails_the_mission_and_mirrors_to_the_plan(
    clock_container: Container,
) -> None:
    c = clock_container
    created = _plan(c, "deadline", [_step("slow", capability="echo.worker")])
    plan = c.planning.get_plan(created.id)
    # Give the plan a 60-second limit, as max_plan_seconds does when the plan is created.
    from datetime import timedelta

    short = replace(plan, deadline_at=c.clock.now() + timedelta(seconds=60))
    assert c.plan_store.save(
        short, expected_revision=plan.revision, expected_updated_at=plan.updated_at
    )
    short = c.planning.get_plan(plan.id)

    c.mission_plan_bridge.start(short, trace_id="deadline")
    mission_id = c.mission_plan_bridge.mission_id(plan.id, plan.revision)
    assert mission_id is not None
    # The worker never reports, and the deadline passes.
    c.clock.advance(120)
    c.mission_scheduler.tick(wait=True)

    assert c.missions.mission(mission_id).status == MissionStatus.FAILED
    assert c.planning.get_plan(plan.id).status is PlanStatus.FAILED
    runs = {r.step_id: r for r in c.plan_store.list_step_runs(plan.id, plan.revision)}
    assert runs["slow"].status is StepRunStatus.FAILED


def _structured_report(value: str, sources: list[str]) -> str:
    return json.dumps(
        {
            "stance": "agree",
            "conclusion": value,
            "evidence": [
                {
                    "claim_key": "market",
                    "value": value,
                    "kind": "fact",
                    "sources": sources,
                    "confidence": 1.0,
                    "age_days": 1.0,
                }
            ],
            "rationale": "structured evidence",
        }
    )


def _review_result(conclusion: str, stance: str, sources: list[str]) -> str:
    return json.dumps(
        {
            "type": "review",
            "kind": "factual",
            "stance": stance,
            "reviewed_conclusion": conclusion,
            "confidence": 0.9,
            "findings": [],
            "evidence": [
                {
                    "claim_key": "market",
                    "value": conclusion,
                    "kind": "fact",
                    "sources": sources,
                    "confidence": 1.0,
                    "age_days": 1.0,
                }
            ],
            "recommendations": [],
            "rationale": "independent check",
        }
    )


def _policy_plan(c: Container, name: str, stance: str) -> tuple[Any, str]:
    c.agents.register(
        RegisterAgentRequest(name=f"reviewer-{name}", capabilities=frozenset({"reviewer"}))
    )
    decision = DecisionPolicy(min_specialists=2, min_voters=2, min_sources_per_key=1)
    review = ReviewPolicy(
        reviewers_per_kind=1,
        quorum=1,
        reviewer_capability="reviewer",
        max_resolution_rounds=0,
    )
    created = _plan(
        c,
        name,
        [
            _step("first", capability="echo.first"),
            _step("second", capability="echo.second"),
        ],
        decision_policy=decision,
        review_policy=review,
    )
    plan = c.planning.get_plan(created.id)
    c.mission_plan_bridge.start(plan, trace_id=name)
    mission_id = c.mission_plan_bridge.mission_id(plan.id, plan.revision)
    assert mission_id is not None
    rows = c.mission_requests.list_for_mission(mission_id, kind="assignment")
    by_step = {row["step_id"]: row for row in rows}
    for step_id, sources in (("first", ["a1", "a2"]), ("second", ["b1", "b2"])):
        _report_open(
            c,
            mission_id,
            step_id,
            by_step[step_id]["agent_id"],
            _structured_report("X", sources),
        )
    c.missions.run(mission_id)
    review_rows = [
        row
        for row in c.mission_requests.list_for_mission(mission_id, kind="assignment")
        if row["step_id"].startswith("review-") and row["state"] == "open"
    ]
    assert len(review_rows) == 1
    reviewer = review_rows[0]
    _report_open(
        c,
        mission_id,
        reviewer["step_id"],
        reviewer["agent_id"],
        _review_result("X", stance, ["independent-1", "independent-2"]),
    )
    c.missions.run(mission_id)
    return c.planning.get_plan(plan.id), mission_id


def test_mission_plan_preserves_policies_and_approved_review(container: Container) -> None:
    c = container
    plan, mission_id = _policy_plan(c, "policy-approved", "approve")
    assert plan.status is PlanStatus.COMPLETED
    assert plan.result["decision"]["accepted"] is True
    assert plan.result["review_status"] == "approved"
    mission = c.missions.get(mission_id)
    assert mission["decision_policy"]["min_specialists"] == 2
    assert mission["review_policy"]["reviewer_capability"] == "reviewer"
    assert mission["decision"]["review"]["status"] == "approved"
    assert plan.goal_spec["decision_policy"]["min_voters"] == 2
    assert plan.goal_spec["review_policy"]["quorum"] == 1


def test_mission_plan_rejected_review_never_completes(container: Container) -> None:
    c = container
    plan, mission_id = _policy_plan(c, "policy-rejected", "reject")
    assert plan.status is PlanStatus.FAILED
    assert plan.error["code"] == "decision_not_accepted"
    assert plan.result["decision"]["accepted"] is False
    assert plan.result["review_status"] == "rejected"
    assert c.missions.mission(mission_id).status == MissionStatus.FAILED


def test_concurrent_starts_for_one_revision_create_exactly_one_mission(
    container: Container,
) -> None:
    """Two requests racing to start the same plan revision must not create two missions."""
    import threading

    c = container
    created = _plan(c, "race", [_step("r", capability="echo.worker")])
    plan = c.planning.get_plan(created.id)
    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def start() -> None:
        try:
            barrier.wait()
            c.mission_plan_bridge.start(plan, trace_id="race")
        except BaseException as exc:  # a conflict is an acceptable loser, a duplicate is not
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    row = c.db.query_one("SELECT COUNT(*) AS n FROM plan_missions WHERE plan_id = ?", (plan.id,))
    assert row is not None and row["n"] == 1
    # Every mission created for this plan is linked. No orphan mission exists.
    missions = c.db.query_all(
        "SELECT mission_id FROM coordination_missions WHERE trace_id = 'race'"
    )
    assert len(missions) == 1, f"orphan missions created: {len(missions)}"
