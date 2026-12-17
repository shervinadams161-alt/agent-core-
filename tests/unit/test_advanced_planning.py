"""Advanced planning: DAG scheduling, dynamic replanning, delegation, budgets."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import PlanInvalidError
from agent_core.planning import PlanGraph, PlanStep
from agent_core.planning.budget import BudgetUsage, PlanBudget
from agent_core.planning.spec import PlanStepRun, StepRunStatus
from agent_core.providers.mock import MockProvider, MockScriptEntry
from agent_core.tools.base import ToolContext, ToolError, ToolResult, ToolSpec

# Importing test helpers keeps the scripted-provider setup identical to the
# baseline planning tests.
from tests.unit.test_planning_engine import (
    _plan_json,
    _setup,
    _switch_script,
)


class _TransientTool:
    """A tool that fails with a runtime-classified transient error."""

    def __init__(self, name: str, *, failures: int = 10_000) -> None:
        self.calls = 0
        self._failures = failures
        self.spec = ToolSpec(
            name=name,
            description="transient test failure",
            input_schema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        del arguments, context
        self.calls += 1
        if self.calls <= self._failures:
            raise ToolError("upstream_unavailable", "temporary outage", retryable=True)
        return ToolResult.success({"calls": self.calls})


def test_dag_resource_capacity_and_critical_path_are_deterministic() -> None:
    graph = PlanGraph(
        (
            _step("a", resources={"db": 1}, estimated_seconds=4),
            _step("b", resources={"db": 1}, estimated_seconds=2),
            _step("c", estimated_seconds=3, depends_on=("a",)),
        )
    )
    assert graph.resource_capacities() == {"db": 1}
    assert graph.batches(max_parallel=4) == (("a",), ("b", "c"))
    critical = graph.critical_path()
    assert critical.path == ("a", "c")
    assert critical.makespan == 7

    # Two disconnected critical chains are both valid; the reported path must
    # still be one real chain, not a stitch of unrelated nodes.
    disconnected = PlanGraph(
        (
            _step("a", estimated_seconds=5),
            _step("b", estimated_seconds=5),
        )
    ).critical_path()
    assert disconnected.path in {("a",), ("b",)}


def _step(
    step_id: str,
    *,
    resources: dict[str, int] | None = None,
    estimated_seconds: float = 1.0,
    depends_on: tuple[str, ...] = (),
) -> PlanStep:
    return PlanStep(
        id=step_id,
        tool="echo",
        arguments={"message": step_id},
        depends_on=depends_on,
        resources=resources or {},
        estimated_seconds=estimated_seconds,
    )


def test_resource_batch_selection_respects_capacity(container: Container) -> None:
    agent, session = _setup(container, allowed={"echo"}, name="resource-agent")
    plan = container.planning.create_plan(
        "resource scheduling",
        steps=[
            {
                "id": "a",
                "tool": "echo",
                "arguments": {"message": "a"},
                "resources": {"db": 1},
            },
            {
                "id": "b",
                "tool": "echo",
                "arguments": {"message": "b"},
                "resources": {"db": 1},
            },
        ],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
        max_concurrent=2,
    )
    dag = container.planning._executor._dag
    graph = PlanGraph(plan.steps)
    ready = list(graph.ready())
    assert len(dag._select_batch(plan, graph, ready)) == 1


def test_parallel_dag_runs_independent_steps_concurrently(container: Container) -> None:
    agent, session = _setup(container, allowed={"echo"}, name="parallel-agent")
    plan = container.planning.create_plan(
        "parallel",
        steps=[{"id": f"s{i}", "tool": "echo", "arguments": {"message": str(i)}} for i in range(3)],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
        max_concurrent=3,
    )
    dag = container.planning._executor._dag
    original = dag._start_step
    barrier = threading.Barrier(3)
    lock = threading.Lock()
    active = 0
    peak = 0

    def coordinated(plan_arg: Any, step: Any, run: Any, **kwargs: Any) -> Any:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            barrier.wait(timeout=5)
            return original(plan_arg, step, run, **kwargs)
        finally:
            with lock:
                active -= 1

    dag._start_step = coordinated
    try:
        updated, _ = container.planning.execute_plan(plan.id)
    finally:
        dag._start_step = original
    assert updated.status.value == "completed"
    assert peak == 3


def test_auto_replan_preserves_independent_work_and_descendants(container: Container) -> None:
    transient = _TransientTool("flaky-preserve", failures=1)
    container.registry.register(transient)
    agent, session = _setup(container, allowed={"echo", "flaky-preserve"}, name="replan-agent")
    plan = container.planning.create_plan(
        "branch failure",
        steps=[
            {
                "id": "bad",
                "tool": "flaky-preserve",
                "arguments": {},
                "priority": 100,
            },
            {
                "id": "child",
                "tool": "echo",
                "arguments": {"message": "child"},
                "depends_on": ["bad"],
            },
            {
                "id": "independent",
                "tool": "echo",
                "arguments": {"message": "ok"},
                "priority": 50,
            },
        ],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
        max_concurrent=1,
        auto_replan=True,
    )
    updated, _ = container.planning.execute_plan(plan.id)
    assert updated.status.value == "completed"
    assert updated.replanning_count == 1
    assert updated.revision == 2
    assert transient.calls == 2
    runs = container.plan_store.list_step_runs(plan.id, updated.revision)
    by_id = {run.step_id: run for run in runs}
    assert set(by_id) == {"bad", "child", "independent"}
    assert by_id["independent"].status is StepRunStatus.SUCCEEDED
    assert by_id["independent"].preserved is True
    # The replacement revision re-ran only the failed branch.
    assert by_id["bad"].status is StepRunStatus.SUCCEEDED
    assert by_id["child"].status is StepRunStatus.SUCCEEDED
    assert by_id["child"].preserved is False


def test_replan_carries_unrelated_pending_steps(container: Container) -> None:
    agent, session = _setup(container, allowed={"echo"}, name="pending-agent")
    plan = container.planning.create_plan(
        "pending branch",
        steps=[
            {
                "id": "bad",
                "tool": "echo",
                "arguments": {"message": "x"},
                "expect": {"path": "message", "equals": "never"},
            },
            {
                "id": "child",
                "tool": "echo",
                "arguments": {"message": "child"},
                "depends_on": ["bad"],
            },
            {"id": "later", "tool": "echo", "arguments": {"message": "later"}},
        ],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
    )
    now = plan.updated_at
    runs = [
        PlanStepRun(
            plan_id=plan.id,
            revision=1,
            step_id="bad",
            status=StepRunStatus.FAILED,
            error={"code": "tool_failed"},
            updated_at=now,
        ),
        PlanStepRun(
            plan_id=plan.id,
            revision=1,
            step_id="child",
            status=StepRunStatus.BLOCKED,
            updated_at=now,
        ),
        PlanStepRun(
            plan_id=plan.id,
            revision=1,
            step_id="later",
            status=StepRunStatus.PENDING,
            updated_at=now,
        ),
    ]
    container.plan_store.replace_step_runs(plan.id, 1, runs)
    replanned = container.planning.replan_plan(plan.id, feedback="retry failed branch")
    new_runs = {run.step_id: run for run in container.plan_store.list_step_runs(plan.id, 2)}
    assert set(new_runs) == {"bad", "child", "later"}
    assert new_runs["later"].status is StepRunStatus.PENDING
    assert new_runs["later"].preserved is False
    updated, _ = container.planning.execute_plan(replanned.id)
    assert updated.status.value == "failed"
    final_runs = {run.step_id: run for run in container.plan_store.list_step_runs(plan.id, 2)}
    assert final_runs["later"].status is StepRunStatus.SUCCEEDED


def test_capability_and_explicit_agent_delegation(container: Container) -> None:
    primary = container.agents.register(
        RegisterAgentRequest(name="primary", allowed_tools=frozenset({"echo"}))
    )
    math_worker = container.agents.register(
        RegisterAgentRequest(
            name="math-worker",
            allowed_tools=frozenset({"math.evaluate"}),
            capabilities=frozenset({"math"}),
        )
    )
    echo_worker = container.agents.register(
        RegisterAgentRequest(
            name="echo-worker",
            allowed_tools=frozenset({"echo"}),
            capabilities=frozenset({"echo-cap"}),
        )
    )
    session = container.sessions.activate(container.sessions.create(agent_id=primary.id).id)
    plan = container.planning.create_plan(
        "delegate",
        steps=[
            {"id": "local", "tool": "echo", "arguments": {"message": "start"}},
            {
                "id": "math",
                "tool": "math.evaluate",
                "arguments": {"expression": "6*7"},
                "capability": "math",
                "expect": {"path": "result", "equals": 42},
            },
            {
                "id": "explicit",
                "tool": "echo",
                "arguments": {"message": "worker"},
                "agent_id": echo_worker.id,
            },
        ],
        agent_id=primary.id,
        session_id=session.id,
        execution_mode="dag",
        max_concurrent=3,
    )
    assert plan.verification.ok
    updated, _ = container.planning.execute_plan(plan.id)
    assert updated.status.value == "completed"
    runs = {run["step_id"]: run for run in container.planning.step_runs(plan.id)}
    assert runs["math"]["agent_id"] == math_worker.id
    assert runs["math"]["output"] == {"result": 42}
    assert runs["explicit"]["agent_id"] == echo_worker.id


def test_capability_without_qualified_worker_is_rejected(container: Container) -> None:
    primary = container.agents.register(
        RegisterAgentRequest(name="primary2", allowed_tools=frozenset({"echo"}))
    )
    container.agents.register(
        RegisterAgentRequest(
            name="unqualified",
            allowed_tools=frozenset({"echo"}),
            capabilities=frozenset({"math"}),
        )
    )
    session = container.sessions.activate(container.sessions.create(agent_id=primary.id).id)
    with pytest.raises(PlanInvalidError) as exc:
        container.planning.create_plan(
            "bad delegation",
            steps=[
                {
                    "id": "math",
                    "tool": "math.evaluate",
                    "arguments": {"expression": "1+1"},
                    "capability": "math",
                }
            ],
            agent_id=primary.id,
            session_id=session.id,
            execution_mode="dag",
        )
    assert any(issue["code"] == "no_capable_agent" for issue in exc.value.details["issues"])


def test_model_plan_can_be_repaired_to_use_a_worker(container: Container) -> None:
    primary = container.agents.register(
        RegisterAgentRequest(name="model-primary", allowed_tools=frozenset({"echo"}))
    )
    container.agents.register(
        RegisterAgentRequest(
            name="model-worker",
            allowed_tools=frozenset({"math.evaluate"}),
            capabilities=frozenset({"math"}),
        )
    )
    session = container.sessions.activate(container.sessions.create(agent_id=primary.id).id)
    bad = _plan_json({"id": "calc", "tool": "math.evaluate", "arguments": {"expression": "2+2"}})
    good = _plan_json(
        {
            "id": "calc",
            "tool": "math.evaluate",
            "arguments": {"expression": "2+2"},
            "capability": "math",
        },
        rationale="delegate arithmetic to the math worker",
    )
    provider = MockProvider(script=[MockScriptEntry(content=bad), MockScriptEntry(content=good)])
    _switch_script(container, provider)
    plan = container.planning.create_plan(
        "delegate arithmetic",
        strategy="model",
        agent_id=primary.id,
        session_id=session.id,
        execution_mode="dag",
    )
    assert plan.history[0].repair_attempts == 1
    assert plan.steps[0].capability == "math"
    assert "tool_not_granted" in provider.calls[1].messages[-1].content
    updated, _ = container.planning.execute_plan(plan.id)
    assert updated.status.value == "completed"


def test_budget_sync_is_idempotent_for_cumulative_invocations() -> None:
    budget = PlanBudget(
        None,
        plan_id="pln_test",
        revision=2,
        max_tokens=100,
        usage_so_far=BudgetUsage(tokens=10, cost_usd=0.1),
    )
    budget.sync(BudgetUsage(tokens=5, cost_usd=0.01))
    budget.sync(BudgetUsage(tokens=12, cost_usd=0.02))
    assert budget.usage.tokens == 22
    assert budget.usage.cost_usd == pytest.approx(0.12)


def test_dag_waits_for_approval_and_resumes(container: Container) -> None:
    agent, session = _setup(
        container,
        allowed={"echo", "mock.publish_report"},
        name="dag-approval-agent",
    )
    plan = container.planning.create_plan(
        "approval",
        steps=[
            {"id": "draft", "tool": "echo", "arguments": {"message": "body"}},
            {
                "id": "publish",
                "tool": "mock.publish_report",
                "arguments": {
                    "title": "T",
                    "body": {"$from": "draft", "path": "message"},
                },
                "depends_on": ["draft"],
            },
        ],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
    )
    waiting, _ = container.planning.execute_plan(plan.id)
    assert waiting.status.value == "waiting_approval"
    assert waiting.pending_approval_id is not None
    container.approvals.decide(waiting.pending_approval_id, approve=True, actor="operator")
    resumed, _ = container.planning.execute_plan(plan.id)
    assert resumed.status.value == "completed"
    runs = {run["step_id"]: run for run in container.planning.step_runs(plan.id)}
    assert runs["publish"]["status"] == "succeeded"


def test_delegation_authority_survives_store_round_trip(container: Container) -> None:
    agent, session = _setup(container, allowed={"echo"}, name="authority-agent")
    plan = container.planning.create_plan(
        "no delegation",
        steps=[{"id": "a", "tool": "echo", "arguments": {"message": "x"}}],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
        allow_delegation=False,
    )
    stored = container.plan_store.get(plan.id)
    assert stored is not None
    assert stored.delegation_allowed is False
    assert "_delegation_allowed" not in stored.goal_spec


def test_sequential_execution_strips_scheduling_metadata(container: Container) -> None:
    agent, session = _setup(container, allowed={"echo"}, name="sequential-hints")
    plan = container.planning.create_plan(
        "sequential with hints",
        steps=[
            {
                "id": "a",
                "tool": "echo",
                "arguments": {"message": "a"},
                "priority": 99,
                "resources": {"db": 1},
                "estimated_seconds": 2.5,
            }
        ],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="sequential",
    )
    updated, _ = container.planning.execute_plan(plan.id)
    assert updated.status.value == "completed"
    task = container.tasks.get(updated.task_id)
    assert task.input["steps"] == [
        {"id": "a", "tool": "echo", "arguments": {"message": "a"}, "depends_on": []}
    ]


def test_sequential_execution_rejects_delegation(container: Container) -> None:
    agent, session = _setup(container, allowed={"echo"}, name="sequential-delegate")
    with pytest.raises(Exception) as exc:
        container.planning.create_plan(
            "delegate",
            steps=[
                {
                    "id": "a",
                    "tool": "echo",
                    "arguments": {"message": "x"},
                    "agent_id": agent.id,
                }
            ],
            agent_id=agent.id,
            session_id=session.id,
            execution_mode="sequential",
        )
    assert "execution_mode='dag'" in str(exc.value)


def test_plan_step_limit_and_goal_validation(container: Container) -> None:
    from agent_core.errors import ValidationError
    from agent_core.planning import PlanningLimits, understand_goal

    container.planning._limits = PlanningLimits(max_steps=1)
    with pytest.raises(ValidationError) as exc:
        container.planning.create_plan(
            "too many",
            steps=[
                {"id": "a", "tool": "echo", "arguments": {"message": "a"}},
                {"id": "b", "tool": "echo", "arguments": {"message": "b"}},
            ],
            execution_mode="dag",
        )
    assert exc.value.details["max_steps"] == 1
    with pytest.raises(ValidationError):
        understand_goal("goal", goal_spec={"decomposition_depth": "deep"})


def test_dynamic_replan_is_rejected_for_sequential_plans(container: Container) -> None:
    from agent_core.errors import ValidationError

    agent, session = _setup(container, allowed={"echo"}, name="sequential-replan")
    plan = container.planning.create_plan(
        "one",
        steps=[{"id": "a", "tool": "echo", "arguments": {"message": "a"}}],
        agent_id=agent.id,
        session_id=session.id,
    )
    with pytest.raises(ValidationError) as exc:
        container.planning.replan_plan(plan.id)
    assert "execution_mode='dag'" in str(exc.value)


def test_deterministic_step_task_is_reused_after_crash_window(container: Container) -> None:
    from agent_core.planning.dag_executor import step_task_id

    agent, session = _setup(container, allowed={"echo"}, name="deterministic-task")
    plan = container.planning.create_plan(
        "one",
        steps=[{"id": "a", "tool": "echo", "arguments": {"message": "a"}}],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
    )
    # Simulate a crash after TaskService.create but before plan_steps linkage.
    task = container.tasks.create(
        agent_id=agent.id,
        session_id=session.id,
        title=f"plan {plan.id} r{plan.revision} a: echo",
        input={"steps": [{"id": "a", "tool": "echo", "arguments": {"message": "a"}}]},
        metadata={
            "plan_id": plan.id,
            "plan_revision": plan.revision,
            "plan_step_id": "a",
            "goal": plan.goal[:2000],
        },
        task_id=step_task_id(plan, plan.steps[0]),
    )
    updated, _ = container.planning.execute_plan(plan.id)
    assert updated.status.value == "completed"
    runs = container.plan_store.list_step_runs(plan.id, plan.revision)
    assert len(runs) == 1
    assert runs[0].task_id == task.id
    assert container.tasks.get(task.id).status.value == "succeeded"


def test_recover_orphan_running_step_task(container: Container) -> None:
    from agent_core.errors import ConflictError
    from agent_core.planning import PlanningLimits
    from agent_core.planning.dag_executor import step_task_id

    container.planning._limits = PlanningLimits(max_step_attempts=2)
    agent, session = _setup(container, allowed={"echo"}, name="orphan-recovery")
    plan = container.planning.create_plan(
        "one",
        steps=[{"id": "a", "tool": "echo", "arguments": {"message": "a"}}],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
    )
    task = container.tasks.create(
        agent_id=agent.id,
        session_id=session.id,
        title=f"plan {plan.id} r{plan.revision} a: echo",
        input={"steps": [{"id": "a", "tool": "echo", "arguments": {"message": "a"}}]},
        metadata={
            "plan_id": plan.id,
            "plan_revision": plan.revision,
            "plan_step_id": "a",
            "goal": plan.goal[:2000],
        },
        max_attempts=2,
        task_id=step_task_id(plan, plan.steps[0]),
    )
    container.tasks.enqueue(task.id)
    container.tasks.claim_for_execution(task.id)
    container.tasks.begin_attempt(task.id)
    with pytest.raises(ConflictError):
        container.planning.execute_plan(plan.id)
    recovered, _, count = container.planning.recover_plan(plan.id)
    assert count == 1
    assert recovered.status.value == "completed"
    assert container.tasks.get(task.id).status.value == "succeeded"


def test_replan_never_replaces_an_already_successful_step(container: Container) -> None:
    agent, session = _setup(container, allowed={"echo"}, name="preserve-success")
    plan = container.planning.create_plan(
        "preserve",
        steps=[
            {"id": "bad", "tool": "echo", "arguments": {"message": "bad"}},
            {
                "id": "child",
                "tool": "echo",
                "arguments": {"message": "child"},
                "depends_on": ["bad"],
            },
        ],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
    )
    now = plan.updated_at
    container.plan_store.replace_step_runs(
        plan.id,
        1,
        [
            PlanStepRun(
                plan_id=plan.id,
                revision=1,
                step_id="bad",
                status=StepRunStatus.FAILED,
                error={"code": "tool_failed"},
                updated_at=now,
            ),
            PlanStepRun(
                plan_id=plan.id,
                revision=1,
                step_id="child",
                status=StepRunStatus.SUCCEEDED,
                output={"message": "child"},
                updated_at=now,
            ),
        ],
    )
    replanned = container.planning.replan_plan(plan.id)
    assert {step.id for step in replanned.steps} == {"bad", "child"}
    runs = {run.step_id: run for run in container.plan_store.list_step_runs(plan.id, 2)}
    assert runs["child"].status is StepRunStatus.SUCCEEDED
    assert runs["child"].preserved is True


def test_budget_uses_persisted_revision_baseline() -> None:
    from agent_core.planning.budget import budget_from_record

    budget = budget_from_record(
        {
            "max_tokens": 100,
            "usage": {"tokens": 20, "cost_usd": 0.2},
            "revision_base_usage": {"tokens": 15, "cost_usd": 0.15},
        },
        ledger=None,
        plan_id="pln_test",
        revision=2,
    )
    budget.start_revision(BudgetUsage(tokens=20, cost_usd=0.2))
    budget.sync(BudgetUsage(tokens=5, cost_usd=0.05))
    assert budget.usage.tokens == 20
    assert budget.usage.cost_usd == pytest.approx(0.20)


def test_forward_reference_dag_is_executable(container: Container) -> None:
    agent, session = _setup(container, allowed={"echo"}, name="forward-dag")
    plan = container.planning.create_plan(
        "forward references",
        steps=[
            {
                "id": "child",
                "tool": "echo",
                "arguments": {"message": {"$from": "parent", "path": "message"}},
                "depends_on": ["parent"],
            },
            {
                "id": "parent",
                "tool": "echo",
                "arguments": {"message": "parent-output"},
            },
        ],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
    )
    updated, _ = container.planning.execute_plan(plan.id)
    assert updated.status.value == "completed"
    runs = {run.step_id: run for run in container.plan_store.list_step_runs(plan.id, 1)}
    assert runs["child"].output == {"message": "parent-output"}


def test_sequential_plan_reuses_deterministic_task(container: Container) -> None:
    from agent_core.planning.execution import plan_task_id

    agent, session = _setup(container, allowed={"echo"}, name="sequential-task-id")
    plan = container.planning.create_plan(
        "crash",
        steps=[{"id": "a", "tool": "echo", "arguments": {"message": "once"}}],
        agent_id=agent.id,
        session_id=session.id,
    )
    task = container.tasks.create(
        agent_id=agent.id,
        session_id=session.id,
        title=f"plan {plan.id} r{plan.revision}: crash",
        input={
            "steps": [
                {
                    "id": "a",
                    "tool": "echo",
                    "arguments": {"message": "once"},
                    "depends_on": [],
                }
            ]
        },
        metadata={
            "plan_id": plan.id,
            "plan_revision": plan.revision,
            "goal": plan.goal[:2000],
        },
        task_id=plan_task_id(plan),
    )
    updated, _ = container.planning.execute_plan(plan.id)
    assert updated.status.value == "completed"
    assert updated.task_id == task.id
    assert len(container.tasks.list(agent_id=agent.id, limit=100)) == 1


def test_sequential_plan_adopts_already_completed_task(container: Container) -> None:
    from agent_core.planning.execution import plan_task_id

    agent, session = _setup(container, allowed={"echo"}, name="sequential-adopt")
    plan = container.planning.create_plan(
        "adopt",
        steps=[{"id": "a", "tool": "echo", "arguments": {"message": "done"}}],
        agent_id=agent.id,
        session_id=session.id,
    )
    task = container.tasks.create(
        agent_id=agent.id,
        session_id=session.id,
        title=f"plan {plan.id} r{plan.revision}: adopt",
        input={
            "steps": [
                {
                    "id": "a",
                    "tool": "echo",
                    "arguments": {"message": "done"},
                    "depends_on": [],
                }
            ]
        },
        metadata={
            "plan_id": plan.id,
            "plan_revision": plan.revision,
            "goal": plan.goal[:2000],
        },
        task_id=plan_task_id(plan),
    )
    container.tasks.enqueue(task.id)
    container.runtime.execute(task.id)
    updated, report = container.planning.execute_plan(plan.id)
    assert updated.status.value == "completed"
    assert updated.task_id == task.id
    assert report is not None and report.completed is True
    assert report.tool_executions == []


def test_auto_replan_unexpected_error_does_not_abort_execution(
    container: Container, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.planning.replanning import PlanReplanner

    container.registry.register(_TransientTool("flaky-explode"))
    agent, session = _setup(container, allowed={"echo", "flaky-explode"}, name="replan-error")
    plan = container.planning.create_plan(
        "failure",
        steps=[{"id": "bad", "tool": "flaky-explode", "arguments": {}}],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
        auto_replan=True,
    )

    def explode(self: PlanReplanner, plan_arg: Any, **kwargs: Any) -> Any:
        raise RuntimeError("planner defect")

    monkeypatch.setattr(PlanReplanner, "replan", explode)
    updated, _ = container.planning.execute_plan(plan.id)
    assert updated.status.value == "failed"
    assert updated.revision == 1


def test_goal_action_verbs_require_word_boundaries() -> None:
    from agent_core.planning import understand_goal

    assert understand_goal("already").needs_clarification is True
    assert understand_goal("read the document").needs_clarification is False


def test_auto_replan_respects_configured_iteration_and_revision_bounds(
    container: Container,
) -> None:
    from agent_core.planning import PlanningLimits

    container.registry.register(_TransientTool("flaky-bounds"))
    agent, session = _setup(container, allowed={"echo", "flaky-bounds"}, name="replan-bounds")
    container.planning._limits = PlanningLimits(max_replanning_iterations=0)
    plan = container.planning.create_plan(
        "bounded",
        steps=[{"id": "bad", "tool": "flaky-bounds", "arguments": {}}],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
        auto_replan=True,
    )
    updated, _ = container.planning.execute_plan(plan.id)
    assert updated.status.value == "failed"
    assert updated.revision == 1
    assert updated.replanning_count == 0

    container.planning._limits = PlanningLimits(max_replanning_iterations=5)
    container.planning._max_revisions = 1
    bounded = container.planning.create_plan(
        "bounded revisions",
        steps=[{"id": "bad", "tool": "flaky-bounds", "arguments": {}}],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
        auto_replan=True,
    )
    updated, _ = container.planning.execute_plan(bounded.id)
    assert updated.status.value == "failed"
    assert updated.revision == 2
    assert updated.replanning_count == 1


def test_replan_budget_does_not_double_count_preserved_task_usage(
    container: Container,
) -> None:
    from types import SimpleNamespace

    from agent_core.planning.dag_executor import step_task_id

    class _Invocations:
        def __init__(self, usage_by_task: dict[str, int]) -> None:
            self._usage_by_task = usage_by_task

        def list(self, *, task_id: str | None = None, session_id: str | None = None) -> Any:
            del session_id
            tokens = self._usage_by_task.get(task_id or "", 0)
            if not tokens:
                return []
            return [
                SimpleNamespace(
                    usage={
                        "total_tokens": tokens,
                        "actual_cost_usd": tokens / 100,
                    }
                )
            ]

    container.registry.register(_TransientTool("flaky-budget"))
    agent, session = _setup(container, allowed={"echo", "flaky-budget"}, name="budget-preserve")
    plan = container.planning.create_plan(
        "preserve accounting",
        steps=[
            {
                "id": "bad",
                "tool": "flaky-budget",
                "arguments": {},
                "priority": 100,
            },
            {
                "id": "independent",
                "tool": "echo",
                "arguments": {"message": "ok"},
                "priority": 50,
            },
        ],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
        max_concurrent=1,
        auto_replan=True,
    )
    by_id = {step.id: step for step in plan.steps}
    dag = container.planning._executor._dag
    dag._model_invocations = _Invocations(
        {
            step_task_id(plan, by_id["bad"]): 5,
            step_task_id(plan, by_id["independent"]): 7,
        }
    )
    updated, _ = container.planning.execute_plan(plan.id)
    assert updated.revision == 3
    # Revision 1 spent 5 + 7.  Replanning retries only the failed step, whose
    # replacement task has no model usage.  The preserved sibling's 7 tokens
    # are already in revision_base_usage and must not be counted again.
    assert updated.budget["usage"]["tokens"] == 12
    assert updated.budget["usage"]["cost_usd"] == pytest.approx(0.12)
    assert updated.budget["revision_base_usage"] == updated.budget["usage"]
    runs = {
        run.step_id: run for run in container.plan_store.list_step_runs(plan.id, updated.revision)
    }
    assert runs["independent"].preserved is True


def test_execute_persists_missing_revision_budget_baseline(
    container: Container,
) -> None:
    from dataclasses import replace

    agent, session = _setup(container, allowed={"echo"}, name="baseline-backfill")
    plan = container.planning.create_plan(
        "baseline",
        steps=[{"id": "a", "tool": "echo", "arguments": {"message": "a"}}],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
    )
    legacy_budget = {
        key: value for key, value in plan.budget.items() if key != "revision_base_usage"
    }
    legacy = replace(plan, budget=legacy_budget)
    assert container.plan_store.save(
        legacy,
        expected_revision=plan.revision,
        expected_updated_at=plan.updated_at,
    )
    updated, _ = container.planning.execute_plan(plan.id)
    assert updated.status.value == "completed"
    stored = container.plan_store.get(plan.id)
    assert stored is not None
    assert stored.budget["revision_base_usage"] == {"tokens": 0, "cost_usd": 0.0}


def test_no_progress_retry_row_does_not_spin_the_scheduler(
    container: Container,
) -> None:
    from agent_core.planning.spec import PlanStepRun, StepRunStatus

    agent, session = _setup(container, allowed={"echo"}, name="no-progress")
    plan = container.planning.create_plan(
        "blocked retry",
        steps=[
            {"id": "bad", "tool": "echo", "arguments": {"message": "bad"}},
            {
                "id": "child",
                "tool": "echo",
                "arguments": {"message": "child"},
                "depends_on": ["bad"],
            },
        ],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
    )
    now = plan.updated_at
    container.plan_store.replace_step_runs(
        plan.id,
        1,
        [
            PlanStepRun(
                plan_id=plan.id,
                revision=1,
                step_id="bad",
                status=StepRunStatus.FAILED,
                error={"code": "tool_failed"},
                updated_at=now,
            ),
            PlanStepRun(
                plan_id=plan.id,
                revision=1,
                step_id="child",
                status=StepRunStatus.RETRY_SCHEDULED,
                updated_at=now,
            ),
        ],
    )
    updated, _ = container.planning.execute_plan(plan.id)
    assert updated.status.value == "failed"
    assert updated.error is not None
    assert updated.error["code"] == "tool_failed"


def test_revision_cannot_broaden_persisted_delegation_authority(
    container: Container,
) -> None:
    from agent_core.errors import ValidationError

    primary = container.agents.register(
        RegisterAgentRequest(name="authority-primary", allowed_tools=frozenset({"echo"}))
    )
    worker = container.agents.register(
        RegisterAgentRequest(name="authority-worker", allowed_tools=frozenset({"echo"}))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=primary.id).id)
    plan = container.planning.create_plan(
        "authority",
        steps=[{"id": "a", "tool": "echo", "arguments": {"message": "a"}}],
        agent_id=primary.id,
        session_id=session.id,
        execution_mode="dag",
        allow_delegation=False,
    )
    with pytest.raises(ValidationError):
        container.planning.revise_plan(
            plan.id,
            steps=[
                {
                    "id": "a",
                    "tool": "echo",
                    "arguments": {"message": "a"},
                    "agent_id": worker.id,
                }
            ],
            allow_delegation=True,
        )
    assert container.planning.get_plan(plan.id).revision == 1


def test_execution_rejects_delegation_without_persisted_authority(
    container: Container,
) -> None:
    from dataclasses import replace

    primary = container.agents.register(
        RegisterAgentRequest(name="exec-authority-primary", allowed_tools=frozenset({"echo"}))
    )
    worker = container.agents.register(
        RegisterAgentRequest(name="exec-authority-worker", allowed_tools=frozenset({"echo"}))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=primary.id).id)
    plan = container.planning.create_plan(
        "authority",
        steps=[
            {
                "id": "delegated",
                "tool": "echo",
                "arguments": {"message": "a"},
                "agent_id": worker.id,
            }
        ],
        agent_id=primary.id,
        session_id=session.id,
        execution_mode="dag",
    )
    denied = replace(plan, delegation_allowed=False)
    assert container.plan_store.save(
        denied,
        expected_revision=plan.revision,
        expected_updated_at=plan.updated_at,
    )
    with pytest.raises(PlanInvalidError) as exc:
        container.planning.execute_plan(plan.id)
    assert any(
        issue["code"] == "delegation_not_authorized" for issue in exc.value.details["issues"]
    )


def test_sequential_execution_rejects_persisted_delegation(
    container: Container,
) -> None:
    from dataclasses import replace

    from agent_core.errors import ValidationError

    agent, session = _setup(container, allowed={"echo"}, name="legacy-delegation")
    dag = container.planning.create_plan(
        "legacy",
        steps=[
            {
                "id": "a",
                "tool": "echo",
                "arguments": {"message": "a"},
                "agent_id": agent.id,
            }
        ],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
    )
    sequential = replace(dag, execution_mode="sequential")
    assert container.plan_store.save(
        sequential,
        expected_revision=dag.revision,
        expected_updated_at=dag.updated_at,
    )
    with pytest.raises(ValidationError) as exc:
        container.planning.execute_plan(dag.id)
    assert "execution_mode='dag'" in str(exc.value)


def test_expectation_failure_is_not_auto_replanned(container: Container) -> None:
    agent, session = _setup(container, allowed={"echo"}, name="no-expect-replan")
    plan = container.planning.create_plan(
        "deterministic gate",
        steps=[
            {
                "id": "bad",
                "tool": "echo",
                "arguments": {"message": "x"},
                "expect": {"path": "message", "equals": "never"},
            }
        ],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
        auto_replan=True,
    )
    updated, _ = container.planning.execute_plan(plan.id)
    assert updated.status.value == "failed"
    assert updated.revision == 1
    assert updated.replanning_count == 0
    assert updated.error is not None
    assert updated.error["code"] == "expectation_failed"


def test_revision_budget_recovers_invocation_usage_after_crash(
    container: Container,
) -> None:
    from types import SimpleNamespace

    from agent_core.planning.dag_executor import step_task_id

    class _Invocations:
        def __init__(self, task_id: str, tokens: int) -> None:
            self._task_id = task_id
            self._tokens = tokens

        def list(self, *, task_id: str | None = None, session_id: str | None = None) -> Any:
            del session_id
            if task_id != self._task_id:
                return []
            return [
                SimpleNamespace(
                    usage={
                        "total_tokens": self._tokens,
                        "actual_cost_usd": self._tokens / 100,
                    }
                )
            ]

    agent, session = _setup(container, allowed={"echo"}, name="revision-usage")
    plan = container.planning.create_plan(
        "recover usage",
        steps=[{"id": "a", "tool": "echo", "arguments": {"message": "a"}}],
        agent_id=agent.id,
        session_id=session.id,
        execution_mode="dag",
    )
    container.planning._model_invocations = _Invocations(step_task_id(plan, plan.steps[0]), 9)
    # The task's provider usage reached the canonical invocation store, but
    # the plan budget write did not happen before the process stopped.
    assert plan.budget["usage"]["tokens"] == 0
    revised = container.planning.revise_plan(
        plan.id,
        steps=[{"id": "a", "tool": "echo", "arguments": {"message": "b"}}],
        strategy="deterministic",
    )
    assert revised.budget["usage"]["tokens"] == 9
    assert revised.budget["revision_base_usage"]["tokens"] == 9


def test_sequential_capability_delegation_is_rejected_before_worker_lookup(
    container: Container,
) -> None:
    from agent_core.errors import ValidationError

    agent, session = _setup(container, allowed={"echo"}, name="sequential-cap")
    with pytest.raises(ValidationError) as exc:
        container.planning.create_plan(
            "delegate a capability",
            steps=[
                {
                    "id": "a",
                    "tool": "math.evaluate",
                    "arguments": {"expression": "1+1"},
                    "capability": "missing-capability",
                }
            ],
            agent_id=agent.id,
            session_id=session.id,
            execution_mode="sequential",
        )
    assert "execution_mode='dag'" in str(exc.value)
    assert exc.value.details["step_ids"] == ["a"]


def test_planner_usage_survives_invalid_documents_and_auto_fallback(
    container: Container, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.errors import ValidationError
    from agent_core.planning import plan_with_repair

    agent, session = _setup(container, allowed={"echo"}, name="planner-usage")
    calls = 0

    def generator(issues: Any, previous: Any) -> tuple[tuple[PlanStep, ...], str, dict[str, Any]]:
        nonlocal calls
        del issues, previous
        calls += 1
        if calls == 1:
            error = ValidationError("invalid planning document")
            error.usage = BudgetUsage(tokens=5, cost_usd=0.05)
            raise error
        return (
            (PlanStep(id="ok", tool="echo", arguments={"message": "ok"}),),
            "repaired",
            {"usage": {"tokens": 6, "cost_usd": 0.06}},
        )

    proposal = plan_with_repair(
        goal="say ok",
        generator=generator,
        verifier=container.planning.verifier,
        agent=agent,
        max_repair_attempts=1,
    )
    assert proposal.usage.tokens == 11
    assert proposal.usage.cost_usd == pytest.approx(0.11)

    def fail_model(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise PlanInvalidError(
            "model planning failed",
            usage=BudgetUsage(tokens=9, cost_usd=0.09),
        )

    monkeypatch.setattr(container.planning, "_model", fail_model)
    fallback = container.planning.create_plan(
        "say hello", strategy="auto", agent_id=agent.id, session_id=session.id
    )
    assert fallback.strategy == "deterministic"
    # The failed model attempts are real spend even though the deterministic
    # fallback produced the executable contract.
    assert fallback.budget["usage"] == {"tokens": 9, "cost_usd": 0.09}
    assert fallback.budget["revision_base_usage"] == {"tokens": 9, "cost_usd": 0.09}


def test_plan_rejects_resource_names_that_the_graph_cannot_schedule() -> None:
    from agent_core.errors import ValidationError
    from agent_core.planning import parse_plan_steps

    with pytest.raises(ValidationError) as exc:
        parse_plan_steps(
            [
                {
                    "id": "a",
                    "tool": "echo",
                    "arguments": {"message": "a"},
                    "resources": {"not a resource": 1},
                }
            ]
        )
    assert "invalid resource name" in str(exc.value)


def test_legacy_delegation_authority_fails_closed_on_non_boolean() -> None:
    from agent_core.planning.store import SqlitePlanStore

    payload, allowed = SqlitePlanStore._decode_goal_spec(
        '{"_delegation_allowed": "false", "objective": "x"}'
    )
    assert allowed is False
    assert "_delegation_allowed" not in payload
