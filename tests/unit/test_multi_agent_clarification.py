"""Clarification and handoff round-trips (offline, deterministic)."""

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
    ClarificationRequested,
    DelegatedStep,
    DelegationState,
    HandoffRequested,
    SupervisorAgent,
)
from agent_core.multi_agent.durable import MissionStatus, MissionStore
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations


def _reg(**caps: str) -> CapabilityRegistry:
    reg = CapabilityRegistry()
    for agent_id, cap in caps.items():
        reg.register(
            AgentProfile(
                agent_id=agent_id,
                role=AgentRole.EXECUTOR,
                capabilities=frozenset({cap}),
                max_concurrent=2,
            )
        )
    return reg


def _store() -> MissionStore:
    db = SqliteDatabase(os.path.join(tempfile.mkdtemp(), "clar.db"))
    apply_migrations(db)
    return MissionStore(db)


def test_clarification_parks_the_step_and_never_fails_over():
    reg = _reg(w_primary="work", w_backup="work")
    sup = SupervisorAgent("sup", reg, AgentMessageBus(), mission_store=_store())
    calls: list[str] = []

    def executor(agent, step_id, payload):
        calls.append(agent.agent_id)
        if "clarification" not in payload:
            raise ClarificationRequested("which region should I use?")
        return "done"

    report = sup.coordinate(
        [DelegatedStep(step_id="s", required_capability="work", idempotent=True)],
        executor,
        coordination_id="clar-park",
    )
    result = report.results["s"]
    assert result.state is DelegationState.WAITING
    assert result.error_code == "clarification_requested"
    assert result.error == "which region should I use?"
    assert result.side_effects_possible is False
    assert len(calls) == 1  # the backup was never asked
    assert report.waiting_steps == ("s",)
    assert sup._missions.get("clar-park").status == MissionStatus.ACTIVE


def test_answer_round_trip_resumes_the_step_with_the_answer_in_its_payload():
    reg = _reg(w1="work")
    sup = SupervisorAgent("sup", reg, AgentMessageBus(), mission_store=_store())
    seen: list[object] = []

    def executor(agent, step_id, payload):
        seen.append(payload.get("clarification"))
        if "clarification" not in payload:
            raise ClarificationRequested("which region?")
        return f"deployed to {payload['clarification']}"

    step = DelegatedStep(step_id="s", required_capability="work")
    sup.coordinate([step], executor, coordination_id="clar-rt")
    report = sup.coordinate(
        [step],
        executor,
        resume_mission_id="clar-rt",
        clarification_answers={"s": "eu-west-1"},
    )
    assert report.succeeded is True
    assert report.results["s"].output == "deployed to eu-west-1"
    assert seen == [None, "eu-west-1"]
    assert sup._missions.get("clar-rt").status == MissionStatus.COMPLETED


def test_parked_non_idempotent_step_is_not_recorded_as_unknown_outcome():
    """A parked step never started, so resume must run it, not mark it unknown."""
    reg = _reg(w1="work")
    sup = SupervisorAgent("sup", reg, AgentMessageBus(), mission_store=_store())

    def executor(agent, step_id, payload):
        if "clarification" not in payload:
            raise ClarificationRequested("which?")
        return "ok"

    step = DelegatedStep(step_id="s", required_capability="work", idempotent=False)
    sup.coordinate([step], executor, coordination_id="clar-nonidem")
    report = sup.coordinate(
        [step],
        executor,
        resume_mission_id="clar-nonidem",
        clarification_answers={"s": "yes"},
    )
    assert report.results["s"].succeeded is True
    assert report.results["s"].error_code is None


def test_dependents_of_a_parked_step_wait_rather_than_fail():
    reg = _reg(w1="work")
    sup = SupervisorAgent("sup", reg, AgentMessageBus(), mission_store=_store())
    ran: list[str] = []

    def executor(agent, step_id, payload):
        ran.append(step_id)
        if step_id == "a" and "clarification" not in payload:
            raise ClarificationRequested("need detail")
        return "ok"

    steps = [
        DelegatedStep(step_id="a", required_capability="work"),
        DelegatedStep(step_id="b", required_capability="work", depends_on=("a",)),
    ]
    report = sup.coordinate(steps, executor, coordination_id="clar-dep")
    assert ran == ["a"]
    assert report.results["b"].error_code == "dependency_waiting"
    assert report.waiting_steps == ("a", "b")


def test_handoff_retries_on_the_requested_capability_on_a_different_agent():
    reg = _reg(generalist="research", analyst="analysis")
    sup = SupervisorAgent("sup", reg, AgentMessageBus())
    calls: list[str] = []

    def executor(agent, step_id, payload):
        calls.append(agent.agent_id)
        if agent.agent_id == "generalist":
            raise HandoffRequested("analysis", "needs statistical review")
        return "analysed"

    report = sup.coordinate([DelegatedStep(step_id="s", required_capability="research")], executor)
    result = report.results["s"]
    assert result.succeeded is True
    assert result.agent_id == "analyst"
    assert result.attempted_agents == ("generalist", "analyst")
    assert calls == ["generalist", "analyst"]


def test_handoff_to_a_capability_nobody_has_fails_cleanly():
    reg = _reg(generalist="research")
    sup = SupervisorAgent("sup", reg, AgentMessageBus())

    def executor(agent, step_id, payload):
        raise HandoffRequested("quantum-analysis")

    result = sup.coordinate(
        [DelegatedStep(step_id="s", required_capability="research")], executor
    ).results["s"]
    assert result.succeeded is False
    assert result.error_code == "no_candidate"


def test_handoff_counts_against_the_attempt_budget():
    from agent_core.multi_agent.supervisor import CoordinationBudget

    reg = _reg(generalist="research", analyst="analysis")
    sup = SupervisorAgent("sup", reg, AgentMessageBus())

    def executor(agent, step_id, payload):
        raise HandoffRequested("analysis")

    result = sup.coordinate(
        [DelegatedStep(step_id="s", required_capability="research")],
        executor,
        spend_budget=CoordinationBudget(max_attempts=1),
    ).results["s"]
    assert result.succeeded is False
    assert result.error_code == "budget_exhausted"


def test_clarification_question_and_handoff_capability_are_validated():
    with pytest.raises(ValueError):
        ClarificationRequested("   ")
    with pytest.raises(ValueError):
        ClarificationRequested("x" * 1001)
    with pytest.raises(ValueError):
        HandoffRequested("")


def test_answers_are_validated_before_anything_runs():
    reg = _reg(w1="work")
    sup = SupervisorAgent("sup", reg, AgentMessageBus(), mission_store=_store())
    step = DelegatedStep(step_id="s", required_capability="work")
    with pytest.raises(ValidationError):
        sup.coordinate([step], lambda *a: "ok", clarification_answers={"s": "x" * 2001})
    with pytest.raises(ValidationError):
        sup.coordinate([step], lambda *a: "ok", clarification_answers={"nope": "hi"})
    with pytest.raises(ValidationError):
        sup.coordinate([step], lambda *a: "ok", clarification_answers={"s": "   "})
