"""Extension interface for tools that are not built in.

An extension is a named, versioned bundle of tools that declares the
capabilities it needs (``filesystem``, ``network``, ``browser``, ``terminal``,
``external_service``, ``memory``).  :class:`ExtensionHost` activates an
extension only when

* its name is on the explicit allowlist (``AGENT_CORE_EXTENSION_ALLOWLIST``);
* every capability it declares is allowed
  (``AGENT_CORE_EXTENSION_CAPABILITIES``; empty by default);
* its tool names are namespaced under the extension name, so an extension can
  never shadow a built-in tool;
* every tool it provides is **forced sensitive** with a risk of at least
  ``high`` — whatever the extension declares, an operator approval is
  mandatory for each invocation.

Activation and deactivation are audited (``extension.activated`` /
``extension.deactivated``).  No extension is shipped with this repository: the
host is the contract future adapters (browser, filesystem, terminal, external
services) must go through.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from ..clock import Clock, SystemClock
from ..errors import ConflictError, PermissionDeniedError, ValidationError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from .base import RiskLevel, Tool, ToolContext, ToolResult, ToolSpec, risk_at_least
from .registry import ToolRegistry

_EXTENSION_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_MAX_VERSION_LENGTH = 32


class ExtensionCapability(StrEnum):
    FILESYSTEM = "filesystem"
    NETWORK = "network"
    BROWSER = "browser"
    TERMINAL = "terminal"
    EXTERNAL_SERVICE = "external_service"
    MEMORY = "memory"


def parse_capability(raw: Any) -> ExtensionCapability:
    if isinstance(raw, ExtensionCapability):
        return raw
    try:
        return ExtensionCapability(str(raw))
    except ValueError as exc:
        raise ValidationError(
            f"unknown extension capability: {raw!r}",
            details={
                "field": "capabilities",
                "allowed": [capability.value for capability in ExtensionCapability],
            },
        ) from exc


@dataclass(frozen=True, slots=True)
class ExtensionManifest:
    """What an extension is and what it needs."""

    name: str
    version: str
    description: str = ""
    capabilities: frozenset[ExtensionCapability] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _EXTENSION_NAME_RE.match(self.name):
            raise ValidationError(
                "extension name must match ^[a-z0-9][a-z0-9_.-]{0,63}$",
                details={"field": "name"},
            )
        if (
            not isinstance(self.version, str)
            or not self.version.strip()
            or len(self.version) > _MAX_VERSION_LENGTH
        ):
            raise ValidationError(
                f"extension version must be a non-empty string of at most "
                f"{_MAX_VERSION_LENGTH} chars",
                details={"field": "version"},
            )
        if not isinstance(self.description, str):
            raise ValidationError(
                "extension description must be a string", details={"field": "description"}
            )
        try:
            capabilities = frozenset(parse_capability(item) for item in self.capabilities)
        except TypeError as exc:
            raise ValidationError(
                "extension capabilities must be a collection", details={"field": "capabilities"}
            ) from exc
        object.__setattr__(self, "capabilities", capabilities)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "capabilities": sorted(capability.value for capability in self.capabilities),
        }


@runtime_checkable
class ToolExtension(Protocol):
    @property
    def manifest(self) -> ExtensionManifest: ...

    def tools(self) -> Sequence[Tool]: ...


class _ExtensionTool:
    """Proxy that forces the approval gate on an extension tool."""

    __slots__ = ("_spec", "_tool")

    def __init__(self, tool: Tool) -> None:
        self._tool = tool
        spec = tool.spec
        risk = spec.risk if risk_at_least(spec.risk, RiskLevel.HIGH) else RiskLevel.HIGH
        self._spec = replace(spec, sensitive=True, risk=risk)

    @property
    def spec(self) -> ToolSpec:
        return self._spec

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        return self._tool.execute(arguments, context)


class ExtensionHost:
    """Allowlist-enforcing host that activates extensions into a registry."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        events: EventBus,
        allowlist: Collection[str] = (),
        allowed_capabilities: Collection[ExtensionCapability | str] = (),
        clock: Clock | None = None,
    ) -> None:
        self._registry = registry
        self._events = events
        self._clock = clock or SystemClock()
        self._allowlist = frozenset(allowlist)
        self._allowed_capabilities = frozenset(
            parse_capability(item) for item in allowed_capabilities
        )
        self._active: dict[str, tuple[ExtensionManifest, tuple[str, ...]]] = {}

    @property
    def allowlist(self) -> frozenset[str]:
        return self._allowlist

    @property
    def allowed_capabilities(self) -> frozenset[ExtensionCapability]:
        return self._allowed_capabilities

    def is_active(self, name: str) -> bool:
        return name in self._active

    def active(self) -> list[ExtensionManifest]:
        return [manifest for manifest, _ in self._active.values()]

    def tools_of(self, name: str) -> tuple[str, ...]:
        entry = self._active.get(name)
        return entry[1] if entry else ()

    def activate(
        self,
        extension: ToolExtension,
        *,
        actor: str = "bootstrap",
        trace_id: str | None = None,
    ) -> ExtensionManifest:
        """Register an extension's tools after every allowlist check passes."""
        manifest = extension.manifest
        if not isinstance(manifest, ExtensionManifest):
            raise ValidationError(
                "extension must expose an ExtensionManifest", details={"field": "manifest"}
            )
        if manifest.name not in self._allowlist:
            raise PermissionDeniedError(
                f"extension {manifest.name} is not on the allowlist",
                details={"extension": manifest.name, "reason": "extension_not_allowed"},
            )
        denied = sorted(
            capability.value
            for capability in manifest.capabilities
            if capability not in self._allowed_capabilities
        )
        if denied:
            raise PermissionDeniedError(
                f"extension {manifest.name} declares capabilities that are not allowed: "
                f"{', '.join(denied)}",
                details={
                    "extension": manifest.name,
                    "reason": "capability_not_allowed",
                    "capabilities": denied,
                },
            )
        if manifest.name in self._active:
            raise ConflictError(
                f"extension already active: {manifest.name}",
                details={"extension": manifest.name},
            )

        tools = list(extension.tools())
        if not tools:
            raise ValidationError(
                "extension must provide at least one tool", details={"extension": manifest.name}
            )
        registered: list[str] = []
        try:
            for tool in tools:
                name = tool.spec.name
                if not name.startswith(f"{manifest.name}."):
                    raise ValidationError(
                        f"extension tool {name} must be namespaced under {manifest.name}.",
                        details={"extension": manifest.name, "tool": name},
                    )
                self._registry.register(_ExtensionTool(tool))
                registered.append(name)
        except Exception:
            for name in registered:  # all-or-nothing
                self._registry.unregister(name)
            raise

        self._active[manifest.name] = (manifest, tuple(registered))
        self._events.emit(
            Event(
                event_type=EventType.EXTENSION_ACTIVATED,
                aggregate_type="extension",
                aggregate_id=manifest.name,
                payload={
                    "name": manifest.name,
                    "version": manifest.version,
                    "capabilities": sorted(c.value for c in manifest.capabilities),
                    "tools": list(registered),
                    "actor": actor,
                },
                trace_id=trace_id,
                occurred_at=self._clock.now(),
            )
        )
        return manifest

    def deactivate(
        self, name: str, *, actor: str = "operator", trace_id: str | None = None
    ) -> tuple[str, ...]:
        """Unregister an extension's tools; returns the tool names removed."""
        entry = self._active.pop(name, None)
        if entry is None:
            raise ConflictError(f"extension is not active: {name}", details={"extension": name})
        manifest, tool_names = entry
        for tool_name in tool_names:
            self._registry.unregister(tool_name)
        self._events.emit(
            Event(
                event_type=EventType.EXTENSION_DEACTIVATED,
                aggregate_type="extension",
                aggregate_id=name,
                payload={"name": name, "tools": list(tool_names), "actor": actor},
                trace_id=trace_id,
                occurred_at=self._clock.now(),
            )
        )
        return tool_names


__all__ = [
    "ExtensionCapability",
    "ExtensionHost",
    "ExtensionManifest",
    "ToolExtension",
    "parse_capability",
]
