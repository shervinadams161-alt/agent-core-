"""Tests for workflow, provider intelligence, and tool governance upgrades,
TokenAuthority, and SystemEvaluator."""

from __future__ import annotations

import threading

import pytest

from agent_core.errors import (
    BudgetExceededError,
    CircuitOpenError,
    PermissionDeniedError,
    ValidationError,
)
from agent_core.observability.evaluation import EvaluationCase, RegressionDetector, SystemEvaluator
from agent_core.permissions.identity import TokenAuthority
from agent_core.providers.intelligence import (
    BudgetLedger,
    BudgetLimits,
    CircuitBreaker,
    CircuitState,
    ProviderPerformanceTracker,
)
from agent_core.reasoning import (
    DeterministicPlanningStrategy,
    GoalManager,
    PlanningContext,
    PlanningEngine,
)
from agent_core.tools.intelligence import (
    ToolHealthMonitor,
    ToolIdempotencyStore,
    validate_tool_dependencies,
)
from agent_core.workflow import (
    Compensation,
    Condition,
    WorkflowEngine,
    WorkflowSpec,
    WorkflowStatus,
    WorkflowStep,
    WorkflowStepContext,
    plan_to_workflow,
)


def test_workflow_parallel_idempotency_checkpoint_and_rollback() -> None:
    rolled_back: list[str] = []
    calls = {"a": 0}

    def step_a(out):
        calls["a"] += 1
        return "A"

    def step_b(out):
        return f"{out['a']}+B"

    def step_fail(out):
        raise RuntimeError("boom")

    spec = WorkflowSpec(
        workflow_id="wf_rollback",
        steps=(
            WorkflowStep(
                step_id="a",
                action=step_a,
                idempotency_key="k_a",
                compensation=Compensation(handler=lambda _: rolled_back.append("a")),
            ),
            WorkflowStep(
                step_id="b",
                action=step_b,
                depends_on=("a",),
                condition=Condition(predicate=lambda out: out.get("a") == "A"),
                compensation=Compensation(handler=lambda _: rolled_back.append("b")),
            ),
            WorkflowStep(step_id="c", action=step_fail, depends_on=("b",)),
        ),
    )
    engine = WorkflowEngine(max_workers=2)
    res = engine.run(spec, rollback_on_failure=True)
    assert res.status == WorkflowStatus.FAILED
    assert res.compensated_steps == ("b", "a")
    assert rolled_back == ["b", "a"]

    # Idempotency hit when re-running step_a with same key
    spec2 = WorkflowSpec(
        workflow_id="wf_idem",
        steps=(WorkflowStep(step_id="a", action=step_a, idempotency_key="k_a"),),
    )
    res2 = engine.run(spec2)
    assert res2.status == WorkflowStatus.SUCCEEDED
    assert res2.step_records["a"].status == "idempotent_hit"
    assert calls["a"] == 1


@pytest.mark.parametrize("seconds", [0.0, -1.0, float("inf"), float("nan")])
def test_workflow_rejects_non_positive_or_non_finite_timeouts(seconds: float) -> None:
    with pytest.raises(ValidationError, match="deadline_s"):
        WorkflowSpec(workflow_id="wf-invalid-deadline", deadline_s=seconds)

    with pytest.raises(ValidationError, match="timeout_s"):
        WorkflowSpec(
            workflow_id="wf-invalid-step-timeout",
            steps=(WorkflowStep(step_id="step", action=lambda _outputs: None, timeout_s=seconds),),
        )


def test_workflow_rejects_negative_retry_count() -> None:
    with pytest.raises(ValidationError, match="max_retries"):
        WorkflowSpec(
            workflow_id="wf-invalid-retries",
            steps=(WorkflowStep(step_id="step", action=lambda _outputs: None, max_retries=-1),),
        )


def test_step_typeerror_is_not_retried_with_a_second_context_call() -> None:
    calls: list[int] = []

    def action(_outputs, context):
        assert context is not None
        calls.append(1)
        raise TypeError("internal action failure")

    result = WorkflowEngine().run(
        WorkflowSpec(
            workflow_id="wf_typeerror_once",
            steps=(WorkflowStep(step_id="step", action=action),),
        )
    )

    assert result.status == WorkflowStatus.FAILED
    assert calls == [1]


def test_global_deadline_is_exposed_to_steps_and_stops_dependants() -> None:
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    captured_deadlines: list[tuple[float | None, float | None]] = []
    compensation_calls: list[str] = []
    later_steps: list[str] = []

    def blocking_action(_outputs, context: WorkflowStepContext) -> str:
        captured_deadlines.append((context.deadline_monotonic, context.workflow_deadline_monotonic))
        started.set()
        release.wait(timeout=1.0)
        finished.set()
        return "late"

    result = WorkflowEngine().run(
        WorkflowSpec(
            workflow_id="wf_global_deadline_context",
            deadline_s=0.25,
            steps=(
                WorkflowStep(
                    step_id="prepare",
                    action=lambda _outputs: "prepared",
                    compensation=Compensation(
                        handler=lambda _outputs: compensation_calls.append("prepare")
                    ),
                ),
                WorkflowStep(
                    step_id="blocking",
                    depends_on=("prepare",),
                    action=blocking_action,
                ),
                WorkflowStep(
                    step_id="dependent",
                    depends_on=("blocking",),
                    action=lambda _outputs: (later_steps.append("ran"), "unexpected")[1],
                ),
            ),
        )
    )
    release.set()
    assert finished.wait(timeout=1.0)

    assert started.is_set()
    assert captured_deadlines[0][0] is not None
    assert captured_deadlines[0][1] is not None
    assert captured_deadlines[0][0] == captured_deadlines[0][1]
    assert result.status == WorkflowStatus.TIMED_OUT
    assert result.execution_uncertain is True
    assert result.compensation_suppressed is True
    assert result.step_records["blocking"].execution_uncertain is True
    assert result.step_records["dependent"].status == "timed_out"
    assert result.step_records["prepare"].compensation_status == "suppressed_uncertain"
    assert compensation_calls == []
    assert later_steps == []


def test_plan_compiles_to_workflow_and_executes() -> None:
    gm = GoalManager()
    goal = gm.create("Compile plan to workflow")
    pe = PlanningEngine()
    plan = pe.plan(goal, DeterministicPlanningStrategy(), PlanningContext())
    wf = plan_to_workflow(plan, lambda tid, desc: (lambda out: f"done:{tid}"))
    res = WorkflowEngine().run(wf)
    assert res.status == WorkflowStatus.SUCCEEDED
    assert len(res.outputs) == len(plan.tasks)


def test_circuit_breaker_budget_ledger_and_performance_tracker() -> None:
    now = {"t": 0.0}
    cb = CircuitBreaker(failure_threshold=2, recovery_timeout_s=5.0, clock=lambda: now["t"])
    assert cb.state("gemini") == CircuitState.CLOSED
    cb.record_failure("gemini")
    cb.record_failure("gemini")
    assert cb.state("gemini") == CircuitState.OPEN
    with pytest.raises(CircuitOpenError):
        cb.ensure_allowed("gemini")
    now["t"] = 6.0
    assert cb.state("gemini") == CircuitState.HALF_OPEN
    cb.record_success("gemini")
    assert cb.state("gemini") == CircuitState.CLOSED

    ledger = BudgetLedger(BudgetLimits(max_tokens=100, max_cost_usd=1.0))
    ledger.reserve("r1", tokens=60, cost_usd=0.5)
    with pytest.raises(BudgetExceededError):
        ledger.reserve("r2", tokens=50, cost_usd=0.1)
    ledger.commit("r1", actual_tokens=40, actual_cost_usd=0.3)
    assert ledger.snapshot().remaining_tokens == 60

    perf = ProviderPerformanceTracker()
    perf.record("gemini:flash", succeeded=True, latency_ms=120.0)
    perf.record("gemini:flash", succeeded=False, latency_ms=200.0)
    assert perf.success_rate("gemini:flash") == 0.5
    assert perf.avg_latency_ms("gemini:flash") == 160.0


def test_tool_intelligence_and_dependency_cycles() -> None:
    idem = ToolIdempotencyStore()
    idem.put("t1:k1", {"ok": True})
    hit, val = idem.get("t1:k1")
    assert hit is True and val == {"ok": True}

    hm = ToolHealthMonitor(unhealthy_threshold=2)
    assert hm.record("web_fetch", succeeded=False, latency_ms=50.0) is True
    assert hm.record("web_fetch", succeeded=False, latency_ms=50.0) is False
    assert hm.is_healthy("web_fetch") is False

    order = validate_tool_dependencies({"a": (), "b": ("a",), "c": ("b",)})
    assert order == ["a", "b", "c"]
    with pytest.raises(ValidationError):
        validate_tool_dependencies({"a": ("b",), "b": ("a",)})


def test_token_authority_and_system_evaluator() -> None:
    now = {"t": 1000.0}
    auth = TokenAuthority("super-secret-signing-key", clock=lambda: now["t"])
    tok = auth.issue("agt_1", scopes=("agent:run", "memory:read"), ttl_seconds=60)
    ident = auth.verify(tok, required_scope="agent:run")
    assert ident.agent_id == "agt_1"
    with pytest.raises(PermissionDeniedError):
        auth.verify(tok, required_scope="admin:write")
    now["t"] = 2000.0
    with pytest.raises(PermissionDeniedError):
        auth.verify(tok)

    ev = SystemEvaluator()
    base = ev.evaluate([EvaluationCase("c1", "ok", lambda: 42, lambda x: x == 42)])
    curr = ev.evaluate([EvaluationCase("c1", "fail", lambda: 0, lambda x: x == 42)])
    reg = RegressionDetector().compare(base, curr)
    assert reg.regressed is True
    assert reg.pass_rate_delta == -1.0
