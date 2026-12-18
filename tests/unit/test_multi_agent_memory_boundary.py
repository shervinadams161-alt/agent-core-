"""Namespace membership is enforced at the MemoryService boundary (offline)."""

from __future__ import annotations

import os
import tempfile

import pytest

from agent_core.errors import PermissionDeniedError
from agent_core.events.bus import EventBus
from agent_core.memory.permissions import MemoryActor
from agent_core.memory.service import MemoryService
from agent_core.memory.store import InMemoryMemoryStore
from agent_core.multi_agent.shared_memory import SharedMemoryHub, namespace_read_gate
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations
from agent_core.persistence.repositories import SqliteEventRepository


@pytest.fixture
def db():
    database = SqliteDatabase(os.path.join(tempfile.mkdtemp(), "boundary.db"))
    apply_migrations(database)
    yield database


@pytest.fixture
def world(db):
    memory = MemoryService(
        InMemoryMemoryStore(),
        events=EventBus(SqliteEventRepository(db)),
        shared_read_gate=namespace_read_gate(db),
    )
    hub = SharedMemoryHub(db, memory)
    hub.create_namespace("research", owner_agent_id="sup", members=["w1"])
    entry = hub.publish("research", writer_agent_id="w1", content="secret rate", key="rate")
    return memory, entry.memory_id


def test_non_member_cannot_get_a_namespaced_shared_record_by_id(world):
    memory, memory_id = world
    with pytest.raises(PermissionDeniedError) as exc:
        memory.get(memory_id, actor=MemoryActor.agent("outsider"))
    assert exc.value.details["reason"] == "not_namespace_member"


def test_member_can_get_the_namespaced_shared_record(world):
    memory, memory_id = world
    record = memory.get(memory_id, actor=MemoryActor.agent("w1"))
    assert record.content == "secret rate"


def test_non_member_search_does_not_return_namespaced_records(world):
    memory, _ = world
    found = memory.search(actor=MemoryActor.agent("outsider"), query="secret")
    assert found == []
    members = memory.search(actor=MemoryActor.agent("w1"), query="secret")
    assert [item.record.content for item in members] == ["secret rate"]


def test_unbound_shared_records_stay_readable_by_any_agent(db):
    """Generic SHARED records (not published through a namespace) keep the old rule."""
    memory = MemoryService(
        InMemoryMemoryStore(),
        events=EventBus(SqliteEventRepository(db)),
        shared_read_gate=namespace_read_gate(db),
    )
    result = memory.remember(
        agent_id="anyone",
        content="public fact",
        actor=MemoryActor.operator(),
        kind="fact",
        scope="shared",
        key="pub",
    )
    record = memory.get(result.record.id, actor=MemoryActor.agent("someone-else"))
    assert record.content == "public fact"


def test_gate_is_optional_so_existing_callers_are_unchanged(db):
    memory = MemoryService(InMemoryMemoryStore(), events=EventBus(SqliteEventRepository(db)))
    hub = SharedMemoryHub(db, memory)
    hub.create_namespace("ns", owner_agent_id="sup", members=["w1"])
    entry = hub.publish("ns", writer_agent_id="w1", content="x", key="k")
    # Without the injected gate the service keeps its previous behaviour.
    assert memory.get(entry.memory_id, actor=MemoryActor.agent("outsider")).content == "x"
