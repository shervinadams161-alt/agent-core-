"""Checkpoint and resume for supervisor missions (offline, deterministic).

The "crash" states are constructed explicitly: a mission row that is still
ACTIVE, with step ``a`` finished and step ``b`` marked started but never
finished. That is exactly what a process dying mid-step leaves behind.
"""

from __future__ import annotations

import os
import tempfile
from typing import Any

import pytest

from agent_core.errors import ConflictError, ValidationError
from agent_core.multi_agent import (
    AgentMessageBus,
    AgentProfile,
    AgentRole,
    CapabilityRegistry,
    DelegatedStep,
    DelegationResult,
    DelegationState,
    SupervisorAgent,
)
from agent_core.multi_agent.durable import (
    CheckpointIntegrityError,
    MissionStatus,
    MissionStore,
    result_from_dict,
    result_to_dict,
)
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations


@pytest.fixture
def db():
    database = SqliteDatabase(os.path.join(tempfile.mkdtemp(), "resume.db"))
    apply_migrations(database)
    yield database
    database.close()


def _registry() -> CapabilityRegistry:
    reg = CapabilityRegistry()
    reg.register(
        AgentProfile(
            agent_id="w1",
            role=AgentRole.EXECUTOR,
            capabilities=frozenset({"work"}),
            max_concurrent=4,
        )
    )
    return reg


def _steps(*, b_idempotent: bool = False) -> list[DelegatedStep]:
    return [
        DelegatedStep(step_id="a", required_capability="work"),
        DelegatedStep(
            step_id="b",
            required_capability="work",
            depends_on=("a",),
            idempotent=b_idempotent,
        ),
        DelegatedStep(step_id="c", required_capability="work", depends_on=("b",)),
    ]


class Recorder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, agent: AgentProfile, step_id: str, payload: Any) -> str:
        self.calls.append(step_id)
        return f"out-{step_id}"


def _store(db: SqliteDatabase) -> MissionStore:
    counter = iter(range(1, 10_000))
    return MissionStore(
        db,
        clock=lambda: "2026-12-17T00:00:00Z",
        id_factory=lambda: f"{next(counter):06d}",
    )


def _crash_mission(store: MissionStore, steps: list[DelegatedStep], mission_id: str) -> None:
    """Mission that finished ``a`` and started ``b`` but never recorded its outcome."""
    finished_a = DelegationResult(
        step_id="a",
        agent_id="w1",
        succeeded=True,
        output="out-a",
        verified=True,
        state=DelegationState.SUCCEEDED,
        attempted_agents=("w1",),
    )
    state = SupervisorAgent._mission_state(steps, {"a": finished_a}, {"a", "b"})
    created = store.create(trace_id="t", state={"step_ids": []}, mission_id=mission_id)
    # Commit through the same atomic path the supervisor uses, so a checkpoint exists.
    store.commit_progress(mission_id, expected_version=created.version, state=state)


def test_completed_run_is_persisted_with_checkpoints(db):
    store = _store(db)
    sup = SupervisorAgent("sup", _registry(), AgentMessageBus(), mission_store=store)
    rec = Recorder()
    report = sup.coordinate(_steps(), rec, coordination_id="run-1")

    assert report.succeeded is True
    mission = store.get("run-1")
    assert mission.status == MissionStatus.COMPLETED
    assert mission.version > 1
    latest = store.latest_checkpoint("run-1")
    assert latest is not None
    assert set(latest.payload["state"]["results"]) == {"a", "b", "c"}
    assert latest.payload["state"]["started"] == ["a", "b", "c"]


def test_resume_does_not_rerun_finished_steps_and_marks_unknown_outcome(db):
    store = _store(db)
    steps = _steps(b_idempotent=False)
    _crash_mission(store, steps, "m-crash")
    sup = SupervisorAgent("sup", _registry(), AgentMessageBus(), mission_store=store)
    rec = Recorder()

    report = sup.coordinate(steps, rec, resume_mission_id="m-crash")

    assert "a" not in rec.calls  # finished before the crash: never re-run
    assert "b" not in rec.calls  # non-idempotent and outcome unknown: never re-run
    assert report.results["a"].succeeded is True
    assert report.results["b"].error_code == "unknown_outcome"
    assert report.results["b"].side_effects_possible is True
    # c was skipped only because b's outcome is uncertain: not a final failure (Mission 4).
    assert report.results["c"].error_code == "dependency_uncertain"
    assert report.succeeded is False
    # Mission 4: an uncertain step is not a failure. It awaits operator reconciliation.
    assert store.get("m-crash").status == MissionStatus.NEEDS_RECONCILIATION


def test_resume_reruns_started_idempotent_step(db):
    store = _store(db)
    steps = _steps(b_idempotent=True)
    _crash_mission(store, steps, "m-idem")
    sup = SupervisorAgent("sup", _registry(), AgentMessageBus(), mission_store=store)
    rec = Recorder()

    report = sup.coordinate(steps, rec, resume_mission_id="m-idem")

    assert rec.calls == ["b", "c"]  # b is idempotent, so safe to repeat; a is not re-run
    assert report.succeeded is True
    assert store.get("m-idem").status == MissionStatus.COMPLETED


def test_resume_refuses_a_finished_mission(db):
    store = _store(db)
    sup = SupervisorAgent("sup", _registry(), AgentMessageBus(), mission_store=store)
    sup.coordinate(_steps(), Recorder(), coordination_id="done-1")
    with pytest.raises(ConflictError):
        sup.coordinate(_steps(), Recorder(), resume_mission_id="done-1")


def test_resume_rejects_a_different_step_graph(db):
    store = _store(db)
    _crash_mission(store, _steps(), "m-graph")
    sup = SupervisorAgent("sup", _registry(), AgentMessageBus(), mission_store=store)
    other = [DelegatedStep(step_id="x", required_capability="work")]
    with pytest.raises(ValidationError):
        sup.coordinate(other, Recorder(), resume_mission_id="m-graph")


def test_resume_without_a_store_is_rejected():
    sup = SupervisorAgent("sup", _registry(), AgentMessageBus())
    with pytest.raises(ValidationError):
        sup.coordinate(_steps(), Recorder(), resume_mission_id="anything")


def test_resume_refuses_a_tampered_checkpoint(db):
    store = _store(db)
    _crash_mission(store, _steps(), "m-tamper")
    with db.transaction() as conn:
        conn.execute(
            "UPDATE coordination_checkpoints SET payload_json = ? WHERE mission_id = ?",
            ('{"state":{},"status":"active"}', "m-tamper"),
        )
    sup = SupervisorAgent("sup", _registry(), AgentMessageBus(), mission_store=store)
    with pytest.raises(CheckpointIntegrityError):
        sup.coordinate(_steps(), Recorder(), resume_mission_id="m-tamper")


def test_reusing_a_coordination_id_is_a_conflict(db):
    store = _store(db)
    sup = SupervisorAgent("sup", _registry(), AgentMessageBus(), mission_store=store)
    sup.coordinate(_steps(), Recorder(), coordination_id="dup-1")
    with pytest.raises(ConflictError):
        sup.coordinate(_steps(), Recorder(), coordination_id="dup-1")


def test_delegation_result_round_trips_through_storage():
    original = DelegationResult(
        step_id="s",
        agent_id="w1",
        succeeded=False,
        error="boom",
        error_code="unknown_outcome",
        state=DelegationState.FAILED,
        side_effects_possible=True,
        attempted_agents=("w1", "w2"),
        duration_seconds=1.5,
    )
    assert result_from_dict(result_to_dict(original)) == original
