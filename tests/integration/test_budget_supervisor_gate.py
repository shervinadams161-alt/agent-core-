"""The Supervisor refuses to start delegated work once a budget scope is exhausted."""

from __future__ import annotations

from typing import Any

from agent_core.agents.service import RegisterAgentRequest
from agent_core.multi_agent import DelegatedStep
from agent_core.providers.intelligence import BudgetLedger, BudgetLimits, ScopeLimit


def _register_echo_workers(container: Any, *names: str) -> None:
    for name in names:
        container.agents.register(RegisterAgentRequest(name=name, allowed_tools=("echo",)))
    container.supervisor.registry.sync_from_agent_service(container.agents)


def _echo_step(step_id: str, message: str) -> DelegatedStep:
    return DelegatedStep(
        step_id=step_id,
        required_capability="echo",
        payload={"tool": "echo", "arguments": {"message": message}},
    )


class _CountingRuntime:
    """Wraps the real runtime and counts how many delegated tasks were started."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.started = 0

    def execute(self, task_id: str) -> Any:
        self.started += 1
        return self._inner.execute(task_id)


def _run(container: Any, ledger: BudgetLedger | None, runtime: Any, steps: list[DelegatedStep]):
    return container.supervisor.coordinate_runtime(
        steps,
        agent_service=container.agents,
        session_service=container.sessions,
        task_service=container.tasks,
        runtime=runtime,
        deadline_seconds=30,
        budget_ledger=ledger,
    )


def test_supervisor_blocks_before_any_model_call_when_its_budget_is_exhausted(
    container: Any,
) -> None:
    _register_echo_workers(container, "gate-a", "gate-b")
    supervisor_id = container.supervisor.supervisor_id
    ledger = BudgetLedger(BudgetLimits(max_tokens=10_000, max_cost_usd=100.0))
    ledger.set_scope_limit(
        ScopeLimit(f"supervisor:{supervisor_id}", max_total_tokens=5), reason="test cap"
    )
    ledger.reserve("prior", tokens=5, scopes=[f"supervisor:{supervisor_id}"])
    ledger.commit("prior", actual_tokens=5, usage_source="provider")

    runtime = _CountingRuntime(container.runtime)
    report = _run(
        container,
        ledger,
        runtime,
        [_echo_step("p", "one"), _echo_step("q", "two")],
    )

    assert runtime.started == 0  # no delegated task, so no model call
    assert report.succeeded is False
    assert set(report.failed_steps) == {"p", "q"}
    explanation = report.budget_exhaustion
    assert explanation is not None
    assert explanation["reason"] == "budget_exhausted"
    assert explanation["blocked"] is True
    assert explanation["scope_key"] == f"supervisor:{supervisor_id}"
    assert explanation["dimension"] == "total_tokens"
    assert explanation["remaining"] == 0
    assert sorted(explanation["blocked_steps"]) == ["p", "q"]
    assert "no model call was made" in explanation["message"]


def test_supervisor_runs_normally_when_the_budget_has_room(container: Any) -> None:
    _register_echo_workers(container, "room-a", "room-b")
    ledger = BudgetLedger(BudgetLimits(max_tokens=10_000, max_cost_usd=100.0))
    runtime = _CountingRuntime(container.runtime)
    report = _run(container, ledger, runtime, [_echo_step("p", "one")])

    assert report.budget_exhaustion is None
    assert report.succeeded is True
    assert runtime.started == 1


def test_coordination_without_a_ledger_is_unchanged(container: Any) -> None:
    _register_echo_workers(container, "plain-a", "plain-b")
    report = _run(container, None, container.runtime, [_echo_step("p", "one")])
    assert report.succeeded is True
    assert report.budget_exhaustion is None
