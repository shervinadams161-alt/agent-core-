"""Artifact store and shared-memory hub (offline, deterministic)."""

from __future__ import annotations

import os
import tempfile

import pytest

from agent_core.errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from agent_core.events.bus import EventBus
from agent_core.memory.permissions import MemoryActor
from agent_core.memory.service import MemoryService
from agent_core.memory.store import InMemoryMemoryStore
from agent_core.multi_agent.artifacts import (
    MAX_ARTIFACT_BYTES,
    ArtifactIntegrityError,
    ArtifactStore,
)
from agent_core.multi_agent.shared_memory import SharedMemoryHub
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations
from agent_core.persistence.repositories import SqliteEventRepository


@pytest.fixture
def db():
    database = SqliteDatabase(os.path.join(tempfile.mkdtemp(), "art.db"))
    apply_migrations(database)
    yield database
    database.close()


# ----------------------------------------------------------------- artifacts


def test_put_then_read_round_trips_and_records_digest(db):
    store = ArtifactStore(db, tempfile.mkdtemp())
    record = store.put(
        mission_id="m1", content=b"finding: 42", media_type="text/plain", produced_by="w1"
    )
    assert record.size_bytes == len(b"finding: 42")
    assert len(record.sha256) == 64
    assert store.read(record.artifact_id, actor=MemoryActor.agent("w1")) == b"finding: 42"


def test_identical_content_shares_one_blob_but_keeps_separate_records(db):
    root = tempfile.mkdtemp()
    store = ArtifactStore(db, root)
    a = store.put(mission_id="m1", content=b"same", media_type="text/plain", produced_by="w1")
    b = store.put(mission_id="m1", content=b"same", media_type="text/plain", produced_by="w2")
    assert a.artifact_id != b.artifact_id
    assert a.sha256 == b.sha256
    blobs = [f for _, _, files in os.walk(root) for f in files]
    assert len(blobs) == 1


def test_disallowed_media_type_and_oversize_are_rejected(db):
    store = ArtifactStore(db, tempfile.mkdtemp())
    with pytest.raises(ValidationError):
        store.put(
            mission_id="m1", content=b"x", media_type="application/x-msdownload", produced_by="w1"
        )
    with pytest.raises(ValidationError):
        store.put(
            mission_id="m1",
            content=b"x" * (MAX_ARTIFACT_BYTES + 1),
            media_type="text/plain",
            produced_by="w1",
        )


def test_tampered_blob_is_detected_on_read(db):
    root = tempfile.mkdtemp()
    store = ArtifactStore(db, root)
    record = store.put(
        mission_id="m1", content=b"original", media_type="text/plain", produced_by="w1"
    )
    path = store._backend._path_for(record.sha256)
    path.write_bytes(b"replaced")
    with pytest.raises(ArtifactIntegrityError):
        store.read(record.artifact_id, actor=MemoryActor.agent("w1"))


def test_unknown_artifact_is_not_found(db):
    with pytest.raises(NotFoundError):
        ArtifactStore(db, tempfile.mkdtemp()).read("art_missing", actor=MemoryActor.operator())


def test_list_for_mission_is_scoped(db):
    store = ArtifactStore(db, tempfile.mkdtemp())
    store.put(mission_id="m1", content=b"a", media_type="text/plain", produced_by="w1")
    store.put(mission_id="m2", content=b"b", media_type="text/plain", produced_by="w1")
    assert [r.mission_id for r in store.list_for_mission("m1", actor=MemoryActor.operator())] == [
        "m1"
    ]


# -------------------------------------------------------------- shared memory


@pytest.fixture
def hub(db):
    memory = MemoryService(InMemoryMemoryStore(), events=EventBus(SqliteEventRepository(db)))
    return SharedMemoryHub(db, memory), memory


def test_member_publishes_and_other_member_reads_with_writer_attribution(hub):
    shared, _ = hub
    shared.create_namespace("research", owner_agent_id="sup", members=["w1", "w2"])
    entry = shared.publish("research", writer_agent_id="w1", content="rate is 4%", key="rate")
    assert entry.written_by == "w1"
    seen = shared.read("research", reader_agent_id="w2")
    assert [e.content for e in seen] == ["rate is 4%"]
    assert seen[0].written_by == "w1"


def test_non_member_cannot_publish_or_read(hub):
    shared, _ = hub
    shared.create_namespace("research", owner_agent_id="sup", members=["w1"])
    with pytest.raises(PermissionDeniedError):
        shared.publish("research", writer_agent_id="intruder", content="x")
    with pytest.raises(PermissionDeniedError):
        shared.read("research", reader_agent_id="intruder")


def test_unknown_namespace_and_duplicate_creation(hub):
    shared, _ = hub
    with pytest.raises(NotFoundError):
        shared.read("nope", reader_agent_id="w1")
    shared.create_namespace("ns", owner_agent_id="sup")
    with pytest.raises(ConflictError):
        shared.create_namespace("ns", owner_agent_id="sup")


def test_invalid_namespace_names_are_rejected(hub):
    shared, _ = hub
    for bad in ["", "has space", "x" * 65, "semi;colon"]:
        with pytest.raises(ValidationError):
            shared.create_namespace(bad, owner_agent_id="sup")


def test_superseded_entries_are_not_returned(hub):
    shared, _ = hub
    shared.create_namespace("ns", owner_agent_id="sup", members=["w1"])
    shared.publish("ns", writer_agent_id="w1", content="v1", key="k")
    shared.publish("ns", writer_agent_id="w1", content="v2", key="k", on_conflict="supersede")
    contents = [e.content for e in shared.read("ns", reader_agent_id="w1")]
    assert contents == ["v2"]


def test_memory_service_still_refuses_a_direct_shared_write_by_an_agent(hub):
    """The hub's operator path is the only way to create SHARED records."""
    _, memory = hub
    with pytest.raises(PermissionDeniedError):
        memory.remember(
            agent_id="w1",
            content="direct",
            actor=MemoryActor.agent("w1"),
            scope="shared",
        )
