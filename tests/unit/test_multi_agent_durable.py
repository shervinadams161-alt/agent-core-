"""Durable mission state: compare-and-swap, checkpoints, integrity."""

from __future__ import annotations

import os
import tempfile

import pytest

from agent_core.errors import ConflictError, NotFoundError, ValidationError
from agent_core.multi_agent.durable import (
    CheckpointIntegrityError,
    MissionStatus,
    MissionStore,
    StaleMissionVersion,
)
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations


@pytest.fixture
def db():
    path = os.path.join(tempfile.mkdtemp(), "durable.db")
    database = SqliteDatabase(path)
    apply_migrations(database)
    yield database
    database.close()


def _store(db: SqliteDatabase) -> MissionStore:
    counter = iter(range(1, 10_000))
    return MissionStore(
        db,
        clock=lambda: "2026-12-17T00:00:00Z",
        id_factory=lambda: f"{next(counter):06d}",
    )


def test_create_starts_active_at_version_one(db):
    store = _store(db)
    mission = store.create(trace_id="tr-1", state={"steps": ["a"]})
    assert mission.status == MissionStatus.ACTIVE
    assert mission.version == 1
    assert mission.state == {"steps": ["a"]}
    assert mission.trace_id == "tr-1"


def test_update_with_current_version_advances_version(db):
    store = _store(db)
    mission = store.create(trace_id="t", state={"n": 0})
    updated = store.update(mission.mission_id, expected_version=1, state={"n": 1})
    assert updated.version == 2
    assert updated.state == {"n": 1}


def test_stale_update_is_rejected_and_does_not_overwrite(db):
    store = _store(db)
    mission = store.create(trace_id="t", state={"n": 0})
    store.update(mission.mission_id, expected_version=1, state={"n": "winner"})
    with pytest.raises(StaleMissionVersion) as excinfo:
        store.update(mission.mission_id, expected_version=1, state={"n": "loser"})
    assert excinfo.value.details["current_version"] == 2
    assert store.get(mission.mission_id).state == {"n": "winner"}


def test_terminal_mission_cannot_change_status(db):
    store = _store(db)
    mission = store.create(trace_id="t", state={})
    done = store.update(
        mission.mission_id, expected_version=1, state={}, status=MissionStatus.COMPLETED
    )
    with pytest.raises(ConflictError):
        store.update(
            mission.mission_id,
            expected_version=done.version,
            state={},
            status=MissionStatus.ACTIVE,
        )


def test_unknown_status_is_a_validation_error(db):
    store = _store(db)
    mission = store.create(trace_id="t", state={})
    with pytest.raises(ValidationError):
        store.update(mission.mission_id, expected_version=1, state={}, status="bogus")


def test_missing_mission_is_not_found(db):
    with pytest.raises(NotFoundError):
        _store(db).get("nope")


def test_oversized_state_is_rejected(db):
    store = _store(db)
    with pytest.raises(ValidationError):
        store.create(trace_id="t", state={"blob": "x" * (300 * 1024)})


def test_checkpoints_are_sequenced_and_latest_is_returned(db):
    store = _store(db)
    mission = store.create(trace_id="t", state={"step": 0})
    first = store.checkpoint(mission)
    mission = store.update(mission.mission_id, expected_version=1, state={"step": 1})
    second = store.checkpoint(mission)
    assert (first.seq, second.seq) == (1, 2)
    latest = store.latest_checkpoint(mission.mission_id)
    assert latest is not None
    assert latest.payload["state"] == {"step": 1}
    assert latest.mission_version == 2


def test_tampered_checkpoint_fails_integrity_check(db):
    store = _store(db)
    mission = store.create(trace_id="t", state={"ok": True})
    checkpoint = store.checkpoint(mission)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE coordination_checkpoints SET payload_json = ? WHERE checkpoint_id = ?",
            ('{"state":{"ok":false},"status":"active"}', checkpoint.checkpoint_id),
        )
    with pytest.raises(CheckpointIntegrityError):
        store.latest_checkpoint(mission.mission_id)


def test_latest_checkpoint_is_none_before_any_checkpoint(db):
    store = _store(db)
    mission = store.create(trace_id="t", state={})
    assert store.latest_checkpoint(mission.mission_id) is None
