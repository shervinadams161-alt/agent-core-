"""Supervisor artifact integration (offline, deterministic).

A producer's successful output is stored as an artifact, its id is attached to
the step result, and a dependent receives only the reference. The dependent
reads through the store, which checks the grant. Non-granted agents are denied.
"""

from __future__ import annotations

import os
import tempfile
from typing import Any

import pytest

from agent_core.errors import PermissionDeniedError
from agent_core.memory.permissions import MemoryActor
from agent_core.multi_agent import (
    AgentMessageBus,
    AgentProfile,
    AgentRole,
    CapabilityRegistry,
    DelegatedStep,
    SupervisorAgent,
)
from agent_core.multi_agent.artifacts import ArtifactStore
from agent_core.multi_agent.durable import result_from_dict, result_to_dict
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations


@pytest.fixture
def db():
    database = SqliteDatabase(os.path.join(tempfile.mkdtemp(), "art-sup.db"))
    apply_migrations(database)
    yield database
    database.close()


def _registry() -> CapabilityRegistry:
    reg = CapabilityRegistry()
    reg.register(
        AgentProfile(
            agent_id="w1",
            role=AgentRole.EXECUTOR,
            capabilities=frozenset({"produce"}),
            max_concurrent=2,
        )
    )
    reg.register(
        AgentProfile(
            agent_id="w2",
            role=AgentRole.EXECUTOR,
            capabilities=frozenset({"consume"}),
            max_concurrent=2,
        )
    )
    return reg


STEPS = [
    DelegatedStep(step_id="a", required_capability="produce"),
    DelegatedStep(step_id="b", required_capability="consume", depends_on=("a",)),
]


class Worker:
    """Records the payload each step received."""

    def __init__(self, produced: str = "finding: 42") -> None:
        self.produced = produced
        self.payloads: dict[str, dict[str, Any]] = {}

    def __call__(self, agent: AgentProfile, step_id: str, payload: Any) -> str:
        self.payloads[step_id] = dict(payload)
        return self.produced if step_id == "a" else f"used {len(payload)} keys"


def _run(db, worker: Worker, store: ArtifactStore):
    sup = SupervisorAgent("sup", _registry(), AgentMessageBus(), artifacts=store)
    return sup.coordinate(STEPS, worker, coordination_id="co-1")


def test_producer_output_is_registered_and_referenced_on_result(db):
    store = ArtifactStore(db, tempfile.mkdtemp())
    report = _run(db, Worker(), store)
    result = report.results["a"]
    assert result.succeeded
    assert len(result.artifact_ids) == 1
    record = store.metadata(result.artifact_ids[0], actor=MemoryActor.agent("w1"))
    assert record.task_id == "a"
    assert record.name == "a"
    assert record.produced_by == "w1"
    assert store.read(record.artifact_id, actor=MemoryActor.agent("w1")) == b"finding: 42"


def test_result_artifact_is_pinned_to_the_coordination(db):
    store = ArtifactStore(db, tempfile.mkdtemp())
    report = _run(db, Worker(), store)
    artifact_id = report.results["a"].artifact_ids[0]
    rows = db.query_all(
        "SELECT holder_kind, holder_id FROM artifact_pins WHERE artifact_id = ?", (artifact_id,)
    )
    assert [(r["holder_kind"], r["holder_id"]) for r in rows] == [("coordination", "co-1")]


def test_dependent_receives_reference_not_content_and_can_read_via_grant(db):
    store = ArtifactStore(db, tempfile.mkdtemp())
    worker = Worker()
    report = _run(db, worker, store)
    artifact_id = report.results["a"].artifact_ids[0]
    refs = worker.payloads["b"]["artifact_refs"]
    assert refs == [artifact_id]
    assert "finding: 42" not in str(worker.payloads["b"])
    assert store.read(artifact_id, actor=MemoryActor.agent("w2")) == b"finding: 42"


def test_non_granted_agent_cannot_read_the_reference(db):
    store = ArtifactStore(db, tempfile.mkdtemp())
    report = _run(db, Worker(), store)
    artifact_id = report.results["a"].artifact_ids[0]
    with pytest.raises(PermissionDeniedError):
        store.read(artifact_id, actor=MemoryActor.agent("w3"))


def test_steps_without_dependencies_get_no_artifact_refs(db):
    store = ArtifactStore(db, tempfile.mkdtemp())
    worker = Worker()
    _run(db, worker, store)
    assert "artifact_refs" not in worker.payloads["a"]


def test_oversize_output_stays_inline_and_no_artifact_is_fabricated(db):
    store = ArtifactStore(db, tempfile.mkdtemp(), max_bytes=8)
    report = _run(db, Worker(produced="far more than eight bytes"), store)
    assert report.results["a"].succeeded
    assert report.results["a"].artifact_ids == ()
    assert report.results["a"].output == "far more than eight bytes"
    assert store.search(actor=MemoryActor.operator()) == []


def test_artifact_ids_survive_the_durable_round_trip(db):
    store = ArtifactStore(db, tempfile.mkdtemp())
    report = _run(db, Worker(), store)
    original = report.results["a"]
    restored = result_from_dict(result_to_dict(original))
    assert restored.artifact_ids == original.artifact_ids
