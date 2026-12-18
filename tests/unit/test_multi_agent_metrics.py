"""Advanced coordination metrics: counters must agree with the coordination report."""

from __future__ import annotations

from agent_core.multi_agent import (
    AgentMessageBus,
    AgentProfile,
    AgentRole,
    CapabilityRegistry,
    ClarificationRequested,
    CoordinationBudget,
    DelegatedStep,
    HandoffRequested,
    SupervisorAgent,
)
from agent_core.observability.metrics import MetricsRegistry


def _sup(metrics: MetricsRegistry, *caps: tuple[str, str], max_workers: int = 4) -> SupervisorAgent:
    reg = CapabilityRegistry()
    for agent_id, cap in caps:
        reg.register(
            AgentProfile(
                agent_id=agent_id,
                role=AgentRole.EXECUTOR,
                capabilities=frozenset({cap}),
                max_concurrent=4,
            )
        )
    return SupervisorAgent(
        "sup-m", reg, AgentMessageBus(), metrics=metrics, max_workers=max_workers
    )


def _counter(metrics: MetricsRegistry, name: str, **labels: str) -> float:
    return metrics.counter(name, **labels).value


def test_success_is_counted_per_state_and_per_outcome():
    metrics = MetricsRegistry()
    sup = _sup(metrics, ("w1", "work"))
    sup.coordinate(
        [DelegatedStep(step_id="a", required_capability="work")],
        lambda agent, sid, payload: "ok",
    )
    assert _counter(metrics, "multi_agent_coordinations_total", outcome="succeeded") == 1
    assert _counter(metrics, "multi_agent_delegations_total", state="succeeded") == 1


def test_budget_refusals_and_clarifications_are_counted():
    metrics = MetricsRegistry()
    # Independent steps race for one delegation when dispatched in parallel, so which step is
    # refused was nondeterministic. One worker makes dispatch order the listed order.
    sup = _sup(metrics, ("w1", "work"), max_workers=1)

    def executor(agent, sid, payload):
        if sid == "ask":
            raise ClarificationRequested("which?")
        return "ok"

    sup.coordinate(
        [
            DelegatedStep(step_id="ask", required_capability="work"),
            DelegatedStep(step_id="x", required_capability="work"),
        ],
        executor,
        spend_budget=CoordinationBudget(max_delegations=1),
    )
    assert _counter(metrics, "multi_agent_clarifications_total") == 1
    assert _counter(metrics, "multi_agent_budget_exhausted_total") == 1
    assert _counter(metrics, "multi_agent_coordinations_total", outcome="failed") == 1


def test_handoffs_and_approval_holds_are_counted():
    metrics = MetricsRegistry()
    sup = _sup(metrics, ("gen", "research"), ("ana", "analysis"))

    def executor(agent, sid, payload):
        if agent.agent_id == "gen":
            raise HandoffRequested("analysis")
        return "ok"

    sup.coordinate([DelegatedStep(step_id="s", required_capability="research")], executor)
    assert _counter(metrics, "multi_agent_handoffs_total") == 1

    sup.coordinate(
        [DelegatedStep(step_id="g", required_capability="analysis", requires_approval=True)],
        lambda *a: "ok",
    )
    assert (
        _counter(metrics, "multi_agent_approval_holds_total", reason="approval_gate_missing") == 1
    )


def test_duration_histogram_receives_one_observation_per_coordination():
    metrics = MetricsRegistry()
    sup = _sup(metrics, ("w1", "work"))
    for _ in range(2):
        sup.coordinate(
            [DelegatedStep(step_id="a", required_capability="work")],
            lambda agent, sid, payload: "ok",
        )
    snapshot = metrics.histogram("multi_agent_coordination_seconds").snapshot()
    assert snapshot["count"] == 2
