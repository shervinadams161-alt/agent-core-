"""Tool enable state: a disabled tool can be looked up, never executed or granted."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.router import Request
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container
from agent_core.errors import ToolDisabledError, ToolNotFoundError, ToolNotRegisteredError
from agent_core.models import TaskStatus
from agent_core.tools.base import ToolContext, ToolResult, ToolSpec
from agent_core.tools.builtin import make_default_registry
from agent_core.tools.governance import ToolGovernanceService
from agent_core.tools.registry import ToolRegistry

AUTH = {"authorization": "Bearer test-token"}
OPERATOR = {"authorization": "Bearer test-token", "x-operator-key": "test-operator-key"}


class CountingTool:
    def __init__(self, name: str = "counting") -> None:
        self.calls = 0
        self.spec = ToolSpec(
            name=name,
            description="counts its invocations",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        self.calls += 1
        return ToolResult.success({"calls": self.calls})


def _ctx() -> ToolContext:
    return ToolContext(task_id="tsk_x", agent_id="agt_x", session_id="ses_x")


def _req(
    server: ApiServer,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    request = Request(
        method=method,
        path=path,
        headers={k.lower(): v for k, v in (headers or {}).items()},
        body=json.dumps(body).encode() if body is not None else b"",
    )
    response = server.handle(request)
    return response.status, response.body


@pytest.fixture()
def server(container: Container):
    s = create_server(container)
    try:
        yield s
    finally:
        s.close()


class TestRegistryEnableState:
    def test_tools_start_enabled(self) -> None:
        registry = make_default_registry()
        assert registry.is_enabled("echo") is True
        assert registry.is_enabled("missing") is False

    def test_disabled_tool_cannot_execute(self) -> None:
        registry = ToolRegistry()
        tool = CountingTool()
        registry.register(tool)
        assert registry.set_enabled("counting", enabled=False) is True

        result, duration = registry.execute("counting", {}, _ctx())
        assert result.ok is False
        assert result.error is not None
        assert result.error["code"] == "tool_disabled"
        assert result.error["details"]["tool"] == "counting"
        assert duration == 0.0
        assert tool.calls == 0  # the tool body never ran

    def test_disabled_tool_stays_discoverable(self) -> None:
        registry = ToolRegistry()
        registry.register(CountingTool())
        registry.set_enabled("counting", enabled=False)
        assert registry.has("counting") is True
        assert registry.spec("counting").name == "counting"
        assert [spec.name for spec in registry.list_specs()] == ["counting"]

    def test_re_enabling_restores_execution(self) -> None:
        registry = ToolRegistry()
        tool = CountingTool()
        registry.register(tool)
        registry.set_enabled("counting", enabled=False)
        assert registry.set_enabled("counting", enabled=True) is True
        assert registry.is_enabled("counting") is True
        result, _ = registry.execute("counting", {}, _ctx())
        assert result.ok is True
        assert tool.calls == 1

    def test_set_enabled_reports_whether_the_state_changed(self) -> None:
        registry = ToolRegistry()
        registry.register(CountingTool())
        assert registry.set_enabled("counting", enabled=True) is False
        assert registry.set_enabled("counting", enabled=False) is True
        assert registry.set_enabled("counting", enabled=False) is False
        assert registry.set_enabled("counting", enabled=True) is True
        assert registry.set_enabled("counting", enabled=True) is False

    def test_set_enabled_rejects_an_unknown_tool(self) -> None:
        with pytest.raises(ToolNotFoundError):
            ToolRegistry().set_enabled("missing", enabled=False)

    def test_unregister_clears_the_disabled_state(self) -> None:
        registry = ToolRegistry()
        registry.register(CountingTool())
        registry.set_enabled("counting", enabled=False)
        registry.unregister("counting")
        registry.register(CountingTool())
        assert registry.is_enabled("counting") is True

    def test_arguments_are_not_validated_for_a_disabled_tool(self) -> None:
        registry = ToolRegistry()
        registry.register(CountingTool())
        registry.set_enabled("counting", enabled=False)
        result, _ = registry.execute("counting", {"unexpected": 1}, _ctx())
        assert result.error is not None
        assert result.error["code"] == "tool_disabled"


class TestGovernanceService:
    def test_describe_and_list_include_the_enable_state(self, container: Container) -> None:
        governance = ToolGovernanceService(container.registry, events=container.events)
        described = governance.describe("echo")
        assert described["enabled"] is True
        assert described["risk"] == "low"
        assert all("enabled" in tool for tool in governance.list_tools())

    def test_describe_rejects_an_unknown_tool(self, container: Container) -> None:
        governance = ToolGovernanceService(container.registry, events=container.events)
        with pytest.raises(ToolNotFoundError):
            governance.describe("missing")

    def test_change_is_audited_once_per_transition(self, container: Container) -> None:
        governance = ToolGovernanceService(container.registry, events=container.events)
        governance.set_enabled("echo", enabled=False, actor="operator")
        governance.set_enabled("echo", enabled=False, actor="operator")  # no-op
        governance.set_enabled("echo", enabled=True, actor="operator")

        disabled = container.events.list(aggregate_id="echo", event_type="tool.disabled")
        enabled = container.events.list(aggregate_id="echo", event_type="tool.enabled")
        assert len(disabled) == 1
        assert len(enabled) == 1
        assert disabled[0]["payload"] == {
            "tool_name": "echo",
            "enabled": False,
            "risk": "low",
            "actor": "operator",
        }
        assert disabled[0]["aggregate_type"] == "tool"


class TestGrants:
    def test_disabled_tool_cannot_be_granted_at_registration(self, container: Container) -> None:
        container.tool_governance.set_enabled("echo", enabled=False)
        with pytest.raises(ToolDisabledError) as exc_info:
            container.agents.register(
                RegisterAgentRequest(name="late", allowed_tools=frozenset({"echo"}))
            )
        assert exc_info.value.details["tools"] == ["echo"]
        assert container.agents.list() == []

    def test_disabled_tool_cannot_be_added_to_an_existing_agent(self, container: Container) -> None:
        agent = container.agents.register(
            RegisterAgentRequest(name="holder", allowed_tools=frozenset({"echo"}))
        )
        container.tool_governance.set_enabled("math.evaluate", enabled=False)
        with pytest.raises(ToolDisabledError):
            container.agents.update_permissions(
                agent.id, allowed_tools=frozenset({"echo", "math.evaluate"})
            )
        # The failed update changed nothing.
        assert container.agents.get(agent.id).allowed_tools == frozenset({"echo"})

    def test_disabled_tool_can_stay_granted(self, container: Container) -> None:
        agent = container.agents.register(
            RegisterAgentRequest(name="holder", allowed_tools=frozenset({"echo", "time.now"}))
        )
        container.tool_governance.set_enabled("echo", enabled=False)
        # The grant survives; the registry is what refuses execution.
        assert container.agents.get(agent.id).allowed_tools == frozenset({"echo", "time.now"})
        configuration = container.agents.configuration(agent.id)
        assert configuration["effective_permissions"]["disabled_tools"] == ["echo"]
        by_name = {tool["name"]: tool for tool in configuration["tool_schemas"]}
        assert by_name["echo"]["enabled"] is False
        assert by_name["time.now"]["enabled"] is True

    def test_unknown_tool_still_reports_not_registered(self, container: Container) -> None:
        with pytest.raises(ToolNotRegisteredError):
            container.agents.register(
                RegisterAgentRequest(name="ghost", allowed_tools=frozenset({"nope"}))
            )


def _setup(container: Container, allowed: set[str]):
    agent = container.agents.register(
        RegisterAgentRequest(name="gov-agent", allowed_tools=frozenset(allowed))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
    return agent, session


class TestRuntimeRefusesDisabledTools:
    def test_step_task_fails_with_tool_disabled(self, container: Container) -> None:
        tool = CountingTool("gov.counting")
        container.registry.register(tool)
        agent, session = _setup(container, {"gov.counting"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="disabled",
            input={"tool": "gov.counting", "arguments": {}},
        )
        container.tasks.enqueue(task.id)
        container.tool_governance.set_enabled("gov.counting", enabled=False)

        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "tool_disabled"
        assert tool.calls == 0
        # A disabled tool is a hard failure, never retried automatically.
        assert report.task.status is not TaskStatus.RETRY_SCHEDULED
        assert container.tasks.get(task.id).attempt == 1

    def test_model_proposal_for_a_disabled_tool_fails(self, container: Container) -> None:
        agent, session = _setup(container, {"echo", "math.evaluate"})
        container.tool_governance.set_enabled("math.evaluate", enabled=False)
        prompt = 'TOOL_CALLS: [{"tool": "math.evaluate", "arguments": {"expression": "1+1"}}]'
        task = container.tasks.create(
            agent_id=agent.id, session_id=session.id, title="model", input={"prompt": prompt}
        )
        container.tasks.enqueue(task.id)

        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "tool_disabled"

    def test_disabled_tool_is_not_advertised_to_the_model(self, container: Container) -> None:
        agent, session = _setup(container, {"echo", "math.evaluate"})
        container.tool_governance.set_enabled("math.evaluate", enabled=False)
        task = container.tasks.create(
            agent_id=agent.id, session_id=session.id, title="model", input={"prompt": "Hello"}
        )
        container.tasks.enqueue(task.id)
        container.runtime.execute(task.id)

        provider = container.providers.get("mock")  # type: ignore[union-attr]
        advertised = {tool.name for tool in provider.calls[-1].tools}
        assert advertised == {"echo"}

    def test_re_enabled_tool_runs_again(self, container: Container) -> None:
        tool = CountingTool("gov.counting")
        container.registry.register(tool)
        agent, session = _setup(container, {"gov.counting"})
        container.tool_governance.set_enabled("gov.counting", enabled=False)
        container.tool_governance.set_enabled("gov.counting", enabled=True)
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="enabled again",
            input={"tool": "gov.counting", "arguments": {}},
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.SUCCEEDED
        assert tool.calls == 1


class TestToolsApi:
    def test_list_reports_risk_and_enable_state(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/tools", headers=AUTH)
        assert status == 200
        by_name = {tool["name"]: tool for tool in body["tools"]}
        assert by_name["echo"]["enabled"] is True
        assert by_name["echo"]["risk"] == "low"
        assert by_name["echo"]["requires_approval"] is False
        assert by_name["mock.publish_report"]["risk"] == "high"
        assert by_name["mock.publish_report"]["requires_approval"] is True
        assert body["count"] == len(body["tools"])

    def test_get_reports_a_disabled_tool(self, server: ApiServer, container: Container) -> None:
        container.tool_governance.set_enabled("echo", enabled=False)
        status, body = _req(server, "GET", "/v1/tools/echo", headers=AUTH)
        assert status == 200
        assert body["tool"]["enabled"] is False

    def test_get_unknown_tool_is_404(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/tools/missing", headers=AUTH)
        assert status == 404
        assert body["error"]["details"]["tool"] == "missing"

    def test_disable_requires_the_operator_key(self, server: ApiServer) -> None:
        status, body = _req(server, "PATCH", "/v1/tools/echo", {"enabled": False}, AUTH)
        assert status == 401
        assert body["error"]["details"]["reason"] == "operator_key_required"

    def test_operator_can_disable_and_enable(self, server: ApiServer, container: Container) -> None:
        status, body = _req(server, "PATCH", "/v1/tools/echo", {"enabled": False}, OPERATOR)
        assert status == 200
        assert body["tool"]["enabled"] is False
        assert container.registry.is_enabled("echo") is False

        status, body = _req(server, "PATCH", "/v1/tools/echo", {"enabled": True}, OPERATOR)
        assert status == 200
        assert body["tool"]["enabled"] is True
        assert container.registry.is_enabled("echo") is True

        events = container.events.list(aggregate_id="echo")
        assert [event["type"] for event in events] == ["tool.disabled", "tool.enabled"]
        assert events[0]["payload"]["actor"] == "operator"

    def test_patch_validates_the_body(self, server: ApiServer) -> None:
        status, body = _req(server, "PATCH", "/v1/tools/echo", {}, OPERATOR)
        assert status == 400
        assert body["error"]["details"]["field"] == "enabled"
        status, body = _req(server, "PATCH", "/v1/tools/echo", {"enabled": "no"}, OPERATOR)
        assert status == 400

    def test_patch_unknown_tool_is_404(self, server: ApiServer) -> None:
        status, _ = _req(server, "PATCH", "/v1/tools/missing", {"enabled": False}, OPERATOR)
        assert status == 404

    def test_grant_through_the_api_is_refused_for_a_disabled_tool(
        self, server: ApiServer, container: Container
    ) -> None:
        _, body = _req(server, "POST", "/v1/agents", {"name": "api-agent"}, AUTH)
        agent_id = body["agent"]["id"]
        container.tool_governance.set_enabled("echo", enabled=False)
        status, body = _req(
            server,
            "PUT",
            f"/v1/agents/{agent_id}/permissions",
            {"allowed_tools": ["echo"]},
            OPERATOR,
        )
        assert status == 409
        assert body["error"]["code"] == "tool_disabled"
        assert body["error"]["details"]["tools"] == ["echo"]
