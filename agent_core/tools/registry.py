"""Tool registry: registration, lookup, enable state, schema access and safe execution.

The registry performs no permission checks itself — permissions are a separate
boundary (:mod:`agent_core.permissions`).  The runtime composes the two:
permission decision -> (optional approval) -> schema validation -> execution.

Two controls live here because they are properties of the tool, not of a
caller: the **enable state** (a disabled tool can be looked up but never
executed) and **output validation** against the declared ``output_schema``.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Mapping
from typing import Any

from ..errors import (
    ConflictError,
    ToolExecutionError,
    ToolNotFoundError,
    ValidationError,
)
from .base import Tool, ToolContext, ToolError, ToolResult, ToolSpec
from .validation import validate_arguments


class ToolRegistry:
    """Thread-safe tool registry with bounded execution.

    ``default_timeout_seconds`` applies to every tool that does not declare its
    own ``spec.timeout_seconds``; ``None`` (the default) disables the registry
    default so existing callers keep unbounded behaviour.

    The enable state is process-local: a disabled tool stays registered and
    discoverable but :meth:`execute` refuses it with ``tool_disabled``.
    """

    def __init__(self, *, default_timeout_seconds: float | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        self._disabled: set[str] = set()
        self._execution_capabilities: dict[str, set[str]] = {}
        self._lock = threading.RLock()
        self.default_timeout_seconds = default_timeout_seconds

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
            self._disabled.discard(name)

    def has(self, name: str) -> bool:
        with self._lock:
            return name in self._tools

    def is_enabled(self, name: str) -> bool:
        """True when the tool is registered and not disabled (unknown → False)."""
        with self._lock:
            return name in self._tools and name not in self._disabled

    def set_enabled(self, name: str, *, enabled: bool) -> bool:
        """Enable or disable a registered tool; True when the state changed."""
        with self._lock:
            if name not in self._tools:
                raise ToolNotFoundError(f"tool not found: {name}", details={"tool": name})
            if name in self._disabled:
                if enabled:
                    self._disabled.discard(name)
                    return True
                return False
            if enabled:
                return False
            self._disabled.add(name)
            return True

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

    def effective_timeout(self, name: str) -> float | None:
        """Tool-declared timeout, else the registry default, else ``None``."""
        spec = self.spec(name)
        if spec.timeout_seconds is not None:
            return float(spec.timeout_seconds)
        if self.default_timeout_seconds is not None:
            return float(self.default_timeout_seconds)
        return None

    def _grant_execution(self, name: str) -> str:
        """Internal runtime capability issuer; never expose the token to a tool."""
        token = uuid.uuid4().hex
        with self._lock:
            self._execution_capabilities.setdefault(name, set()).add(token)
        return token

    def _consume_execution(self, name: str, token: str | None) -> bool:
        if not token:
            return False
        with self._lock:
            capabilities = self._execution_capabilities.get(name)
            if not capabilities or token not in capabilities:
                return False
            capabilities.remove(token)
            if not capabilities:
                self._execution_capabilities.pop(name, None)
            return True

    def execute(
        self,
        name: str,
        arguments: Mapping[str, Any],
        context: ToolContext,
        *,
        timeout_seconds: float | None = None,
        execution_capability: str | None = None,
    ) -> tuple[ToolResult, float]:
        """Validate and execute a tool.

        Returns ``(result, duration_ms)``.  Argument validation failures and
        tool-raised :class:`ToolError` become structured failure results;
        unexpected exceptions become ``internal_tool_error``.  The registry
        never raises for tool-level failures, so every execution is recordable.
        A disabled tool fails with ``tool_disabled``; a successful result that
        does not match the declared ``output_schema`` fails with
        ``invalid_output``.

        With ``timeout_seconds`` (or a registry ``default_timeout_seconds``)
        the call runs on a dedicated daemon thread and a call that outlives the
        deadline returns a ``tool_timeout`` failure.  Python cannot preempt a
        thread: the late result is discarded, and the tool must be written to
        tolerate that.  Without any timeout the tool runs inline on the calling
        thread.
        """
        tool = self.get(name)
        spec = tool.spec
        if not self.is_enabled(name):
            return (
                ToolResult.failure("tool_disabled", f"tool {name} is disabled", tool=name),
                0.0,
            )
        if spec.requires_approval and not self._consume_execution(name, execution_capability):
            return (
                ToolResult.failure(
                    "approval_required",
                    "sensitive tool execution requires the governed runtime capability",
                    tool=name,
                ),
                0.0,
            )
        try:
            validate_arguments(spec.input_schema, dict(arguments))
        except ValidationError as exc:
            return (
                ToolResult.failure("invalid_arguments", exc.message, **exc.details),
                0.0,
            )

        if timeout_seconds is None:
            timeout_seconds = self.default_timeout_seconds
        started = time.perf_counter()
        if timeout_seconds is None:
            outcome: tuple[ToolResult, float] | None = None
            try:
                result = tool.execute(arguments, context)
            except ToolError as exc:
                duration = (time.perf_counter() - started) * 1000.0
                outcome = (ToolResult.failure(exc.code, exc.message, **exc.details), duration)
            except Exception as exc:
                duration = (time.perf_counter() - started) * 1000.0
                outcome = (
                    ToolResult.failure(
                        "internal_tool_error",
                        f"tool {name} raised an unexpected error",
                        error_type=type(exc).__name__,
                    ),
                    duration,
                )
            if outcome is not None:
                return outcome
            duration = (time.perf_counter() - started) * 1000.0
        else:
            result, duration = self._execute_bounded(
                tool, name, arguments, context, timeout_seconds
            )

        if not isinstance(result, ToolResult):
            raise ToolExecutionError(
                f"tool {name} returned a non-ToolResult value",
                details={"tool": name},
            )
        if result.ok and spec.output_schema:
            try:
                validate_arguments(spec.output_schema, result.output)
            except ValidationError as exc:
                # The details carry the offending path, never the output itself.
                return (
                    ToolResult.failure(
                        "invalid_output",
                        f"tool {name} returned output that does not match its declared schema",
                        tool=name,
                        **exc.details,
                    ),
                    duration,
                )
        return result, duration

    def _execute_bounded(
        self,
        tool: Tool,
        name: str,
        arguments: Mapping[str, Any],
        context: ToolContext,
        timeout_seconds: float,
    ) -> tuple[Any, float]:
        """Run ``tool.execute`` on a daemon thread and wait at most ``timeout_seconds``."""
        started = time.perf_counter()
        deadline = max(0.0, float(timeout_seconds))
        box: dict[str, Any] = {}

        def runner() -> None:
            try:
                box["result"] = tool.execute(arguments, context)
            except BaseException as exc:  # re-raised / normalized on the caller thread
                box["error"] = exc

        thread = threading.Thread(target=runner, name=f"tool:{name}", daemon=True)
        thread.start()
        thread.join(deadline)
        duration = (time.perf_counter() - started) * 1000.0
        if thread.is_alive():
            return (
                ToolResult.failure(
                    "tool_timeout",
                    f"tool {name} exceeded its {deadline:.3f}s timeout",
                    timeout_seconds=deadline,
                ),
                duration,
            )
        if "error" in box:
            exc = box["error"]
            if isinstance(exc, ToolError):
                return ToolResult.failure(exc.code, exc.message, **exc.details), duration
            if isinstance(exc, Exception):
                return (
                    ToolResult.failure(
                        "internal_tool_error",
                        f"tool {name} raised an unexpected error",
                        error_type=type(exc).__name__,
                    ),
                    duration,
                )
            raise exc
        return box.get("result"), duration
