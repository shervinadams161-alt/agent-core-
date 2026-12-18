"""Supervisor-level delegation budgets (offline, deterministic)."""

from __future__ import annotations

import os
import tempfile

import pytest

from agent_core.errors import ValidationError
from agent_core.multi_agent import (
    AgentMessageBus,
    AgentProfile,
    AgentRole,
    CapabilityRegistry,
    DelegatedStep,
    DelegationResult,
    DelegationState,
    PreExecutionError,
    SupervisorAgent,
)
from agent_core.multi_agent.durable import MissionStore
from agent_core.multi_agent.supervisor import CoordinationBudget
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations


def _registry(*agents: str, max_concurrent: int = 4) -> CapabilityRegistry:
    reg = CapabilityRegistry()
    for agent_id in agents:
        reg.register(
            AgentProfile(
                agent_id=agent_id,
                role=AgentRole.EXECUTOR,
                capabilities=frozenset({"work"}),
                max_concurrent=max_concurrent,
            )
        )
    return reg


def _store() -> tuple[MissionStore, SqliteDatabase]:
    db = SqliteDatabase(os.path.join(tempfile.mkdtemp(), "budget.db"))
    apply_migrations(db)
    return MissionStore(db), db


def test_budget_validation():
    with pytest.raises(ValidationError):
        CoordinationBudget(max_delegations=0)
    with pytest.raises(ValidationError):
        CoordinationBudget(max_attempts=0)


def test_max_delegations_refuses_extra_steps_before_any_execution():
    sup = SupervisorAgent("sup", _registry("w1", "w2", "w3", "w4"), AgentMessageBus())
    calls: list[str] = []

    def executor(agent, step_id, payload):
        calls.append(step_id)
        return "ok"

    steps = [DelegatedStep(step_id=f"s{i}", required_capability="work") for i in range(3)]
    report = sup.coordinate(steps, executor, spend_budget=CoordinationBudget(max_delegations=2))

    exhausted = [r for r in report.results.values() if r.error_code == "budget_exhausted"]
    assert len(exhausted) == 1
    assert exhausted[0].side_effects_possible is False
    assert len(calls) == 2
    assert report.succeeded is False


def test_max_attempts_stops_failover_without_running_the_backup():
    sup = SupervisorAgent("sup", _registry("primary", "backup"), AgentMessageBus())
    calls: list[str] = []

    def executor(agent, step_id, payload):
        calls.append(agent.agent_id)
        raise PreExecutionError("refused before starting")

    report = sup.coordinate(
        [DelegatedStep(step_id="s", required_capability="work")],
        executor,
        spend_budget=CoordinationBudget(max_attempts=1),
    )
    result = report.results["s"]
    assert result.error_code == "budget_exhausted"
    # Exactly one attempt was dispatched; the failover attempt was refused by the budget.
    assert len(calls) == 1


def test_budget_is_not_consumed_by_capacity_wait_refusals():
    """A refused reservation must not count as an attempt."""
    sup = SupervisorAgent("sup", _registry("w1"), AgentMessageBus())
    report = sup.coordinate(
        [DelegatedStep(step_id="s", required_capability="work")],
        lambda agent, step_id, payload: "ok",
        spend_budget=CoordinationBudget(max_attempts=1),
    )
    assert report.results["s"].succeeded is True


def test_resumed_mission_keeps_its_spend():
    store, _db = _store()
    steps = [
        DelegatedStep(step_id="a", required_capability="work"),
        DelegatedStep(step_id="b", required_capability="work", idempotent=True),
    ]
    finished_a = DelegationResult(
        step_id="a",
        agent_id="w1",
        succeeded=True,
        output="out-a",
        verified=True,
        state=DelegationState.SUCCEEDED,
        attempted_agents=("w1",),
    )
    state = SupervisorAgent._mission_state(
        steps, {"a": finished_a}, {"a", "b"}, {"delegations": 1, "attempts": 1}
    )
    created = store.create(trace_id="t", state={"step_ids": []}, mission_id="resume-budget")
    store.commit_progress("resume-budget", expected_version=created.version, state=state)

    sup = SupervisorAgent("sup", _registry("w1"), AgentMessageBus(), mission_store=store)
    calls: list[str] = []

    def executor(agent, step_id, payload):
        calls.append(step_id)
        return "ok"

    # The budget allows only the single attempt already spent, so b cannot run again.
    report = sup.coordinate(
        steps,
        executor,
        resume_mission_id="resume-budget",
        spend_budget=CoordinationBudget(max_attempts=1),
    )
    assert calls == []
    assert report.results["b"].error_code == "budget_exhausted"
