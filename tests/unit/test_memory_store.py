"""Memory store contract tests — the same suite runs against both backends."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from agent_core.errors import ConflictError
from agent_core.memory.store import InMemoryMemoryStore, MemoryStore
from agent_core.models import (
    Agent,
    AgentStatus,
    MemoryRecord,
    MemoryScope,
    MemoryStatus,
    Session,
    SessionStatus,
)
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.memory_store import SqliteMemoryStore
from agent_core.persistence.migrations import apply_migrations
from agent_core.persistence.repositories import SqliteUnitOfWork

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _seed_owners(uow: SqliteUnitOfWork) -> None:
    """The SQLite schema enforces foreign keys, so owners must exist."""
    for agent_id in ("agt_a", "agt_b"):
        uow.agents.add(
            Agent(
                id=agent_id,
                name=agent_id,
                description="",
                version="0.1.0",
                status=AgentStatus.READY,
                capabilities=(),
                allowed_tools=frozenset(),
                max_tool_calls_per_task=10,
                created_at=NOW,
                updated_at=NOW,
            )
        )
    uow.sessions.add(
        Session(
            id="ses_1",
            agent_id="agt_a",
            status=SessionStatus.ACTIVE,
            title="",
            created_at=NOW,
            updated_at=NOW,
        )
    )


@pytest.fixture(params=["sqlite", "in_memory"])
def store(request: pytest.FixtureRequest, tmp_path: Any) -> Iterator[MemoryStore]:
    if request.param == "sqlite":
        db = SqliteDatabase(tmp_path / "memory.db")
        apply_migrations(db)
        _seed_owners(SqliteUnitOfWork(db))
        backend: MemoryStore = SqliteMemoryStore(db)
    else:
        backend = InMemoryMemoryStore()
    try:
        yield backend
    finally:
        backend.close()


def _record(store: MemoryStore, **overrides: Any) -> MemoryRecord:
    fields: dict[str, Any] = {
        "id": f"mem_{len(store.list(statuses=tuple(MemoryStatus))) + 1:03d}",
        "agent_id": "agt_a",
        "session_id": None,
        "scope": MemoryScope.AGENT,
        "kind": "fact",
        "key": None,
        "content": "content",
        "data": {},
        "tags": (),
        "importance": 0.5,
        "confidence": 1.0,
        "source": "test",
        "status": MemoryStatus.ACTIVE,
        "version": 1,
        "supersedes_id": None,
        "created_at": NOW,
        "updated_at": NOW,
        "expires_at": None,
    }
    fields.update(overrides)
    record = MemoryRecord(**fields)
    store.add(record)
    return record


class TestRoundTrip:
    def test_add_and_get_preserve_every_field(self, store: MemoryStore) -> None:
        record = _record(
            store,
            id="mem_x",
            session_id="ses_1",
            scope=MemoryScope.SESSION,
            kind="note",
            key="deploy.window",
            content="Tuesdays at 02:00 UTC",
            data={"day": "tuesday", "hour": 2, "tags": ["a", "b"]},
            tags=("ops", "release"),
            importance=0.75,
            confidence=0.25,
            source="tool:memory.remember",
            version=3,
            supersedes_id="mem_old",
            expires_at=NOW + timedelta(days=1),
        )
        loaded = store.get("mem_x")
        assert loaded == record
        assert loaded is not None
        assert loaded.to_dict()["scope"] == "session"
        assert loaded.to_dict()["expires_at"] == "2026-01-02T00:00:00Z"

    def test_get_unknown_returns_none(self, store: MemoryStore) -> None:
        assert store.get("mem_missing") is None

    def test_duplicate_id_is_a_conflict(self, store: MemoryStore) -> None:
        record = _record(store, id="mem_dup")
        with pytest.raises(ConflictError):
            store.add(record)


class TestKeys:
    def test_active_key_is_unique_per_agent_and_namespace(self, store: MemoryStore) -> None:
        _record(store, key="k")
        with pytest.raises(ConflictError):
            _record(store, key="k")

    def test_same_key_in_another_namespace_is_allowed(self, store: MemoryStore) -> None:
        _record(store, key="k")
        _record(store, key="k", scope=MemoryScope.SESSION, session_id="ses_1")
        _record(store, key="k", scope=MemoryScope.SHARED)
        _record(store, key="k", agent_id="agt_b")
        assert len(store.list()) == 4

    def test_superseded_record_frees_its_key(self, store: MemoryStore) -> None:
        first = _record(store, key="k")
        updated = _replace(first, status=MemoryStatus.SUPERSEDED)
        assert store.update(updated, expected_version=1, expected_status=MemoryStatus.ACTIVE)
        assert store.find_active_by_key(agent_id="agt_a", key_namespace="agent:", key="k") is None
        _record(store, key="k")
        found = store.find_active_by_key(agent_id="agt_a", key_namespace="agent:", key="k")
        assert found is not None and found.id != first.id


class TestCompareAndSet:
    def test_update_requires_matching_version_and_status(self, store: MemoryStore) -> None:
        record = _record(store, content="v1")
        assert not store.update(
            _replace(record, content="x"), expected_version=2, expected_status=MemoryStatus.ACTIVE
        )
        assert not store.update(
            _replace(record, content="x"),
            expected_version=1,
            expected_status=MemoryStatus.SUPERSEDED,
        )
        assert store.update(
            _replace(record, content="v2", version=2),
            expected_version=1,
            expected_status=MemoryStatus.ACTIVE,
        )
        loaded = store.get(record.id)
        assert loaded is not None and loaded.content == "v2" and loaded.version == 2

    def test_update_of_missing_record_returns_false(self, store: MemoryStore) -> None:
        record = _record(store, id="mem_gone")
        store.delete("mem_gone")
        assert not store.update(record, expected_version=1, expected_status=MemoryStatus.ACTIVE)


class TestListing:
    def test_list_filters_by_status_and_agent_in_creation_order(self, store: MemoryStore) -> None:
        _record(store, id="mem_1", agent_id="agt_a", created_at=NOW)
        _record(store, id="mem_2", agent_id="agt_b", created_at=NOW + timedelta(seconds=1))
        _record(store, id="mem_3", agent_id="agt_a", created_at=NOW + timedelta(seconds=2))
        assert [r.id for r in store.list()] == ["mem_1", "mem_2", "mem_3"]
        assert [r.id for r in store.list(agent_id="agt_a")] == ["mem_1", "mem_3"]
        assert [r.id for r in store.list(limit=2)] == ["mem_1", "mem_2"]
        assert store.list(statuses=()) == []
        assert store.count(agent_id="agt_a") == 2
        assert store.count(agent_id="agt_b", status=MemoryStatus.SUPERSEDED) == 0

    def test_include_shared_adds_other_agents_shared_records(self, store: MemoryStore) -> None:
        own = _record(store, id="mem_own", agent_id="agt_a")
        foreign = _record(
            store, id="mem_foreign", agent_id="agt_b", created_at=NOW + timedelta(seconds=1)
        )
        shared = _record(
            store,
            id="mem_shared",
            agent_id="agt_b",
            scope=MemoryScope.SHARED,
            created_at=NOW + timedelta(seconds=2),
        )
        assert [r.id for r in store.list(agent_id="agt_a")] == [own.id]
        assert [r.id for r in store.list(agent_id="agt_a", include_shared=True)] == [
            own.id,
            shared.id,
        ]
        assert [r.id for r in store.list()] == [own.id, foreign.id, shared.id]
        assert [r.id for r in store.list(include_shared=True)] == [own.id, foreign.id, shared.id]


class TestExpiryAndDelete:
    def test_expire_due_marks_only_overdue_active_records(self, store: MemoryStore) -> None:
        overdue = _record(store, id="mem_due", expires_at=NOW - timedelta(seconds=1))
        later = _record(store, id="mem_later", expires_at=NOW + timedelta(seconds=1))
        forever = _record(store, id="mem_forever")
        expired = store.expire_due(now=NOW)
        assert [r.id for r in expired] == ["mem_due"]
        assert all(r.status is MemoryStatus.EXPIRED for r in expired)
        assert store.get(overdue.id).status is MemoryStatus.EXPIRED  # type: ignore[union-attr]
        assert store.get(later.id).status is MemoryStatus.ACTIVE  # type: ignore[union-attr]
        assert store.get(forever.id).status is MemoryStatus.ACTIVE  # type: ignore[union-attr]
        assert store.expire_due(now=NOW) == []

    def test_expire_due_compares_timestamps_not_strings(self, store: MemoryStore) -> None:
        # Same second, different fractional parts: lexicographic order would
        # put the whole-second value after the fractional one.
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        _record(store, id="mem_frac", expires_at=base + timedelta(milliseconds=500))
        _record(store, id="mem_whole", expires_at=base)
        expired = store.expire_due(now=base + timedelta(milliseconds=250))
        assert [r.id for r in expired] == ["mem_whole"]

    def test_delete_reports_whether_a_row_was_removed(self, store: MemoryStore) -> None:
        _record(store, id="mem_del")
        assert store.delete("mem_del") is True
        assert store.delete("mem_del") is False
        assert store.get("mem_del") is None


def _replace(record: MemoryRecord, **changes: Any) -> MemoryRecord:
    from dataclasses import replace

    return replace(record, **changes)
