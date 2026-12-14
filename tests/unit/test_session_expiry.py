"""Session expiry: deadlines, lazy expiry on use, the worker sweep, the API."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.router import Request
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container
from agent_core.clock import ManualClock
from agent_core.errors import ConflictError, ValidationError
from agent_core.events.contracts import EventType
from agent_core.models import SessionStatus
from agent_core.sessions.service import MAX_SESSION_TTL_SECONDS


def _agent(container: Container, name: str = "sess-agent"):
    return container.agents.register(RegisterAgentRequest(name=name))


@pytest.fixture()
def server(container: Container) -> Iterator[ApiServer]:
    api = create_server(container)
    try:
        yield api
    finally:
        api.close()


def _post(
    server: ApiServer, path: str, body: dict[str, Any], headers: dict[str, str] | None = None
):
    import json

    return server.handle(
        Request(
            method="POST",
            path=path,
            headers={"authorization": "Bearer test-token", **(headers or {})},
            body=json.dumps(body).encode(),
        )
    )


class TestDeadlines:
    def test_default_is_no_expiry(self, clock_container: Container) -> None:
        session = clock_container.sessions.create(agent_id=_agent(clock_container).id)
        assert session.expires_at is None
        assert session.last_activity_at == session.created_at
        assert session.is_expired(now=clock_container.clock.now()) is False

    def test_ttl_and_absolute_deadline(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        agent = _agent(clock_container)
        now = manual_clock.now()
        relative = clock_container.sessions.create(agent_id=agent.id, ttl_seconds=3600)
        absolute = clock_container.sessions.create(
            agent_id=agent.id, expires_at=now + timedelta(minutes=5)
        )
        assert relative.expires_at == now + timedelta(seconds=3600)
        assert absolute.expires_at == now + timedelta(minutes=5)
        assert relative.to_dict()["expires_at"] == (
            now + timedelta(seconds=3600)
        ).isoformat().replace("+00:00", "Z")
        assert absolute.to_dict()["expires_at"] == (now + timedelta(minutes=5)).isoformat().replace(
            "+00:00", "Z"
        )

    def test_naive_deadline_is_treated_as_utc(self, clock_container: Container) -> None:
        agent = _agent(clock_container)
        naive = clock_container.clock.now().replace(tzinfo=None) + timedelta(hours=1)
        session = clock_container.sessions.create(agent_id=agent.id, expires_at=naive)
        assert session.expires_at is not None and session.expires_at.tzinfo is not None

    def test_invalid_deadlines_are_rejected(self, clock_container: Container) -> None:
        agent = _agent(clock_container)
        now = clock_container.clock.now()
        cases: list[dict[str, Any]] = [
            {"ttl_seconds": 0},
            {"ttl_seconds": -1},
            {"ttl_seconds": True},
            {"ttl_seconds": 1.5},
            {"ttl_seconds": MAX_SESSION_TTL_SECONDS + 1},
            {"expires_at": "tomorrow"},  # type: ignore[dict-item]
            {"expires_at": now - timedelta(seconds=1)},
            {"ttl_seconds": 60, "expires_at": now + timedelta(seconds=60)},
        ]
        for kwargs in cases:
            with pytest.raises(ValidationError):
                clock_container.sessions.create(agent_id=agent.id, **kwargs)

    def test_default_ttl_comes_from_configuration(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        sessions = clock_container.sessions
        sessions._default_ttl = 120
        session = sessions.create(agent_id=_agent(clock_container).id)
        assert session.expires_at == manual_clock.now() + timedelta(seconds=120)

    def test_expiry_survives_a_restart(self, settings: Any) -> None:
        from agent_core.bootstrap import build_container

        first = build_container(settings, env={})
        agent = _agent(first)
        session = first.sessions.create(agent_id=agent.id, ttl_seconds=3600)
        first.close()
        second = build_container(settings, env={})
        try:
            reloaded = second.sessions.get(session.id)
            assert reloaded.expires_at == session.expires_at
            assert reloaded.last_activity_at == session.last_activity_at
        finally:
            second.close()


class TestLazyExpiry:
    def test_expire_due_closes_overdue_sessions_and_emits_once(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        agent = _agent(clock_container)
        expiring = clock_container.sessions.activate(
            clock_container.sessions.create(agent_id=agent.id, ttl_seconds=60).id
        )
        lasting = clock_container.sessions.activate(
            clock_container.sessions.create(agent_id=agent.id).id
        )
        already_closed = clock_container.sessions.create(agent_id=agent.id, ttl_seconds=60)
        clock_container.sessions.transition(already_closed.id, SessionStatus.ACTIVE)
        clock_container.sessions.transition(already_closed.id, SessionStatus.CLOSED)

        assert clock_container.sessions.expire_due() == []
        manual_clock.advance(61)
        expired = clock_container.sessions.expire_due()
        assert [s.id for s in expired] == [expiring.id]
        assert expired[0].status is SessionStatus.CLOSED
        assert clock_container.sessions.expire_due() == []
        assert clock_container.sessions.get(lasting.id).status is SessionStatus.ACTIVE
        events = clock_container.events.list(event_type=EventType.SESSION_EXPIRED)
        assert [event["aggregate_id"] for event in events] == [expiring.id]
        assert events[0]["payload"]["expired_at"] == expiring.expires_at.isoformat().replace(
            "+00:00", "Z"
        )
        changes = clock_container.events.list(
            aggregate_id=expiring.id, event_type=EventType.SESSION_STATUS_CHANGED
        )
        assert [event["payload"]["to"] for event in changes] == ["active", "closed"]
        assert changes[-1]["payload"]["reason"] == "expired"
        assert changes[-1]["payload"]["actor"] == "system"

    def test_creating_a_task_in_an_expired_session_is_refused_and_closes_it(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        agent = _agent(clock_container)
        session = clock_container.sessions.activate(
            clock_container.sessions.create(agent_id=agent.id, ttl_seconds=60).id
        )
        manual_clock.advance(61)
        with pytest.raises(ConflictError) as excinfo:
            clock_container.tasks.create(
                agent_id=agent.id,
                session_id=session.id,
                title="late",
                input={"tool": "echo", "arguments": {}},
            )
        assert excinfo.value.details["reason"] == "session_expired"
        assert clock_container.sessions.get(session.id).status is SessionStatus.CLOSED
        assert len(clock_container.events.list(event_type=EventType.SESSION_EXPIRED)) == 1

    def test_task_creation_records_activity(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        agent = _agent(clock_container)
        session = clock_container.sessions.activate(
            clock_container.sessions.create(agent_id=agent.id, ttl_seconds=600).id
        )
        manual_clock.advance(300)
        task = clock_container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="t",
            input={"tool": "echo", "arguments": {}},
        )
        assert task.session_id == session.id
        assert clock_container.sessions.get(session.id).last_activity_at == manual_clock.now()

    def test_activity_does_not_extend_the_deadline(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        agent = _agent(clock_container)
        deadline = manual_clock.now() + timedelta(seconds=600)
        session = clock_container.sessions.activate(
            clock_container.sessions.create(agent_id=agent.id, expires_at=deadline).id
        )
        manual_clock.advance(300)
        clock_container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="t",
            input={"tool": "echo", "arguments": {}},
        )
        manual_clock.advance(301)
        with pytest.raises(ConflictError):
            clock_container.tasks.create(
                agent_id=agent.id,
                session_id=session.id,
                title="late",
                input={"tool": "echo", "arguments": {}},
            )


class TestWorkerSweep:
    def test_worker_cycle_expires_sessions(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        agent = _agent(clock_container)
        session = clock_container.sessions.activate(
            clock_container.sessions.create(agent_id=agent.id, ttl_seconds=30).id
        )
        assert clock_container.worker is not None
        clock_container.worker.run_once(now=manual_clock.now())
        assert clock_container.sessions.get(session.id).status is SessionStatus.ACTIVE
        manual_clock.advance(31)
        report = clock_container.worker.run_once(now=manual_clock.now())
        assert clock_container.sessions.get(session.id).status is SessionStatus.CLOSED
        assert report.executed == 0
        assert len(clock_container.events.list(event_type=EventType.SESSION_EXPIRED)) == 1

    def test_worker_continues_when_the_sweep_fails(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        from agent_core.errors import AgentCoreError

        agent = _agent(clock_container)
        session = clock_container.sessions.activate(
            clock_container.sessions.create(agent_id=agent.id).id
        )
        task = clock_container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="t",
            input={"tool": "echo", "arguments": {}},
        )
        clock_container.tasks.enqueue(task.id)

        def _boom(**_: Any) -> Any:
            raise AgentCoreError("sweep failed")

        clock_container.sessions.expire_due = _boom  # type: ignore[method-assign]
        assert clock_container.worker is not None
        report = clock_container.worker.run_once(now=manual_clock.now())
        assert report.executed == 1


class TestApi:
    def test_create_with_ttl_and_listing(self, server: ApiServer, container: Container) -> None:
        agent = _agent(container)
        response = _post(
            server,
            "/v1/sessions",
            {"agent_id": agent.id, "title": "ttl", "ttl_seconds": 3600},
        )
        assert response.status == 201
        assert response.body["session"]["expires_at"] is not None  # type: ignore[index]
        created = container.sessions.get(response.body["session"]["id"])  # type: ignore[index]
        assert created.expires_at is not None

    def test_create_with_invalid_ttl_is_a_validation_error(
        self, server: ApiServer, container: Container
    ) -> None:
        agent = _agent(container)
        response = _post(server, "/v1/sessions", {"agent_id": agent.id, "ttl_seconds": 0})
        assert response.status == 400
        assert response.body["error"]["code"] == "validation_error"  # type: ignore[index]

    def test_expire_endpoint_requires_the_operator_key(
        self, clock_container: Container, manual_clock: ManualClock
    ) -> None:
        api = create_server(clock_container)
        agent = _agent(clock_container)
        session = clock_container.sessions.activate(
            clock_container.sessions.create(agent_id=agent.id, ttl_seconds=10).id
        )
        manual_clock.advance(11)
        try:
            refused = _post(api, "/v1/sessions/expire", {})
            accepted = _post(
                api,
                "/v1/sessions/expire",
                {},
                {"x-operator-key": clock_container.settings.operator_key},
            )
        finally:
            api.close()
        assert refused.status == 401
        assert accepted.status == 200
        assert accepted.body["count"] == 1  # type: ignore[index]
        assert clock_container.sessions.get(session.id).status is SessionStatus.CLOSED
