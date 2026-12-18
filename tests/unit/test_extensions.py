"""Extension host: explicit allowlist, declared capabilities, forced approval gate.

No extension ships with this repository.  These tests exercise the contract a
future adapter (filesystem, browser, terminal, external service) has to go
through: it is activated only when its name is on the allowlist and every
capability it declares is allowed, its tools are namespaced under the
extension name, and every tool it provides is forced sensitive with a risk of
at least ``high`` — an extension can never declare itself safe.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import ConflictError, PermissionDeniedError, ValidationError
from agent_core.models import TaskStatus
from agent_core.tools.base import RiskLevel, ToolContext, ToolResult, ToolSpec
from agent_core.tools.extensions import (
    ExtensionCapability,
    ExtensionHost,
    ExtensionManifest,
    ToolExtension,
    parse_capability,
)


class _Tool:
    def __init__(self, name: str, *, sensitive: bool = False, risk: str = "low") -> None:
        self.calls = 0
        self.spec = ToolSpec(
            name=name,
            description="extension tool",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            sensitive=sensitive,
            risk=risk,
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        self.calls += 1
        return ToolResult.success({"ran": True})


class _Extension:
    def __init__(self, manifest: ExtensionManifest, *tools: _Tool) -> None:
        self.manifest = manifest
        self._tools = tools

    def tools(self) -> list[_Tool]:
        return list(self._tools)


def _manifest(
    name: str = "demo",
    *,
    version: str = "1.0.0",
    capabilities: frozenset[ExtensionCapability] | set[str] = frozenset(),
) -> ExtensionManifest:
    return ExtensionManifest(
        name=name,
        version=version,
        description="demo extension",
        capabilities=frozenset(capabilities),  # type: ignore[arg-type]
    )


def _host(container: Container, *, allowlist: set[str], capabilities: set[str]) -> ExtensionHost:
    return ExtensionHost(
        container.registry,
        events=container.events,
        allowlist=allowlist,
        allowed_capabilities=capabilities,
    )


class TestManifest:
    @pytest.mark.parametrize("name", ["demo", "demo.v2", "demo_ext", "a", "a" * 64, "0demo"])
    def test_valid_names(self, name: str) -> None:
        assert _manifest(name).name == name

    @pytest.mark.parametrize("name", ["", "Demo", "demo/x", "-demo", ".demo", "a" * 65, "demo ext"])
    def test_invalid_names(self, name: str) -> None:
        with pytest.raises(ValidationError) as exc_info:
            _manifest(name)
        assert exc_info.value.details["field"] == "name"

    @pytest.mark.parametrize("version", ["", "   ", "v" * 33, 1, None])
    def test_invalid_versions(self, version: Any) -> None:
        with pytest.raises(ValidationError) as exc_info:
            ExtensionManifest(name="demo", version=version)
        assert exc_info.value.details["field"] == "version"

    def test_unknown_capability_is_rejected(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            ExtensionManifest(name="demo", version="1", capabilities={"telepathy"})  # type: ignore[arg-type]
        assert exc_info.value.details["field"] == "capabilities"
        assert "terminal" in exc_info.value.details["allowed"]

    def test_capabilities_must_be_a_collection(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            ExtensionManifest(name="demo", version="1", capabilities=5)  # type: ignore[arg-type]
        assert exc_info.value.details["field"] == "capabilities"

    def test_capability_strings_are_coerced(self) -> None:
        manifest = _manifest(capabilities={"network", ExtensionCapability.MEMORY})
        assert manifest.capabilities == frozenset(
            {ExtensionCapability.NETWORK, ExtensionCapability.MEMORY}
        )
        assert manifest.to_dict() == {
            "name": "demo",
            "version": "1.0.0",
            "description": "demo extension",
            "capabilities": ["memory", "network"],
        }

    def test_parse_capability(self) -> None:
        assert parse_capability("browser") is ExtensionCapability.BROWSER
        assert parse_capability(ExtensionCapability.TERMINAL) is ExtensionCapability.TERMINAL
        with pytest.raises(ValidationError):
            parse_capability("sudo")

    def test_all_capabilities_are_the_documented_set(self) -> None:
        assert {capability.value for capability in ExtensionCapability} == {
            "filesystem",
            "network",
            "browser",
            "terminal",
            "external_service",
            "memory",
        }

    def test_a_conforming_object_satisfies_the_protocol(self) -> None:
        assert isinstance(_Extension(_manifest(), _Tool("demo.read")), ToolExtension)


class TestAllowlist:
    def test_empty_allowlist_denies_every_extension(self, container: Container) -> None:
        host = _host(container, allowlist=set(), capabilities={"network"})
        before = {spec.name for spec in container.registry.list_specs()}
        with pytest.raises(PermissionDeniedError) as exc_info:
            host.activate(_Extension(_manifest(capabilities={"network"}), _Tool("demo.read")))
        assert exc_info.value.details == {"extension": "demo", "reason": "extension_not_allowed"}
        assert {spec.name for spec in container.registry.list_specs()} == before
        assert container.events.list(aggregate_id="demo") == []
        assert host.is_active("demo") is False

    def test_name_must_be_on_the_allowlist(self, container: Container) -> None:
        host = _host(container, allowlist={"other"}, capabilities=set())
        with pytest.raises(PermissionDeniedError):
            host.activate(_Extension(_manifest("demo"), _Tool("demo.read")))

    def test_every_declared_capability_must_be_allowed(self, container: Container) -> None:
        host = _host(container, allowlist={"demo"}, capabilities={"network"})
        extension = _Extension(
            _manifest(capabilities={"network", "terminal"}),
            _Tool("demo.read"),
        )
        with pytest.raises(PermissionDeniedError) as exc_info:
            host.activate(extension)
        assert exc_info.value.details["reason"] == "capability_not_allowed"
        assert exc_info.value.details["capabilities"] == ["terminal"]
        assert container.registry.has("demo.read") is False

    def test_capability_free_extension_needs_no_capability_grant(
        self, container: Container
    ) -> None:
        host = _host(container, allowlist={"demo"}, capabilities=set())
        host.activate(_Extension(_manifest(), _Tool("demo.ping")))
        assert container.registry.has("demo.ping") is True

    def test_manifest_must_be_a_manifest(self, container: Container) -> None:
        host = _host(container, allowlist={"demo"}, capabilities=set())
        broken = _Extension({"name": "demo"}, _Tool("demo.read"))  # type: ignore[arg-type]
        with pytest.raises(ValidationError) as exc_info:
            host.activate(broken)
        assert exc_info.value.details["field"] == "manifest"

    def test_host_exposes_its_policy(self, container: Container) -> None:
        host = _host(container, allowlist={"demo"}, capabilities={"network"})
        assert host.allowlist == frozenset({"demo"})
        assert host.allowed_capabilities == frozenset({ExtensionCapability.NETWORK})
        assert host.active() == []


class TestActivation:
    def test_tools_are_registered_namespaced_and_audited(self, container: Container) -> None:
        host = _host(container, allowlist={"demo"}, capabilities={"network"})
        manifest = host.activate(
            _Extension(
                _manifest(capabilities={"network"}), _Tool("demo.read"), _Tool("demo.write")
            ),
            actor="operator",
        )
        assert manifest.name == "demo"
        assert container.registry.has("demo.read")
        assert container.registry.has("demo.write")
        assert host.is_active("demo") is True
        assert host.tools_of("demo") == ("demo.read", "demo.write")
        assert [m.name for m in host.active()] == ["demo"]

        events = container.events.list(aggregate_id="demo", event_type="extension.activated")
        assert len(events) == 1
        assert events[0]["aggregate_type"] == "extension"
        assert events[0]["payload"] == {
            "name": "demo",
            "version": "1.0.0",
            "capabilities": ["network"],
            "tools": ["demo.read", "demo.write"],
            "actor": "operator",
        }

    def test_every_extension_tool_is_forced_sensitive_and_high_risk(
        self, container: Container
    ) -> None:
        host = _host(container, allowlist={"demo"}, capabilities=set())
        declared_safe = _Tool("demo.safe", sensitive=False, risk="low")
        declared_critical = _Tool("demo.critical", sensitive=False, risk="critical")
        host.activate(_Extension(_manifest(), declared_safe, declared_critical))

        safe = container.registry.spec("demo.safe")
        assert safe.sensitive is True
        assert safe.risk is RiskLevel.HIGH
        assert safe.requires_approval is True
        # A higher declared level is kept, never lowered.
        critical = container.registry.spec("demo.critical")
        assert critical.sensitive is True
        assert critical.risk is RiskLevel.CRITICAL

        # Direct sensitive execution is fail-closed; the governed runtime capability
        # preserves the wrapped-tool execution and output-validation coverage.
        context = ToolContext(task_id="t", agent_id="a", session_id="s")
        denied, _ = container.registry.execute("demo.safe", {}, context)
        assert denied.error["code"] == "approval_required"
        capability = container.registry._grant_execution("demo.safe")
        result, _ = container.registry.execute(
            "demo.safe", {}, context, execution_capability=capability
        )
        assert result.ok is True
        assert declared_safe.calls == 1

    def test_tool_outside_the_namespace_is_rejected_atomically(self, container: Container) -> None:
        host = _host(container, allowlist={"demo"}, capabilities=set())
        original_echo = container.registry.spec("echo")
        with pytest.raises(ValidationError) as exc_info:
            host.activate(_Extension(_manifest(), _Tool("demo.ok"), _Tool("echo")))
        assert exc_info.value.details == {"extension": "demo", "tool": "echo"}
        assert container.registry.has("demo.ok") is False
        assert container.registry.spec("echo") is original_echo  # built-in untouched
        assert host.is_active("demo") is False
        assert container.events.list(aggregate_id="demo") == []

    def test_extension_cannot_shadow_a_builtin(self, container: Container) -> None:
        host = _host(container, allowlist={"demo"}, capabilities=set())
        with pytest.raises(ValidationError):
            host.activate(_Extension(_manifest(), _Tool("echo")))
        assert container.registry.spec("echo").description.startswith("Return the given message")

    def test_namespaced_name_that_is_already_taken_is_rejected_atomically(
        self, container: Container
    ) -> None:
        # "memory.remember" is inside the "memory." namespace, but the name is
        # already taken: the registry refuses it and nothing is left behind.
        host = _host(container, allowlist={"memory"}, capabilities=set())
        original = container.registry.spec("memory.remember")
        with pytest.raises(ConflictError):
            host.activate(
                _Extension(_manifest("memory"), _Tool("memory.ping"), _Tool("memory.remember"))
            )
        assert container.registry.has("memory.ping") is False
        assert container.registry.spec("memory.remember") is original
        assert host.is_active("memory") is False
        assert container.events.list(aggregate_id="memory") == []

    def test_duplicate_activation_conflicts(self, container: Container) -> None:
        host = _host(container, allowlist={"demo"}, capabilities=set())
        host.activate(_Extension(_manifest(), _Tool("demo.read")))
        with pytest.raises(ConflictError) as exc_info:
            host.activate(_Extension(_manifest(), _Tool("demo.read")))
        assert exc_info.value.details["extension"] == "demo"

    def test_extension_without_tools_is_rejected(self, container: Container) -> None:
        host = _host(container, allowlist={"demo"}, capabilities=set())
        with pytest.raises(ValidationError) as exc_info:
            host.activate(_Extension(_manifest()))
        assert exc_info.value.details["extension"] == "demo"
        assert host.is_active("demo") is False

    def test_deactivation_removes_tools_and_is_audited(self, container: Container) -> None:
        host = _host(container, allowlist={"demo"}, capabilities=set())
        host.activate(_Extension(_manifest(), _Tool("demo.read")))
        removed = host.deactivate("demo", actor="operator")
        assert removed == ("demo.read",)
        assert container.registry.has("demo.read") is False
        assert host.is_active("demo") is False
        events = container.events.list(aggregate_id="demo", event_type="extension.deactivated")
        assert len(events) == 1
        assert events[0]["payload"] == {
            "name": "demo",
            "tools": ["demo.read"],
            "actor": "operator",
        }
        with pytest.raises(ConflictError):
            host.deactivate("demo")

    def test_extension_tool_goes_through_the_approval_gate(self, container: Container) -> None:
        host = _host(container, allowlist={"demo"}, capabilities=set())
        tool = _Tool("demo.read")
        host.activate(_Extension(_manifest(), tool))
        agent = container.agents.register(
            RegisterAgentRequest(name="ext-agent", allowed_tools=frozenset({"demo.read"}))
        )
        session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="extension",
            input={"tool": "demo.read", "arguments": {}},
        )
        container.tasks.enqueue(task.id)

        parked = container.runtime.execute(task.id)
        assert parked.task.status is TaskStatus.WAITING_APPROVAL
        approval_id = parked.pending_approval_id
        assert approval_id is not None
        assert container.approvals.get(approval_id).risk == "high"
        assert tool.calls == 0

        container.approvals.decide(approval_id, approve=True, actor="operator")
        resumed = container.runtime.resume_after_approval(task.id)
        assert resumed.task.status is TaskStatus.SUCCEEDED
        assert tool.calls == 1


class TestContainerWiring:
    def test_container_host_is_empty_by_default(self, container: Container) -> None:
        assert container.extensions.allowlist == frozenset()
        assert container.extensions.allowed_capabilities == frozenset()
        assert container.extensions.active() == []

    def test_container_host_reads_the_allowlist_from_settings(self, settings: Any) -> None:
        from agent_core.bootstrap import build_container

        configured = settings.with_overrides(
            extension_allowlist=("demo",),
            extension_capabilities=("network",),
        )
        c = build_container(configured, env={})
        try:
            assert c.extensions.allowlist == frozenset({"demo"})
            assert c.extensions.allowed_capabilities == frozenset({ExtensionCapability.NETWORK})
            with pytest.raises(PermissionDeniedError):
                c.extensions.activate(_Extension(_manifest("other"), _Tool("other.read")))
        finally:
            c.close()
