"""Tool contracts: specs, schemas, results and errors.

A tool is a pure, stateless callable with a declared JSON-schema-like input
schema.  Execution never raises across the interface: failures are returned as
:class:`ToolResult` with ``ok=False`` and a structured error, so callers have
one code path (see docs/SECURITY.md for the execution contract).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from ..errors import ValidationError


class RiskLevel(StrEnum):
    """How much harm a tool can do if it is misused.

    ``high`` and ``critical`` tools always require an explicit operator
    approval before execution, exactly like ``sensitive`` tools; the level is
    recorded on the approval so a decision can be audited in context.
    """

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


_RISK_ORDER: dict[RiskLevel, int] = {
    RiskLevel.LOW: 0,
    RiskLevel.MEDIUM: 1,
    RiskLevel.HIGH: 2,
    RiskLevel.CRITICAL: 3,
}


def risk_at_least(risk: RiskLevel, minimum: RiskLevel) -> bool:
    """True when ``risk`` is ``minimum`` or higher."""
    return _RISK_ORDER[risk] >= _RISK_ORDER[minimum]


def parse_risk(raw: Any) -> RiskLevel:
    """Coerce ``raw`` to a :class:`RiskLevel` (a string is accepted)."""
    if isinstance(raw, RiskLevel):
        return raw
    try:
        return RiskLevel(str(raw))
    except ValueError as exc:
        raise ValidationError(
            f"unknown risk level: {raw!r}",
            details={"field": "risk", "allowed": [level.value for level in RiskLevel]},
        ) from exc


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Declarative metadata for a tool.

    ``sensitive`` tools always require an explicit operator approval before
    execution, on top of the agent permission grant; so do tools whose
    ``risk`` is ``high`` or ``critical`` (see :attr:`requires_approval`).

    ``timeout_seconds`` bounds one invocation.  ``None`` means "no tool-level
    limit"; the registry default and the remaining task deadline still apply.
    A timed-out call is *contained* (its result is discarded), not preempted —
    see :meth:`agent_core.tools.registry.ToolRegistry.execute`.

    ``output_schema`` is enforced on every successful result when declared.
    """

    name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] = field(default_factory=dict)
    sensitive: bool = False
    version: str = "1.0"
    tags: tuple[str, ...] = ()
    timeout_seconds: float | None = None
    risk: RiskLevel = RiskLevel.LOW

    def __post_init__(self) -> None:
        object.__setattr__(self, "risk", parse_risk(self.risk))

    @property
    def requires_approval(self) -> bool:
        """True when an operator approval is mandatory for this tool."""
        return self.sensitive or risk_at_least(self.risk, RiskLevel.HIGH)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "sensitive": self.sensitive,
            "risk": self.risk.value,
            "requires_approval": self.requires_approval,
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
