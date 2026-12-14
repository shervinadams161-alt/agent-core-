"""Tool registry: registration, lookup, schema access and safe execution.

The registry performs no permission checks itself — permissions are a separate
boundary (:mod:`agent_core.permissions`).  The runtime composes the two:
permission decision -> (optional approval) -> schema validation -> execution.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from typing import Any

from ..errors import ConflictError, ToolExecutionError, ToolNotFoundError
from .base import Tool, ToolContext, ToolError, ToolResult, ToolSpec
from .validation import validate_arguments


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        self._lock = threading.RLock()

    def register(self, tool: Tool) -> ToolSpec:
        """Register a tool; the spec name must be unique."""
        spec = tool.spec
        with self._lock:
            if spec.name in self._tools:
                raise ConflictError(f"tool already registered: {spec.name}")
            self._tools[spec.name] = tool
        return spec

    def unregister(self, name: str) -> None:
        with self._lock:
            self._tools.pop(name, None)

    def has(self, name: str) -> bool:
        with self._lock:
            return name in self._tools

    def get(self, name: str) -> Tool:
        with self._lock:
            tool = self._tools.get(name)
        if tool is None:
            raise ToolNotFoundError(f"tool not found: {name}", details={"tool": name})
        return tool

    def spec(self, name: str) -> ToolSpec:
        return self.get(name).spec

    def list_specs(self) -> list[ToolSpec]:
        with self._lock:
            return sorted((t.spec for t in self._tools.values()), key=lambda s: s.name)

    def validate(self, name: str, arguments: Mapping[str, Any]) -> None:
        spec = self.spec(name)
        validate_arguments(
            spec.input_schema, dict(arguments) if not isinstance(arguments, dict) else arguments
        )

    def execute(
        self, name: str, arguments: Mapping[str, Any], context: ToolContext
    ) -> tuple[ToolResult, float]:
        """Validate and execute a tool.

        Returns ``(result, duration_ms)``.  Argument validation failures and
        tool-raised :class:`ToolError` become structured failure results;
        unexpected exceptions become ``internal_tool_error``.  The registry
        never raises for tool-level failures, so every execution is recordable.
        """
        tool = self.get(name)
        spec = tool.spec
        try:
            validate_arguments(spec.input_schema, dict(arguments))
        except Exception as exc:  # ValidationError from the validator
            from ..errors import ValidationError

            if isinstance(exc, ValidationError):
                return (
                    ToolResult.failure("invalid_arguments", exc.message, **exc.details),
                    0.0,
                )
            raise

        started = time.perf_counter()
        try:
            result = tool.execute(arguments, context)
        except ToolError as exc:
            duration = (time.perf_counter() - started) * 1000.0
            return ToolResult.failure(exc.code, exc.message, **exc.details), duration
        except Exception as exc:
            duration = (time.perf_counter() - started) * 1000.0
            return (
                ToolResult.failure(
                    "internal_tool_error",
                    f"tool {name} raised an unexpected error",
                    error_type=type(exc).__name__,
                ),
                duration,
            )
        duration = (time.perf_counter() - started) * 1000.0
        if not isinstance(result, ToolResult):
            raise ToolExecutionError(
                f"tool {name} returned a non-ToolResult value",
                details={"tool": name},
            )
        return result, duration
