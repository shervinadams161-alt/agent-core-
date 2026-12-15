"""Agent registration, retrieval, configuration and permission grants."""

from __future__ import annotations

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import ConflictError, NotFoundError, ToolNotRegisteredError, ValidationError
from agent_core.models import AgentStatus


def _register(container: Container, **overrides: object):
    defaults: dict[str, object] = {
        "name": "test-agent",
        "description": "an agent",
        "version": "0.1.0",
        "capabilities": ("echo",),
        "allowed_tools": frozenset({"echo"}),
    }
    defaults.update(overrides)
    return container.agents.register(RegisterAgentRequest(**defaults))  # type: ignore[arg-type]


class TestAgentRegistration:
    def test_register_returns_ready_agent(self, container: Container) -> None:
        agent = _register(container)
        assert agent.id.startswith("agt_")
        assert agent.status is AgentStatus.READY
        assert agent.status_reason == "registered"
        assert agent.allowed_tools == frozenset({"echo"})

    def test_register_inactive_stays_registered(self, container: Container) -> None:
        agent = _register(container, activate=False)
        assert agent.status is AgentStatus.REGISTERED

    def test_duplicate_name_rejected(self, container: Container) -> None:
        _register(container, name="dup")
        with pytest.raises(ConflictError):
            _register(container, name="dup")

    @pytest.mark.parametrize("bad_name", ["", "UPPER", "has space", "-leading", "a" * 65])
    def test_invalid_name_rejected(self, container: Container, bad_name: str) -> None:
        with pytest.raises(ValidationError):
            _register(container, name=bad_name)

    def test_unknown_tool_grant_rejected(self, container: Container) -> None:
        with pytest.raises(ToolNotRegisteredError) as exc_info:
            _register(container, allowed_tools=frozenset({"does.not.exist"}))
        assert "does.not.exist" in exc_info.value.details["tools"]

    def test_granting_no_tools_is_allowed_and_is_default_deny(self, container: Container) -> None:
        agent = _register(container, allowed_tools=frozenset())
        assert agent.allowed_tools == frozenset()

    def test_negative_tool_budget_rejected(self, container: Container) -> None:
        with pytest.raises(ValidationError):
            _register(container, max_tool_calls_per_task=-1)

    def test_invalid_version_rejected(self, container: Container) -> None:
        with pytest.raises(ValidationError):
            _register(container, version="not a version!")

    def test_registration_event_emitted(self, container: Container) -> None:
        agent = _register(container)
        events = container.events.list(aggregate_id=agent.id)
        types = [e["type"] for e in events]
        assert "agent.registered" in types
        assert "agent.status_changed" in types


class TestAgentRetrieval:
    def test_get_returns_agent(self, container: Container) -> None:
        agent = _register(container)
        fetched = container.agents.get(agent.id)
        assert fetched.id == agent.id
        assert fetched.name == agent.name

    def test_get_unknown_raises_not_found(self, container: Container) -> None:
        with pytest.raises(NotFoundError):
            container.agents.get("agt_doesnotexist")

    def test_list_returns_registered_agents(self, container: Container) -> None:
        _register(container, name="agent-one")
        _register(container, name="agent-two")
        names = sorted(a.name for a in container.agents.list())
        assert names == ["agent-one", "agent-two"]

    def test_configuration_includes_schemas_only_for_granted_tools(
        self, container: Container
    ) -> None:
        agent = _register(container, allowed_tools=frozenset({"echo"}))
        config = container.agents.configuration(agent.id)
        assert config["agent"]["id"] == agent.id
        assert config["effective_permissions"]["default_policy"] == "deny"
        assert config["effective_permissions"]["allowed_tools"] == ["echo"]
        assert [t["name"] for t in config["tool_schemas"]] == ["echo"]
        # the schema must be present so callers know how to call the tool
        assert config["tool_schemas"][0]["input_schema"]["required"] == ["message"]


class TestAgentLifecycle:
    def test_suspend_and_resume(self, container: Container) -> None:
        agent = _register(container)
        suspended = container.agents.transition(agent.id, AgentStatus.SUSPENDED, reason="pause")
        assert suspended.status is AgentStatus.SUSPENDED
        resumed = container.agents.transition(agent.id, AgentStatus.READY, reason="resume")
        assert resumed.status is AgentStatus.READY

    def test_archived_agent_cannot_be_suspended(self, container: Container) -> None:
        agent = _register(container)
        container.agents.transition(agent.id, AgentStatus.ARCHIVED, reason="done")
        with pytest.raises(ConflictError):
            container.agents.transition(agent.id, AgentStatus.READY)

    def test_permissions_update_validates_tool_names(self, container: Container) -> None:
        agent = _register(container)
        with pytest.raises(ToolNotRegisteredError):
            container.agents.update_permissions(agent.id, allowed_tools=frozenset({"nope"}))

    def test_permissions_update_changes_grants(self, container: Container) -> None:
        agent = _register(container)
        updated = container.agents.update_permissions(
            agent.id,
            allowed_tools=frozenset({"echo", "math.evaluate"}),
            max_tool_calls_per_task=5,
        )
        assert updated.allowed_tools == frozenset({"echo", "math.evaluate"})
        assert updated.max_tool_calls_per_task == 5
        events = container.events.list(
            aggregate_id=agent.id, event_type="agent.permissions_changed"
        )
        assert len(events) == 1
