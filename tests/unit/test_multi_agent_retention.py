"""Mission, checkpoint and artifact retention (offline, deterministic)."""

from __future__ import annotations

import os
import tempfile

import pytest

from agent_core.errors import NotFoundError, ValidationError
from agent_core.memory.permissions import MemoryActor
from agent_core.multi_agent.artifacts import ArtifactStore
from agent_core.multi_agent.durable import MissionStatus, MissionStore
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations

OLD = "2026-01-01T00:00:00Z"
NEW = "2026-06-01T00:00:00Z"
CUTOFF = "2026-03-01T00:00:00Z"


@pytest.fixture
def db():
    database = SqliteDatabase(os.path.join(tempfile.mkdtemp(), "retention.db"))
    apply_migrations(database)
    yield database


class _Clock:
    def __init__(self, now: str) -> None:
        self.now = now

    def __call__(self) -> str:
        return self.now


@pytest.fixture
def clock():
    return _Clock(OLD)


@pytest.fixture
def store(db, clock):
    return MissionStore(db, clock=clock)


def _finished(store, clock, mission_id, *, at, status=MissionStatus.COMPLETED):
    clock.now = at
    mission = store.create(trace_id="t", state={"n": mission_id}, mission_id=mission_id)
    store.checkpoint(mission)
    return store.update(
        mission_id, expected_version=mission.version, state={"n": mission_id}, status=status
    )


def test_old_terminal_mission_and_its_checkpoints_are_removed(store, clock, db):
    _finished(store, clock, "old", at=OLD)
    report = store.prune(updated_before=CUTOFF)
    assert report.missions_deleted == 1
    assert report.checkpoints_deleted == 1
    with pytest.raises(NotFoundError):
        store.get("old")
    assert db.query_all("SELECT 1 FROM coordination_checkpoints WHERE mission_id = 'old'") == []


def test_recent_terminal_mission_is_kept(store, clock):
    _finished(store, clock, "recent", at=NEW)
    assert store.prune(updated_before=CUTOFF).missions_deleted == 0
    assert store.get("recent").status == MissionStatus.COMPLETED


def test_active_mission_is_never_pruned_however_old(store, clock):
    clock.now = OLD
    store.create(trace_id="t", state={}, mission_id="running")
    report = store.prune(updated_before=NEW)
    assert report.missions_deleted == 0
    assert store.get("running").status == MissionStatus.ACTIVE


def test_failed_and_cancelled_missions_are_terminal_and_prunable(store, clock):
    _finished(store, clock, "f", at=OLD, status=MissionStatus.FAILED)
    _finished(store, clock, "c", at=OLD, status=MissionStatus.CANCELLED)
    assert store.prune(updated_before=CUTOFF).missions_deleted == 2


def test_limit_bounds_one_pass(store, clock):
    for i in range(3):
        _finished(store, clock, f"m{i}", at=OLD)
    first = store.prune(updated_before=CUTOFF, limit=2)
    assert first.missions_deleted == 2
    assert store.prune(updated_before=CUTOFF, limit=2).missions_deleted == 1


def test_invalid_limit_and_cutoff_are_rejected(store):
    with pytest.raises(ValidationError):
        store.prune(updated_before=CUTOFF, limit=0)
    with pytest.raises(ValidationError):
        store.prune(updated_before="not-a-timestamp")


def test_artifacts_of_pruned_mission_are_removed_but_shared_blob_is_kept(db, store, clock):
    artifacts = ArtifactStore(db, tempfile.mkdtemp())
    _finished(store, clock, "old", at=OLD)
    _finished(store, clock, "keep", at=NEW)
    gone = artifacts.put(
        mission_id="old", content=b"same", media_type="text/plain", produced_by="w"
    )
    kept = artifacts.put(
        mission_id="keep", content=b"same", media_type="text/plain", produced_by="w"
    )
    only_old = artifacts.put(
        mission_id="old", content=b"unique", media_type="text/plain", produced_by="w"
    )

    report = store.prune(updated_before=CUTOFF, artifact_store=artifacts)

    assert report.artifacts_deleted == 2
    assert report.blobs_deleted == 1  # "unique" is unreferenced; "same" is still held by "keep"
    assert artifacts.read(kept.artifact_id, actor=MemoryActor.operator()) == b"same"
    with pytest.raises(NotFoundError):
        artifacts.metadata(gone.artifact_id, actor=MemoryActor.operator())
    with pytest.raises(NotFoundError):
        artifacts.metadata(only_old.artifact_id, actor=MemoryActor.operator())


def test_prune_is_idempotent(store, clock):
    _finished(store, clock, "old", at=OLD)
    store.prune(updated_before=CUTOFF)
    again = store.prune(updated_before=CUTOFF)
    assert (again.missions_deleted, again.checkpoints_deleted) == (0, 0)
