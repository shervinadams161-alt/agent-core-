"""Structured specialist reports survive storage, and a stored run keeps its decision."""

from __future__ import annotations

import os
import tempfile

import pytest

from agent_core.multi_agent import (
    AgentMessageBus,
    AgentProfile,
    AgentRole,
    CapabilityRegistry,
    DelegatedStep,
    DelegationPolicy,
    DelegationResult,
    DelegationState,
    EvidenceItem,
    EvidenceKind,
    SpecialistReport,
    Stance,
    SupervisorAgent,
)
from agent_core.multi_agent.decision import DecisionPolicy
from agent_core.multi_agent.durable import MissionStore, result_from_dict, result_to_dict
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations


@pytest.fixture
def db():
    database = SqliteDatabase(os.path.join(tempfile.mkdtemp(), "evidence.db"))
    apply_migrations(database)
    yield database
    database.close()


def _report() -> SpecialistReport:
    return SpecialistReport(
        stance=Stance.AGREE,
        conclusion="approve",
        evidence=(
            EvidenceItem(
                claim_key="rate",
                value="4%",
                kind=EvidenceKind.FACT,
                sources=("doc-1", "doc-2"),
                confidence=0.9,
                age_days=3.0,
            ),
        ),
        rationale="two independent filings",
    )


def test_result_with_report_round_trips_through_storage():
    original = DelegationResult(
        step_id="s",
        agent_id="w1",
        succeeded=True,
        output="approve",
        verified=True,
        state=DelegationState.SUCCEEDED,
        attempted_agents=("w1",),
        report=_report(),
    )
    restored = result_from_dict(result_to_dict(original))
    assert restored == original
    assert restored.report is not None
    assert restored.report.evidence[0].sources == ("doc-1", "doc-2")


def test_result_without_report_still_round_trips_and_has_null_report():
    original = DelegationResult(
        step_id="s", agent_id="w1", succeeded=True, output="plain", state=DelegationState.SUCCEEDED
    )
    data = result_to_dict(original)
    assert data["report"] is None
    assert result_from_dict(data) == original


def test_legacy_stored_result_without_report_key_loads():
    legacy = result_to_dict(
        DelegationResult(
            step_id="s", agent_id="w1", succeeded=True, state=DelegationState.SUCCEEDED
        )
    )
    legacy.pop("report")  # rows written before the field existed
    assert result_from_dict(legacy).report is None


def test_stored_mission_keeps_structured_reports_and_decision(db):
    counter = iter(range(1, 1000))
    store = MissionStore(
        db,
        clock=lambda: "2026-12-17T00:00:00Z",
        id_factory=lambda: f"{next(counter):06d}",
    )
    reg = CapabilityRegistry()
    for agent_id in ("a", "b"):
        reg.register(
            AgentProfile(
                agent_id=agent_id,
                role=AgentRole.RESEARCHER,
                capabilities=frozenset({"research", f"only-{agent_id}"}),
            )
        )

    def executor(agent, step_id, payload):
        ref = agent.agent_id
        return SpecialistReport(
            stance=Stance.AGREE,
            conclusion="approve",
            evidence=(
                EvidenceItem(
                    claim_key="rate",
                    value="4%",
                    kind=EvidenceKind.FACT,
                    sources=(f"doc-{ref}-1", f"doc-{ref}-2"),
                ),
            ),
        )

    sup = SupervisorAgent(
        "sup",
        reg,
        AgentMessageBus(),
        policy=DelegationPolicy(require_result_verification=False),
        mission_store=store,
    )
    steps = [
        DelegatedStep(step_id="s1", required_capability="only-a"),
        DelegatedStep(step_id="s2", required_capability="only-b"),
    ]
    report = sup.coordinate(
        steps,
        executor,
        decision_policy=DecisionPolicy(min_specialists=2, min_voters=2),
    )
    assert report.decision is not None
    assert report.decision.accepted is True

    # The mission id is the coordination id (see Supervisor._create_mission).
    stored = store.get(report.coordination_id)
    saved = stored.state["results"]["s1"]["report"]
    assert saved["conclusion"] == "approve"
    assert stored.state["decision"]["verdict"] == "accepted"


def test_resume_restores_a_checkpointed_report_and_does_not_rerun_unknown_side_effects(db):
    """A report saved before a crash feeds the decision; an unknown outcome is not re-run."""
    counter = iter(range(1, 1000))
    store = MissionStore(
        db,
        clock=lambda: "2026-12-17T00:00:00Z",
        id_factory=lambda: f"{next(counter):06d}",
    )
    reg = CapabilityRegistry()
    for agent_id in ("a", "b"):
        reg.register(
            AgentProfile(
                agent_id=agent_id,
                role=AgentRole.RESEARCHER,
                capabilities=frozenset({"research", f"only-{agent_id}"}),
            )
        )
    steps = [
        DelegatedStep(step_id="s1", required_capability="only-a"),
        DelegatedStep(step_id="s2", required_capability="only-b", idempotent=False),
    ]
    finished_a = DelegationResult(
        step_id="s1",
        agent_id="a",
        succeeded=True,
        output="approve",
        verified=True,
        state=DelegationState.SUCCEEDED,
        attempted_agents=("a",),
        report=_report(),
    )
    # s1 finished and was checkpointed; s2 started, and its outcome was never recorded.
    # The mission was created with the same policy it resumes with; the policy is stored.
    stored_policy = DecisionPolicy(min_specialists=2, min_voters=2)
    state = SupervisorAgent._mission_state(
        steps,
        {"s1": finished_a},
        {"s1", "s2"},
        decision_policy=stored_policy.to_dict(),
    )
    created = store.create(trace_id="t", state={"step_ids": []}, mission_id="m-resume")
    store.commit_progress("m-resume", expected_version=created.version, state=state)

    ran: list[str] = []

    def executor(agent, step_id, payload):
        ran.append(step_id)
        return _report()

    sup = SupervisorAgent(
        "sup",
        reg,
        AgentMessageBus(),
        policy=DelegationPolicy(require_result_verification=False),
        mission_store=store,
    )
    report = sup.coordinate(
        steps,
        executor,
        resume_mission_id="m-resume",
        decision_policy=DecisionPolicy(min_specialists=2, min_voters=2),
    )

    assert "s1" not in ran  # finished work is not repeated
    assert "s2" not in ran  # non-idempotent unknown outcome is not blindly re-run
    assert report.results["s1"].report is not None  # restored from the checkpoint
    assert report.results["s2"].state == DelegationState.FAILED
    assert report.decision is not None
    assert report.decision.verdict.value == "no_quorum"  # only one specialist actually responded
    assert report.succeeded is False
