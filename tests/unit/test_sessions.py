"""Session lifecycle tests."""

from __future__ import annotations

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import ConflictError, InvalidTransitionError, NotFoundError, ValidationError
from agent_core.models import AgentStatus, SessionStatus


def _agent(container: Container, name: str = "session-agent"):
    return container.agents.register(
        RegisterAgentRequest(name=name, allowed_tools=frozenset({"echo"}))
    )


class TestSessionLifecycle:
    def test_create_session(self, container: Container) -> None:
        agent = _agent(container)
        session = container.sessions.create(agent_id=agent.id, title="first")
        assert session.id.startswith("ses_")
        assert session.status is SessionStatus.CREATED
        assert session.agent_id == agent.id
        assert session.ended_at is None

    def test_create_for_unknown_agent(self, container: Container) -> None:
        with pytest.raises(NotFoundError):
            container.sessions.create(agent_id="agt_nope")

    def test_create_for_suspended_agent_rejected(self, container: Container) -> None:
        agent = _agent(container)
        container.agents.transition(agent.id, AgentStatus.SUSPENDED)
        with pytest.raises(ConflictError):
            container.sessions.create(agent_id=agent.id)

    def test_create_with_long_title_rejected(self, container: Container) -> None:
        agent = _agent(container)
        with pytest.raises(ValidationError):
            container.sessions.create(agent_id=agent.id, title="x" * 201)

    def test_activate_idle_activate_close_cycle(self, container: Container) -> None:
        agent = _agent(container)
        session = container.sessions.create(agent_id=agent.id)
        assert container.sessions.activate(session.id).status is SessionStatus.ACTIVE
        assert container.sessions.idle(session.id).status is SessionStatus.IDLE
        assert container.sessions.activate(session.id).status is SessionStatus.ACTIVE
        closed = container.sessions.close(session.id)
        assert closed.status is SessionStatus.CLOSED
        assert closed.ended_at is not None

    def test_closed_session_cannot_reactivate(self, container: Container) -> None:
        agent = _agent(container)
        session = container.sessions.create(agent_id=agent.id)
        container.sessions.close(session.id)
        with pytest.raises(InvalidTransitionError):
            container.sessions.activate(session.id)

    def test_failed_session_is_terminal(self, container: Container) -> None:
        agent = _agent(container)
        session = container.sessions.create(agent_id=agent.id)
        failed = container.sessions.fail(session.id, reason="boom")
        assert failed.status is SessionStatus.FAILED
        with pytest.raises(InvalidTransitionError):
            container.sessions.close(session.id)

    def test_created_cannot_go_idle(self, container: Container) -> None:
        agent = _agent(container)
        session = container.sessions.create(agent_id=agent.id)
        with pytest.raises(InvalidTransitionError):
            container.sessions.idle(session.id)

    def test_list_filters_by_agent(self, container: Container) -> None:
        a1 = _agent(container, "agent-a")
        a2 = _agent(container, "agent-b")
        container.sessions.create(agent_id=a1.id)
        container.sessions.create(agent_id=a1.id)
        container.sessions.create(agent_id=a2.id)
        assert len(container.sessions.list(agent_id=a1.id)) == 2
        assert len(container.sessions.list(agent_id=a2.id)) == 1
        assert len(container.sessions.list()) == 3

    def test_events_recorded(self, container: Container) -> None:
        agent = _agent(container)
        session = container.sessions.create(agent_id=agent.id)
        container.sessions.activate(session.id)
        events = container.events.list(aggregate_id=session.id)
        assert [e["type"] for e in events] == ["session.created", "session.status_changed"]

    def test_transition_methods_record_the_actor(self, container: Container) -> None:
        agent = _agent(container)
        session = container.sessions.create(agent_id=agent.id)
        container.sessions.activate(session.id, actor="agent:agt_worker")
        container.sessions.idle(session.id, actor="agent:agt_worker")
        container.sessions.close(session.id, actor="agent:agt_worker")
        events = [
            event
            for event in container.events.list(aggregate_id=session.id)
            if event["type"] == "session.status_changed"
        ]
        assert [event["payload"]["actor"] for event in events] == ["agent:agt_worker"] * 3

    def test_actor_defaults_to_operator(self, container: Container) -> None:
        agent = _agent(container)
        session = container.sessions.create(agent_id=agent.id)
        container.sessions.activate(session.id)
        events = [
            event
            for event in container.events.list(aggregate_id=session.id)
            if event["type"] == "session.status_changed"
        ]
        assert events[0]["payload"]["actor"] == "operator"


class TestSessionTransitionApiActor:
    def _call(self, server, method, path, headers):
        import json

        from agent_core.api.router import Request

        return server.handle(
            Request(
                method=method,
                path=path,
                headers={k.lower(): v for k, v in headers.items()},
                body=json.dumps({}).encode(),
            )
        )

    def test_operator_request_records_operator_actor(self, container: Container, tmp_path) -> None:
        from agent_core.api.server import create_server

        settings = container.settings
        server = create_server(container)
        try:
            agent = _agent(container)
            session = container.sessions.create(agent_id=agent.id)
            auth = {"authorization": f"Bearer {settings.api_token}"}
            response = self._call(server, "POST", f"/v1/sessions/{session.id}/activate", auth)
            assert response.status == 200
            assert response.body["session"]["status"] == "active"
        finally:
            server.close()
        events = [
            event
            for event in container.events.list(aggregate_id=session.id)
            if event["type"] == "session.status_changed"
        ]
        assert events[-1]["payload"]["actor"] == "operator"
