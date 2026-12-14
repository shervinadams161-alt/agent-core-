"""Tool contracts: specs, schemas, results and errors.

A tool is a pure, stateless callable with a declared JSON-schema-like input
schema.  Execution never raises across the interface: failures are returned as
:class:`ToolResult` with ``ok=False`` and a structured error, so callers have
one code path (see docs/SECURITY.md for the execution contract).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Declarative metadata for a tool.

    ``sensitive`` tools always require an explicit operator approval before
    execution, on top of the agent permission grant.

    ``timeout_seconds`` bounds one invocation.  ``None`` means "no tool-level
    limit"; the registry default and the remaining task deadline still apply.
    A timed-out call is *contained* (its result is discarded), not preempted —
    see :meth:`agent_core.tools.registry.ToolRegistry.execute`.
    """

    name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] = field(default_factory=dict)
    sensitive: bool = False
    version: str = "1.0"
    tags: tuple[str, ...] = ()
    timeout_seconds: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "sensitive": self.sensitive,
            "version": self.version,
            "tags": list(self.tags),
            "timeout_seconds": self.timeout_seconds,
        }


@dataclass(frozen=True, slots=True)
class ToolContext:
    """Execution context passed to a tool; read-only by construction."""

    task_id: str
    agent_id: str
    session_id: str
    trace_id: str | None = None


@dataclass(frozen=True, slots=True)
class ToolResult:
    """Result contract for tool execution."""

    ok: bool
    output: dict[str, Any] | None = None
    error: dict[str, Any] | None = None

    @classmethod
    def success(cls, output: dict[str, Any]) -> ToolResult:
        return cls(ok=True, output=output, error=None)

    @classmethod
    def failure(cls, code: str, message: str, **details: Any) -> ToolResult:
        error: dict[str, Any] = {"code": code, "message": message}
        if details:
            error["details"] = details
        return cls(ok=False, output=None, error=error)

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "output": self.output, "error": self.error}


class ToolError(Exception):
    """Raised inside a tool implementation to return a structured failure."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


@runtime_checkable
class Tool(Protocol):
    @property
    def spec(self) -> ToolSpec: ...

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult: ...
