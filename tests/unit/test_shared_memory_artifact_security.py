"""Mission 3 security and integrity tests: shared memory and artifact store.

Offline and deterministic. Covers namespace isolation, membership and role
checks, ID-only bypass attempts, concurrent publish, versioning, integrity,
pins, lineage, purge, and cross-agent grants.
"""

from __future__ import annotations

import os
import tempfile
import threading
from datetime import UTC, datetime, timedelta

import pytest

from agent_core.errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from agent_core.events.bus import EventBus
from agent_core.memory.permissions import MemoryActor
from agent_core.memory.service import MemoryService
from agent_core.memory.store import InMemoryMemoryStore
from agent_core.multi_agent.artifacts import ArtifactIntegrityError, ArtifactStore
from agent_core.multi_agent.shared_memory import SharedMemoryHub, namespace_read_gate
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations
from agent_core.persistence.repositories import SqliteEventRepository

OP = MemoryActor.operator()


@pytest.fixture
def db():
    database = SqliteDatabase(os.path.join(tempfile.mkdtemp(), "sec.db"))
    apply_migrations(database)
    yield database
    database.close()


@pytest.fixture
def events(db):
    return EventBus(SqliteEventRepository(db))


@pytest.fixture
def hub(db, events):
    memory = MemoryService(
        InMemoryMemoryStore(),
        events=events,
        shared_read_gate=namespace_read_gate(db),
    )
    return SharedMemoryHub(db, memory, events=events)


@pytest.fixture
def store(db, events):
    return ArtifactStore(db, tempfile.mkdtemp(), events=events)


def _event_types(db) -> list[str]:
    return [r["event_type"] for r in db.query_all("SELECT event_type FROM events ORDER BY id")]


# ------------------------------------------------------------ namespace isolation


def test_entries_in_one_namespace_are_invisible_to_another(hub):
    hub.create_namespace("alpha", owner_agent_id="sup", members=["w1"])
    hub.create_namespace("beta", owner_agent_id="sup", members=["w2"])
    hub.publish("alpha", writer_agent_id="w1", content="alpha secret", key="k")
    assert hub.read("beta", reader_agent_id="w2") == []
    with pytest.raises(PermissionDeniedError):
        hub.read("alpha", reader_agent_id="w2")


def test_memory_id_of_namespace_entry_is_denied_to_outsiders(hub):
    """Knowing the memory id is not enough: the gate checks namespace membership."""
    hub.create_namespace("alpha", owner_agent_id="sup", members=["w1"])
    entry = hub.publish("alpha", writer_agent_id="w1", content="secret", key="k")
    memory = hub._memory
    with pytest.raises(PermissionDeniedError):
        memory.get(entry.memory_id, actor=MemoryActor.agent("outsider"))
    assert memory.get(entry.memory_id, actor=MemoryActor.agent("w1")).content == "secret"


def test_search_does_not_leak_namespace_entries_to_outsiders(hub):
    hub.create_namespace("alpha", owner_agent_id="sup", members=["w1"])
    hub.publish("alpha", writer_agent_id="w1", content="needle in haystack", key="k")
    found = hub._memory.search(actor=MemoryActor.agent("outsider"), query="needle")
    assert found == []


def test_entry_bound_to_two_namespaces_requires_membership_in_both(hub):
    hub.create_namespace("a", owner_agent_id="sup", members=["w1"])
    hub.create_namespace("b", owner_agent_id="sup", members=["w1", "w2"])
    entry = hub.publish("a", writer_agent_id="w1", content="x", key="k")
    with hub._db.transaction() as conn:
        conn.execute(
            "INSERT INTO shared_memory_entries (namespace, memory_id, written_by, trace_id, "
            "created_at, key, status) VALUES ('b', ?, 'w1', NULL, '2026-01-01T00:00:00Z', NULL, "
            "'active')",
            (entry.memory_id,),
        )
    with pytest.raises(PermissionDeniedError):
        hub._memory.get(entry.memory_id, actor=MemoryActor.agent("w2"))


def test_generic_shared_record_stays_global_but_namespace_bound_is_restricted(hub):
    """Unbound SHARED = the existing global scope. Bound entries need membership."""
    generic = hub._memory.remember(
        agent_id="w9", content="global note", actor=OP, scope="shared", key="g"
    ).record
    assert hub._memory.get(generic.id, actor=MemoryActor.agent("anyone")).content == "global note"
    hub.create_namespace("team", owner_agent_id="sup", members=["w1"])
    bound = hub.publish("team", writer_agent_id="w1", content="team only", key="t")
    with pytest.raises(PermissionDeniedError):
        hub._memory.get(bound.memory_id, actor=MemoryActor.agent("anyone"))


# ------------------------------------------------------------ roles and membership


def test_reader_can_read_but_not_publish(hub):
    hub.create_namespace("ns", owner_agent_id="sup", readers=["r1"])
    with pytest.raises(PermissionDeniedError) as exc:
        hub.publish("ns", writer_agent_id="r1", content="nope")
    assert exc.value.details["reason"] == "insufficient_role"
    assert hub.read("ns", reader_agent_id="r1") == []


def test_writer_cannot_manage_members_or_delete_others_entries(hub):
    hub.create_namespace("ns", owner_agent_id="sup", members=["w1", "w2"])
    entry = hub.publish("ns", writer_agent_id="w1", content="w1 says", key="k")
    with pytest.raises(PermissionDeniedError):
        hub.set_member("ns", agent_id="w2", role="admin", actor_agent_id="w1")
    with pytest.raises(PermissionDeniedError):
        hub.delete("ns", memory_id=entry.memory_id, actor_agent_id="w2")


def test_author_can_delete_own_entry_and_admin_can_delete_any(hub):
    hub.create_namespace("ns", owner_agent_id="sup", members=["w1", "w2"])
    mine = hub.publish("ns", writer_agent_id="w1", content="mine")
    hub.delete("ns", memory_id=mine.memory_id, actor_agent_id="w1")
    theirs = hub.publish("ns", writer_agent_id="w2", content="theirs")
    hub.delete("ns", memory_id=theirs.memory_id, actor_agent_id="sup")
    assert hub.read("ns", reader_agent_id="sup") == []


def test_removed_member_loses_read_immediately(hub):
    hub.create_namespace("ns", owner_agent_id="sup", members=["w1", "w2"])
    hub.publish("ns", writer_agent_id="w1", content="x", key="k")
    hub.remove_member("ns", agent_id="w2", actor_agent_id="sup")
    with pytest.raises(PermissionDeniedError):
        hub.read("ns", reader_agent_id="w2")


def test_owner_cannot_be_removed_or_demoted(hub):
    hub.create_namespace("ns", owner_agent_id="sup")
    with pytest.raises(ValidationError):
        hub.remove_member("ns", agent_id="sup", actor_agent_id="sup")
    with pytest.raises(ValidationError):
        hub.set_member("ns", agent_id="sup", role="reader", actor_agent_id="sup")


def test_denials_are_audited(hub, db):
    hub.create_namespace("ns", owner_agent_id="sup")
    with pytest.raises(PermissionDeniedError):
        hub.read("ns", reader_agent_id="intruder")
    assert "shared_memory.access_denied" in _event_types(db)


def test_agent_cannot_write_shared_record_directly_through_memory(hub):
    hub.create_namespace("ns", owner_agent_id="sup", members=["w1"])
    entry = hub.publish("ns", writer_agent_id="w1", content="x", key="k")
    with pytest.raises(PermissionDeniedError):
        hub._memory.update(
            entry.memory_id,
            expected_version=entry.version,
            actor=MemoryActor.agent("w1"),
            content="tampered",
        )


# ------------------------------------------------------------ versioning and CAS


def test_publish_to_existing_key_bumps_version_and_keeps_one_active_entry(hub, db):
    hub.create_namespace("ns", owner_agent_id="sup", members=["w1", "w2"])
    first = hub.publish("ns", writer_agent_id="w1", content="v1", key="rate")
    second = hub.publish("ns", writer_agent_id="w2", content="v2", key="rate")
    assert second.memory_id == first.memory_id
    assert second.version == first.version + 1
    rows = db.query_all("SELECT 1 FROM shared_memory_entries WHERE namespace='ns' AND key='rate'")
    assert len(rows) == 1
    assert [e.content for e in hub.read("ns", reader_agent_id="w1")] == ["v2"]


def test_stale_expected_version_is_rejected(hub):
    hub.create_namespace("ns", owner_agent_id="sup", members=["w1", "w2"])
    first = hub.publish("ns", writer_agent_id="w1", content="v1", key="k")
    hub.publish("ns", writer_agent_id="w2", content="v2", key="k", expected_version=first.version)
    with pytest.raises(ConflictError):
        hub.publish(
            "ns", writer_agent_id="w1", content="stale", key="k", expected_version=first.version
        )
    assert [e.content for e in hub.read("ns", reader_agent_id="w1")] == ["v2"]


def test_on_conflict_error_refuses_overwrite(hub):
    hub.create_namespace("ns", owner_agent_id="sup", members=["w1", "w2"])
    hub.publish("ns", writer_agent_id="w1", content="v1", key="k")
    with pytest.raises(ConflictError):
        hub.publish("ns", writer_agent_id="w2", content="v2", key="k", on_conflict="error")


def test_expected_version_for_missing_key_is_a_conflict(hub):
    hub.create_namespace("ns", owner_agent_id="sup", members=["w1"])
    with pytest.raises(ConflictError):
        hub.publish("ns", writer_agent_id="w1", content="x", key="new", expected_version=3)


def test_conflict_and_denial_events_survive_the_error(hub, db):
    hub.create_namespace("ns", owner_agent_id="sup", members=["w1", "w2"])
    first = hub.publish("ns", writer_agent_id="w1", content="v1", key="k")
    hub.publish("ns", writer_agent_id="w2", content="v2", key="k", expected_version=first.version)
    with pytest.raises(ConflictError):
        hub.publish(
            "ns", writer_agent_id="w1", content="stale", key="k", expected_version=first.version
        )
    types = _event_types(db)
    assert "shared_memory.conflict_resolved" in types


def test_concurrent_stale_writers_exactly_one_wins(hub):
    hub.create_namespace("ns", owner_agent_id="sup", members=["w1", "w2", "w3"])
    base = hub.publish("ns", writer_agent_id="w1", content="base", key="k")
    results: list[str] = []
    barrier = threading.Barrier(3)

    def attempt(agent: str) -> None:
        barrier.wait()
        try:
            hub.publish(
                "ns",
                writer_agent_id=agent,
                content=f"by {agent}",
                key="k",
                expected_version=base.version,
            )
            results.append("ok")
        except ConflictError:
            results.append("conflict")

    threads = [threading.Thread(target=attempt, args=(a,)) for a in ("w1", "w2", "w3")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["conflict", "conflict", "ok"]
    assert len(hub.read("ns", reader_agent_id="w1")) == 1


# ------------------------------------------------------------ artifact access


def _put(store, **kw):
    defaults = {
        "mission_id": "m1",
        "content": b"data",
        "media_type": "text/plain",
        "produced_by": "w1",
    }
    defaults.update(kw)
    return store.put(**defaults)


def test_artifact_read_requires_owner_grant_or_operator(store):
    art = _put(store)
    assert store.read(art.artifact_id, actor=MemoryActor.agent("w1")) == b"data"
    with pytest.raises(PermissionDeniedError):
        store.read(art.artifact_id, actor=MemoryActor.agent("w2"))
    with pytest.raises(PermissionDeniedError):
        store.read(art.artifact_id, actor=MemoryActor.agent(""))
    with pytest.raises(PermissionDeniedError):
        store.read(art.artifact_id, actor=MemoryActor(agent_id=None))
    assert store.read(art.artifact_id, actor=OP) == b"data"


def test_grant_shares_read_and_revoke_removes_it(store):
    art = _put(store)
    store.grant(art.artifact_id, agent_id="w2", actor=MemoryActor.agent("w1"))
    assert store.read(art.artifact_id, actor=MemoryActor.agent("w2")) == b"data"
    assert store.revoke(art.artifact_id, agent_id="w2", actor=MemoryActor.agent("w1")) is True
    with pytest.raises(PermissionDeniedError):
        store.read(art.artifact_id, actor=MemoryActor.agent("w2"))


def test_only_owner_or_operator_may_grant_or_delete(store):
    art = _put(store)
    store.grant(art.artifact_id, agent_id="w2", actor=MemoryActor.agent("w1"))
    with pytest.raises(PermissionDeniedError):
        store.grant(art.artifact_id, agent_id="w3", actor=MemoryActor.agent("w2"))
    with pytest.raises(PermissionDeniedError):
        store.delete(art.artifact_id, actor=MemoryActor.agent("w2"))
    store.grant(art.artifact_id, agent_id="w4", actor=OP)


def test_search_and_list_return_only_readable_artifacts(store):
    a = _put(store, content=b"a", produced_by="w1", task_id="t1")
    _put(store, content=b"b", produced_by="w2", task_id="t2")
    mine = store.search(actor=MemoryActor.agent("w1"), mission_id="m1")
    assert [r.artifact_id for r in mine] == [a.artifact_id]
    assert store.list_for_mission("m1", actor=MemoryActor.agent("w9")) == []
    assert len(store.list_for_mission("m1", actor=OP)) == 2
    assert store.search(actor=MemoryActor.agent("w1"), task_id="t2") == []


def test_artifact_denials_are_audited(store, db):
    art = _put(store)
    with pytest.raises(PermissionDeniedError):
        store.metadata(art.artifact_id, actor=MemoryActor.agent("intruder"))
    assert "artifact.access_denied" in _event_types(db)


def test_lineage_requires_readable_parents(store):
    parent = _put(store, content=b"p", produced_by="w1")
    with pytest.raises(PermissionDeniedError):
        _put(store, content=b"c", produced_by="w2", parent_ids=[parent.artifact_id])
    store.grant(parent.artifact_id, agent_id="w2", actor=MemoryActor.agent("w1"))
    child = _put(store, content=b"c", produced_by="w2", parent_ids=[parent.artifact_id])
    assert [p.artifact_id for p in store.parents(child.artifact_id, actor=OP)] == [
        parent.artifact_id
    ]


# ------------------------------------------------------------ integrity and versions


def test_versions_increment_per_name_and_stay_immutable(store):
    v1 = _put(store, name="report", content=b"one")
    v2 = _put(store, name="report", content=b"two")
    assert (v1.version, v2.version) == (1, 2)
    assert store.read(v1.artifact_id, actor=OP) == b"one"


def test_corrupted_bytes_fail_streaming_read_and_verify(store):
    art = _put(store, content=b"original bytes")
    path = store._backend._path_for(art.sha256)
    path.write_bytes(b"replaced bytes")
    with pytest.raises(ArtifactIntegrityError):
        store.read(art.artifact_id, actor=OP)
    with pytest.raises(ArtifactIntegrityError):
        store.verify(art.artifact_id, actor=OP)


def test_streaming_read_yields_chunks_and_matches_content(store):
    payload = b"x" * 200_000
    art = _put(store, content=payload, media_type="application/json")
    chunks = list(store.stream(art.artifact_id, actor=OP, chunk_bytes=32_768))
    assert len(chunks) > 1
    assert b"".join(chunks) == payload


def test_size_limit_is_configurable_but_bounded(db, events):
    small = ArtifactStore(db, tempfile.mkdtemp(), max_bytes=8, events=events)
    with pytest.raises(ValidationError):
        small.put(mission_id="m", content=b"0123456789", media_type="text/plain", produced_by="w1")
    with pytest.raises(ValidationError):
        ArtifactStore(db, tempfile.mkdtemp(), max_bytes=10**9)


def test_expiry_must_be_future_and_timezoned(store):
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    with pytest.raises(ValidationError):
        _put(store, expires_at=past)
    with pytest.raises(ValidationError):
        _put(store, expires_at="2099-01-01T00:00:00")


# ------------------------------------------------------------ retention and cleanup


def test_pinned_artifact_cannot_be_deleted_and_survives_purge(store):
    art = _put(store, content=b"keep me")
    store.pin(
        art.artifact_id, holder_kind="task_result", holder_id="t1", actor=MemoryActor.agent("w1")
    )
    with pytest.raises(ConflictError):
        store.delete(art.artifact_id, actor=MemoryActor.agent("w1"))
    assert store.purge()["rows_removed"] == 0
    assert store.read(art.artifact_id, actor=OP) == b"keep me"


def test_delete_then_purge_removes_row_and_blob(store):
    art = _put(store, content=b"transient")
    store.delete(art.artifact_id, actor=MemoryActor.agent("w1"))
    with pytest.raises(NotFoundError):
        store.read(art.artifact_id, actor=MemoryActor.agent("w1"))
    report = store.purge()
    assert report == {"rows_removed": 1, "blobs_removed": 1}
    with pytest.raises(NotFoundError):
        store.metadata(art.artifact_id, actor=OP)


def test_parent_with_child_is_not_purged(store):
    parent = _put(store, content=b"parent")
    store.grant(parent.artifact_id, agent_id="w2", actor=MemoryActor.agent("w1"))
    _put(store, content=b"child", produced_by="w2", parent_ids=[parent.artifact_id])
    with pytest.raises(ConflictError):
        store.delete(parent.artifact_id, actor=MemoryActor.agent("w1"))


def test_shared_blob_is_kept_while_any_row_uses_it(store):
    a = _put(store, content=b"same", mission_id="m1")
    b = _put(store, content=b"same", mission_id="m2")
    store.delete(a.artifact_id, actor=MemoryActor.agent("w1"))
    assert store.purge() == {"rows_removed": 1, "blobs_removed": 0}
    assert store.read(b.artifact_id, actor=OP) == b"same"


def test_expire_due_soft_deletes_unpinned_only(store):
    soon = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    doomed = _put(store, content=b"expires", expires_at=soon)
    pinned = _put(store, content=b"pinned", expires_at=soon)
    store.pin(pinned.artifact_id, holder_kind="checkpoint", holder_id="c1", actor=OP)
    later = datetime.now(UTC) + timedelta(hours=1)
    assert store.expire_due(now=later) == 1
    with pytest.raises(NotFoundError):
        store.read(doomed.artifact_id, actor=MemoryActor.agent("w1"))
    assert store.read(pinned.artifact_id, actor=OP) == b"pinned"


def test_orphan_blobs_are_collected_without_touching_referenced_ones(store):
    kept = _put(store, content=b"kept")
    stray = store._backend._path_for("ab" + "0" * 62)
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_bytes(b"orphan")
    assert store.collect_orphan_blobs() == 1
    assert store.read(kept.artifact_id, actor=OP) == b"kept"


def test_backend_name_is_reported_as_local(store):
    assert store.backend_name == "local"
