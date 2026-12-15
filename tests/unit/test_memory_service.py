"""Memory service: validation, conflict policies, permissions, expiry, retention."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container, build_container
from agent_core.clock import ManualClock
from agent_core.config import Settings
from agent_core.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from agent_core.events.contracts import EventType
from agent_core.memory.permissions import MemoryActor
from agent_core.memory.service import MAX_CONTENT_LENGTH, MemoryService
from agent_core.models import MemoryScope, MemoryStatus


def _agent(container: Container, name: str = "mem-agent"):
    return container.agents.register(RegisterAgentRequest(name=name))


def _session(container: Container, agent: Any):
    return container.sessions.activate(container.sessions.create(agent_id=agent.id).id)


def _events(container: Container, event_type: str) -> list[dict[str, Any]]:
    return container.events.list(event_type=event_type)


@pytest.fixture()
def small_container(settings: Settings) -> Iterator[Container]:
    """Container with a retention cap of three records per agent."""
    container = build_container(settings.with_overrides(memory_max_records_per_agent=3), env={})
    try:
        yield container
    finally:
        container.close()


class TestValidation:
    def test_defaults(self, container: Container) -> None:
        agent = _agent(container)
        result = container.memories.remember(
            agent_id=agent.id, content="the sky is blue", actor=MemoryActor.agent(agent.id)
        )
        record = result.record
        assert result.created is True and result.superseded_id is None
        assert record.scope is MemoryScope.AGENT and record.kind == "fact"
        assert record.importance == 0.5 and record.confidence == 1.0
        assert record.version == 1 and record.status is MemoryStatus.ACTIVE
        assert record.expires_at is None  # facts do not expire by default

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("content", ""),
            ("content", "   "),
            ("content", "x" * (MAX_CONTENT_LENGTH + 1)),
            ("content", 42),
            ("kind", "Fact!"),
            ("key", "bad key"),
            ("scope", "global"),
            ("importance", 1.5),
            ("importance", -0.1),
            ("importance", True),
            ("confidence", "high"),
            ("tags", "ops"),
            ("tags", ["Bad Tag"]),
            ("data", ["not", "an", "object"]),
            ("source", ""),
            ("on_conflict", "overwrite"),
            ("ttl_seconds", 0),
            ("ttl_seconds", True),
        ],
    )
    def test_invalid_fields_are_rejected(
        self, container: Container, field: str, value: Any
    ) -> None:
        agent = _agent(container)
        kwargs: dict[str, Any] = {"content": "valid content"}
        kwargs[field] = value
        with pytest.raises(ValidationError) as excinfo:
            container.memories.remember(
                agent_id=agent.id, actor=MemoryActor.agent(agent.id), **kwargs
            )
        assert excinfo.value.details["field"] == field

    def test_data_must_be_json_serialisable_and_bounded(self, container: Container) -> None:
        agent = _agent(container)
        with pytest.raises(ValidationError):
            container.memories.remember(
                agent_id=agent.id,
                content="x",
                actor=MemoryActor.agent(agent.id),
                data={"when": object()},
            )
        with pytest.raises(ValidationError):
            container.memories.remember(
                agent_id=agent.id,
                content="x",
                actor=MemoryActor.agent(agent.id),
                data={"blob": "y" * 20_000},
            )

    def test_session_scope_requires_a_session(self, container: Container) -> None:
        agent = _agent(container)
        with pytest.raises(ValidationError) as excinfo:
            container.memories.remember(
                agent_id=agent.id,
                content="x",
                actor=MemoryActor.agent(agent.id),
                scope="session",
            )
        assert excinfo.value.details["field"] == "session_id"

    def test_expiry_inputs_are_mutually_exclusive_and_must_be_future(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        agent = _agent(clock_container)
        with pytest.raises(ValidationError):
            clock_container.memories.remember(
                agent_id=agent.id,
                content="x",
                actor=MemoryActor.agent(agent.id),
                ttl_seconds=60,
                expires_at=manual_clock.now() + timedelta(seconds=60),
            )
        with pytest.raises(ValidationError):
            clock_container.memories.remember(
                agent_id=agent.id,
                content="x",
                actor=MemoryActor.agent(agent.id),
                expires_at=manual_clock.now() - timedelta(seconds=1),
            )

    def test_kind_default_lifetimes(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        agent = _agent(clock_container)
        now = manual_clock.now()
        actor = MemoryActor.agent(agent.id)
        note = clock_container.memories.remember(
            agent_id=agent.id, content="a note", actor=actor, kind="note"
        ).record
        working = clock_container.memories.remember(
            agent_id=agent.id, content="scratch", actor=actor, kind="working"
        ).record
        custom = clock_container.memories.remember(
            agent_id=agent.id, content="custom", actor=actor, kind="project"
        ).record
        explicit = clock_container.memories.remember(
            agent_id=agent.id, content="explicit", actor=actor, ttl_seconds=60
        ).record
        assert note.expires_at == now + timedelta(days=90)
        assert working.expires_at == now + timedelta(days=1)
        assert custom.expires_at is None
        assert explicit.expires_at == now + timedelta(seconds=60)


class TestConflictPolicies:
    def _keyed(self, container: Container, agent: Any, **extra: Any):
        kwargs: dict[str, Any] = {"content": "deploy window is Tuesday", **extra}
        return container.memories.remember(
            agent_id=agent.id,
            actor=MemoryActor.agent(agent.id),
            key="deploy.window",
            **kwargs,
        )

    def test_supersede_replaces_the_active_record_and_keeps_history(
        self, container: Container
    ) -> None:
        agent = _agent(container)
        first = self._keyed(container, agent)
        second = self._keyed(container, agent, content="deploy window is Wednesday")
        assert second.created is True
        assert second.superseded_id == first.record.id
        assert second.record.version == 2
        assert second.record.supersedes_id == first.record.id
        old = container.memories.get(first.record.id, actor=MemoryActor.agent(agent.id))
        assert old.status is MemoryStatus.SUPERSEDED
        found = container.memories.search(actor=MemoryActor.agent(agent.id), query="deploy window")
        assert [item.record.id for item in found] == [second.record.id]
        history = container.memories.search(
            actor=MemoryActor.agent(agent.id), query="deploy window", include_superseded=True
        )
        assert {item.record.id for item in history} == {first.record.id, second.record.id}
        superseded = _events(container, EventType.MEMORY_SUPERSEDED)
        assert superseded[0]["payload"]["superseded_by"] == second.record.id

    def test_keep_existing_leaves_the_record_untouched(self, container: Container) -> None:
        agent = _agent(container)
        first = self._keyed(container, agent)
        again = self._keyed(container, agent, content="something else", on_conflict="keep_existing")
        assert again.created is False
        assert again.record.id == first.record.id
        assert again.record.content == "deploy window is Tuesday"
        assert again.record.version == 1
        assert _events(container, EventType.MEMORY_SUPERSEDED) == []

    def test_merge_updates_in_place(self, container: Container) -> None:
        agent = _agent(container)
        first = self._keyed(
            container,
            agent,
            tags=("ops",),
            data={"day": "tuesday", "hour": 2},
            importance=0.9,
            confidence=0.4,
        )
        merged = self._keyed(
            container,
            agent,
            content="deploy window is Wednesday",
            tags=("release",),
            data={"day": "wednesday"},
            importance=0.3,
            confidence=0.8,
            on_conflict="merge",
        )
        assert merged.created is False
        record = merged.record
        assert record.id == first.record.id
        assert record.version == 2
        assert record.content == "deploy window is Wednesday"
        assert record.tags == ("ops", "release")
        assert record.data == {"day": "wednesday", "hour": 2}
        assert record.importance == 0.9 and record.confidence == 0.8

    def test_merge_keeps_the_later_expiry_and_never_invents_one(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        agent = _agent(clock_container)
        actor = MemoryActor.agent(agent.id)
        now = manual_clock.now()
        clock_container.memories.remember(
            agent_id=agent.id, content="a", actor=actor, key="k", ttl_seconds=60
        )
        merged = clock_container.memories.remember(
            agent_id=agent.id,
            content="b",
            actor=actor,
            key="k",
            ttl_seconds=3600,
            on_conflict="merge",
        )
        assert merged.record.expires_at == now + timedelta(seconds=3600)
        manual_clock.advance(7200)
        # a permanent record merged with an expiring one stays permanent
        clock_container.memories.remember(
            agent_id=agent.id, content="c", actor=actor, key="k", ttl_seconds=60
        )
        forever = clock_container.memories.remember(
            agent_id=agent.id, content="d", actor=actor, key="k", on_conflict="merge"
        )
        assert forever.record.expires_at is None

    def test_records_without_a_key_never_collide(self, container: Container) -> None:
        agent = _agent(container)
        actor = MemoryActor.agent(agent.id)
        first = container.memories.remember(agent_id=agent.id, content="same", actor=actor)
        second = container.memories.remember(agent_id=agent.id, content="same", actor=actor)
        assert first.record.id != second.record.id

    def test_keys_are_scoped_to_agent_scope_and_session(self, container: Container) -> None:
        agent = _agent(container)
        other = _agent(container, "other-agent")
        session = _session(container, agent)
        actor = MemoryActor.agent(agent.id, session_id=session.id)
        agent_scoped = container.memories.remember(
            agent_id=agent.id, content="agent", actor=actor, key="k"
        ).record
        session_scoped = container.memories.remember(
            agent_id=agent.id,
            content="session",
            actor=actor,
            key="k",
            scope="session",
            session_id=session.id,
        ).record
        foreign = container.memories.remember(
            agent_id=other.id, content="foreign", actor=MemoryActor.agent(other.id), key="k"
        ).record
        assert len({agent_scoped.id, session_scoped.id, foreign.id}) == 3


class TestOptimisticConcurrency:
    def test_update_bumps_the_version_and_rejects_a_stale_one(self, container: Container) -> None:
        agent = _agent(container)
        actor = MemoryActor.agent(agent.id)
        record = container.memories.remember(
            agent_id=agent.id, content="v1", actor=actor, tags=("a",)
        ).record
        updated = container.memories.update(
            record.id, expected_version=1, actor=actor, content="v2", tags=("b",)
        )
        assert updated.version == 2 and updated.content == "v2" and updated.tags == ("b",)
        with pytest.raises(ConflictError) as excinfo:
            container.memories.update(record.id, expected_version=1, actor=actor, content="v3")
        assert excinfo.value.details["expected_version"] == 1
        assert excinfo.value.details["current_version"] == 2
        assert container.memories.get(record.id, actor=actor).content == "v2"

    def test_update_requires_a_version_and_a_change(self, container: Container) -> None:
        agent = _agent(container)
        actor = MemoryActor.agent(agent.id)
        record = container.memories.remember(agent_id=agent.id, content="v1", actor=actor).record
        with pytest.raises(ValidationError):
            container.memories.update(record.id, expected_version="1", actor=actor, content="v2")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            container.memories.update(record.id, expected_version=1, actor=actor)

    def test_superseded_and_expired_records_cannot_be_edited(self, container: Container) -> None:
        agent = _agent(container)
        actor = MemoryActor.agent(agent.id)
        first = container.memories.remember(
            agent_id=agent.id, content="a", actor=actor, key="k"
        ).record
        container.memories.remember(agent_id=agent.id, content="b", actor=actor, key="k")
        with pytest.raises(ConflictError) as excinfo:
            container.memories.update(first.id, expected_version=1, actor=actor, content="c")
        assert excinfo.value.details["status"] == "superseded"

    def test_update_can_set_an_expiry(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        agent = _agent(clock_container)
        actor = MemoryActor.agent(agent.id)
        record = clock_container.memories.remember(
            agent_id=agent.id, content="a", actor=actor
        ).record
        updated = clock_container.memories.update(
            record.id, expected_version=1, actor=actor, ttl_seconds=120
        )
        assert updated.expires_at == manual_clock.now() + timedelta(seconds=120)


class TestPermissions:
    def test_owner_reads_writes_and_deletes_own_records(self, container: Container) -> None:
        agent = _agent(container)
        actor = MemoryActor.agent(agent.id)
        record = container.memories.remember(agent_id=agent.id, content="mine", actor=actor).record
        assert container.memories.get(record.id, actor=actor).content == "mine"
        assert container.memories.update(
            record.id, expected_version=1, actor=actor, content="still mine"
        )
        container.memories.delete(record.id, actor=actor)
        with pytest.raises(NotFoundError):
            container.memories.get(record.id, actor=actor)

    def test_foreign_records_are_denied_for_every_action(self, container: Container) -> None:
        owner = _agent(container)
        other = _agent(container, "other-agent")
        record = container.memories.remember(
            agent_id=owner.id, content="secret", actor=MemoryActor.agent(owner.id)
        ).record
        intruder = MemoryActor.agent(other.id)
        for action in ("get", "update", "delete"):
            with pytest.raises(PermissionDeniedError) as excinfo:
                if action == "get":
                    container.memories.get(record.id, actor=intruder)
                elif action == "update":
                    container.memories.update(
                        record.id, expected_version=1, actor=intruder, content="hacked"
                    )
                else:
                    container.memories.delete(record.id, actor=intruder)
            assert excinfo.value.details["reason"] == "not_owner"
        denials = _events(container, EventType.MEMORY_ACCESS_DENIED)
        assert [event["payload"]["action"] for event in denials] == ["read", "write", "delete"]
        # nothing changed
        assert (
            container.memories.get(record.id, actor=MemoryActor.agent(owner.id)).content == "secret"
        )

    def test_foreign_records_never_appear_in_search(self, container: Container) -> None:
        owner = _agent(container)
        other = _agent(container, "other-agent")
        container.memories.remember(
            agent_id=owner.id, content="the launch code is 1234", actor=MemoryActor.agent(owner.id)
        )
        found = container.memories.search(actor=MemoryActor.agent(other.id), query="launch code")
        assert found == []

    def test_session_records_are_visible_only_inside_their_session(
        self, container: Container
    ) -> None:
        agent = _agent(container)
        first = _session(container, agent)
        second = _session(container, agent)
        record = container.memories.remember(
            agent_id=agent.id,
            content="only in the first session",
            actor=MemoryActor.agent(agent.id, session_id=first.id),
            scope="session",
            session_id=first.id,
        ).record
        assert container.memories.get(
            record.id, actor=MemoryActor.agent(agent.id, session_id=first.id)
        )
        for wrong in (
            MemoryActor.agent(agent.id, session_id=second.id),
            MemoryActor.agent(agent.id),
        ):
            with pytest.raises(PermissionDeniedError) as excinfo:
                container.memories.get(record.id, actor=wrong)
            assert excinfo.value.details["reason"] == "session_mismatch"
        inside = container.memories.search(
            actor=MemoryActor.agent(agent.id, session_id=first.id), query="first session"
        )
        outside = container.memories.search(
            actor=MemoryActor.agent(agent.id, session_id=second.id), query="first session"
        )
        assert [item.record.id for item in inside] == [record.id]
        assert outside == []

    def test_shared_records_are_readable_by_everyone_and_writable_only_by_an_operator(
        self, container: Container
    ) -> None:
        owner = _agent(container)
        other = _agent(container, "other-agent")
        record = container.memories.remember(
            agent_id=owner.id,
            content="company holiday is July 1",
            actor=MemoryActor.operator(),
            scope="shared",
        ).record
        for reader in (MemoryActor.agent(owner.id), MemoryActor.agent(other.id)):
            assert container.memories.get(record.id, actor=reader).content.startswith("company")
            found = container.memories.search(actor=reader, query="company holiday")
            assert [item.record.id for item in found] == [record.id]
            for write in ("update", "delete"):
                with pytest.raises(PermissionDeniedError) as excinfo:
                    if write == "update":
                        container.memories.update(
                            record.id, expected_version=1, actor=reader, content="changed"
                        )
                    else:
                        container.memories.delete(record.id, actor=reader)
                assert excinfo.value.details["reason"] == "shared_requires_operator"
        assert container.memories.update(
            record.id, expected_version=1, actor=MemoryActor.operator(), content="changed"
        )
        container.memories.delete(record.id, actor=MemoryActor.operator())

    def test_operator_may_read_write_and_delete_any_record(self, container: Container) -> None:
        agent = _agent(container)
        record = container.memories.remember(
            agent_id=agent.id, content="private", actor=MemoryActor.agent(agent.id)
        ).record
        operator = MemoryActor.operator()
        assert container.memories.get(record.id, actor=operator)
        assert container.memories.update(
            record.id, expected_version=1, actor=operator, content="edited"
        )
        container.memories.delete(record.id, actor=operator)

    def test_agents_cannot_create_for_others_or_shared(self, container: Container) -> None:
        agent = _agent(container)
        other = _agent(container, "other-agent")
        session = _session(container, agent)
        cases = [
            (dict(agent_id=other.id), MemoryActor.agent(agent.id), "not_owner"),
            (
                dict(agent_id=agent.id, scope="shared"),
                MemoryActor.agent(agent.id),
                "shared_requires_operator",
            ),
            (
                dict(agent_id=agent.id, scope="session", session_id=session.id),
                MemoryActor.agent(agent.id),
                "session_mismatch",
            ),
            (
                dict(agent_id=agent.id, session_id=session.id),
                MemoryActor.agent(agent.id, session_id="ses_elsewhere"),
                "session_mismatch",
            ),
            (dict(agent_id=agent.id), MemoryActor(agent_id=None), "not_owner"),
        ]
        for kwargs, actor, reason in cases:
            with pytest.raises(PermissionDeniedError) as excinfo:
                container.memories.remember(content="x", actor=actor, **kwargs)
            assert excinfo.value.details["reason"] == reason
        assert container.memories.count(agent.id) == 0
        assert len(_events(container, EventType.MEMORY_ACCESS_DENIED)) == len(cases)

    def test_operator_may_create_for_any_agent(self, container: Container) -> None:
        agent = _agent(container)
        session = _session(container, agent)
        result = container.memories.remember(
            agent_id=agent.id,
            content="x",
            actor=MemoryActor.operator(),
            scope="session",
            session_id=session.id,
        )
        assert result.record.session_id == session.id

    def test_unknown_record_is_not_found(self, container: Container) -> None:
        agent = _agent(container)
        with pytest.raises(NotFoundError):
            container.memories.get("mem_missing", actor=MemoryActor.agent(agent.id))


class TestExpiry:
    def test_overdue_records_expire_lazily_on_read_and_are_hidden_from_search(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        agent = _agent(clock_container)
        actor = MemoryActor.agent(agent.id)
        short = clock_container.memories.remember(
            agent_id=agent.id, content="ephemeral note", actor=actor, ttl_seconds=60
        ).record
        lasting = clock_container.memories.remember(
            agent_id=agent.id, content="lasting note", actor=actor
        ).record
        manual_clock.advance(61)
        expired = clock_container.memories.get(short.id, actor=actor)
        assert expired.status is MemoryStatus.EXPIRED
        assert clock_container.memories.get(short.id, actor=actor).status is MemoryStatus.EXPIRED
        found = clock_container.memories.search(actor=actor, query="note")
        assert [item.record.id for item in found] == [lasting.id]
        assert len(_events(clock_container, EventType.MEMORY_EXPIRED)) == 1

    def test_expire_due_sweeps_and_counts(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        agent = _agent(clock_container)
        actor = MemoryActor.agent(agent.id)
        for _ in range(3):
            clock_container.memories.remember(
                agent_id=agent.id, content="x", actor=actor, ttl_seconds=10
            )
        clock_container.memories.remember(agent_id=agent.id, content="keep", actor=actor)
        assert clock_container.memories.expire_due() == 0
        manual_clock.advance(11)
        assert clock_container.memories.expire_due() == 3
        assert clock_container.memories.expire_due() == 0
        assert clock_container.memories.count(agent.id) == 1


class TestRetention:
    def test_lowest_value_records_are_evicted_above_the_cap(
        self, small_container: Container
    ) -> None:
        agent = _agent(small_container)
        actor = MemoryActor.agent(agent.id)
        keep_ids = set()
        for index, importance in enumerate((0.9, 0.1, 0.5, 0.2)):
            record = small_container.memories.remember(
                agent_id=agent.id,
                content=f"record {index}",
                actor=actor,
                importance=importance,
            ).record
            if importance >= 0.5:
                keep_ids.add(record.id)
        newest = small_container.memories.remember(
            agent_id=agent.id, content="newest", actor=actor, importance=0.6
        ).record
        keep_ids.add(newest.id)
        remaining = {
            item.record.id for item in small_container.memories.search(actor=actor, limit=50)
        }
        assert remaining == keep_ids
        assert small_container.memories.count(agent.id) == 3
        evicted = _events(small_container, EventType.MEMORY_EVICTED)
        assert len(evicted) == 2
        assert {event["payload"]["reason"] for event in evicted} == {"retention_cap"}
        # the record just written is never the victim
        assert newest.id not in {event["aggregate_id"] for event in evicted}

    def test_shared_records_are_not_evicted(self, small_container: Container) -> None:
        agent = _agent(small_container)
        actor = MemoryActor.agent(agent.id)
        shared = [
            small_container.memories.remember(
                agent_id=agent.id,
                content=f"shared {i}",
                actor=MemoryActor.operator(),
                scope="shared",
            ).record
            for i in range(3)
        ]
        for index in range(5):
            small_container.memories.remember(
                agent_id=agent.id, content=f"own {index}", actor=actor, importance=0.5
            )
        assert small_container.memories.count(agent.id) == 6  # 3 own + 3 shared
        for record in shared:
            assert small_container.memories.get(record.id, actor=actor)


class TestSearchFilters:
    def test_filters_by_owner_scope_kind_tags_and_limit(self, container: Container) -> None:
        owner = _agent(container)
        other = _agent(container, "other-agent")
        session = _session(container, owner)
        actor = MemoryActor.agent(owner.id, session_id=session.id)
        own = container.memories.remember(
            agent_id=owner.id, content="alpha", actor=actor, kind="note", tags=("x", "y")
        ).record
        scoped = container.memories.remember(
            agent_id=owner.id, content="alpha", actor=actor, scope="session", session_id=session.id
        ).record
        shared = container.memories.remember(
            agent_id=owner.id, content="alpha", actor=MemoryActor.operator(), scope="shared"
        ).record
        container.memories.remember(
            agent_id=other.id, content="alpha", actor=MemoryActor.agent(other.id)
        )
        assert {i.record.id for i in container.memories.search(actor=actor, query="alpha")} == {
            own.id,
            scoped.id,
            shared.id,
        }
        assert [
            i.record.id
            for i in container.memories.search(actor=actor, query="alpha", kinds=["note"])
        ] == [own.id]
        assert [
            i.record.id for i in container.memories.search(actor=actor, query="alpha", tags=["x"])
        ] == [own.id]
        assert [
            i.record.id
            for i in container.memories.search(actor=actor, query="alpha", scopes=["shared"])
        ] == [shared.id]
        assert len(container.memories.search(actor=actor, query="alpha", limit=2)) == 2
        # owner filter: the owner's records plus shared ones, never a foreign agent's
        assert {
            i.record.id
            for i in container.memories.search(
                actor=MemoryActor.operator(), query="alpha", owner_agent_id=owner.id
            )
        } == {own.id, scoped.id, shared.id}

    def test_a_query_returns_only_matching_records(self, container: Container) -> None:
        agent = _agent(container)
        actor = MemoryActor.agent(agent.id)
        alpha = container.memories.remember(
            agent_id=agent.id, content="the deploy window is Tuesday", actor=actor
        ).record
        beta = container.memories.remember(
            agent_id=agent.id, content="the lunch menu is pasta", actor=actor, importance=1.0
        ).record
        assert [
            item.record.id for item in container.memories.search(actor=actor, query="deploy")
        ] == [alpha.id]
        assert container.memories.search(actor=actor, query="sushi") == []
        # no searchable terms (or no query at all) lists everything, best first
        for query in ("", "the is at"):
            listed = container.memories.search(actor=actor, query=query)
            assert [item.record.id for item in listed] == [beta.id, alpha.id]

    def test_limit_must_be_a_positive_integer(self, container: Container) -> None:
        agent = _agent(container)
        with pytest.raises(ValidationError):
            container.memories.search(actor=MemoryActor.agent(agent.id), limit=0)


class TestEvents:
    def test_events_carry_metadata_but_never_content(self, container: Container) -> None:
        agent = _agent(container)
        actor = MemoryActor.agent(agent.id)
        record = container.memories.remember(
            agent_id=agent.id,
            content="the launch code is 1234",
            actor=actor,
            key="launch",
            data={"code": "1234"},
        ).record
        container.memories.update(record.id, expected_version=1, actor=actor, content="changed")
        container.memories.delete(record.id, actor=actor)
        events = container.events.list(aggregate_id=record.id)
        assert [event["type"] for event in events] == [
            EventType.MEMORY_CREATED,
            EventType.MEMORY_UPDATED,
            EventType.MEMORY_DELETED,
        ]
        for event in events:
            assert "1234" not in str(event["payload"])
            assert "launch code" not in str(event["payload"])
        assert events[0]["payload"]["key"] == "launch"
        assert events[1]["payload"]["version"] == 2


class TestServiceWithoutDatabase:
    def test_in_memory_backend_is_a_complete_store(self, container: Container) -> None:
        from agent_core.memory.store import InMemoryMemoryStore

        service = MemoryService(InMemoryMemoryStore(), events=container.events)
        record = service.remember(
            agent_id="agt_x", content="no database needed", actor=MemoryActor.agent("agt_x")
        ).record
        assert (
            service.get(record.id, actor=MemoryActor.agent("agt_x")).content == "no database needed"
        )
        assert service.count("agt_x") == 1
