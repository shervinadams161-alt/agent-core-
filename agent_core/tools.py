"""Tool governance and authorization (Scope D).

Tools are registered with an explicit argument schema and granted by tool
name to a caller principal. Strict authorization is on by default. Each
attempt is recorded in a bounded audit log; arguments are never logged.
Permission is checked at the time execution begins, so an already-running
handler is not interrupted by a subsequent revoke.
"""

from __future__ import annotations

import math
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

from agent_core.errors import AuthorizationError, NotFoundError, ValidationError
from agent_core.security import SecretRedactor, validate_identifier, validate_input


@dataclass
class Tool:
    name: str
    handler: Callable[[dict], str]
    description: str = ""
    # {argument_name: (type_or_tuple_of_types, required)}
    arg_schema: dict = field(default_factory=dict)


@dataclass(frozen=True)
class AuditEntry:
    tool: str
    caller: str
    allowed: bool
    reason: str


class ToolRegistry:
    def __init__(self, strict: bool = True, *, max_audit_entries: int = 10_000):
        if not isinstance(strict, bool):
            raise ValidationError("strict must be a boolean")
        if isinstance(max_audit_entries, bool) or not isinstance(max_audit_entries, int) or max_audit_entries < 1:
            raise ValidationError("max_audit_entries must be a positive integer")
        self._strict = strict
        self._max_audit_entries = max_audit_entries
        self._lock = threading.Lock()
        self._tools: dict[str, Tool] = {}
        self._grants: dict[str, set[str]] = {}
        self._audit: deque[AuditEntry] = deque(maxlen=max_audit_entries)

    def register(self, tool: Tool) -> None:
        if not isinstance(tool, Tool):
            raise ValidationError("tool must be a Tool instance")
        validate_identifier(tool.name, field="tool name")
        validate_input(tool.description, field="tool description", max_len=4096)
        if not callable(tool.handler):
            raise ValidationError("tool handler must be callable")
        if not isinstance(tool.arg_schema, dict):
            raise ValidationError("tool arg_schema must be a dict")
        normalized_schema = {}
        for arg_name, spec in tool.arg_schema.items():
            validate_identifier(arg_name, field="argument name")
            if not isinstance(spec, tuple) or len(spec) != 2:
                raise ValidationError(f"schema for {arg_name!r} must be (type, required)")
            arg_type, required = spec
            valid_types = arg_type if isinstance(arg_type, tuple) else (arg_type,)
            json_types = {str, int, float, bool, list, dict, type(None)}
            if not valid_types or any(t not in json_types for t in valid_types):
                raise ValidationError(f"schema for {arg_name!r} must use JSON-compatible types")
            if not isinstance(required, bool):
                raise ValidationError(f"required flag for {arg_name!r} must be a boolean")
            normalized_schema[arg_name] = (tuple(valid_types) if isinstance(arg_type, tuple) else arg_type, required)
        with self._lock:
            if tool.name in self._tools:
                raise ValidationError(f"tool {tool.name!r} already registered")
            # Keep a defensive copy so later caller mutation of Tool or its
            # schema cannot silently weaken validation after registration.
            self._tools[tool.name] = Tool(
                name=tool.name,
                handler=tool.handler,
                description=tool.description,
                arg_schema=normalized_schema,
            )

    def grant(self, caller: str, tool_name: str) -> None:
        validate_identifier(caller, field="caller")
        validate_identifier(tool_name, field="tool name")
        with self._lock:
            if tool_name not in self._tools:
                raise NotFoundError(f"unknown tool {tool_name!r}")
            self._grants.setdefault(caller, set()).add(tool_name)

    def revoke(self, caller: str, tool_name: str) -> None:
        validate_identifier(caller, field="caller")
        validate_identifier(tool_name, field="tool name")
        with self._lock:
            self._grants.get(caller, set()).discard(tool_name)

    def list_tools(self) -> list[str]:
        with self._lock:
            return sorted(self._tools)

    def audit_log(self) -> list[AuditEntry]:
        with self._lock:
            return list(self._audit)

    def _log(self, tool: str, caller: str, allowed: bool, reason: str) -> None:
        entry = AuditEntry(
            tool=SecretRedactor.redact(tool),
            caller=SecretRedactor.redact(caller),
            allowed=allowed,
            reason=SecretRedactor.redact(reason),
        )
        with self._lock:
            self._audit.append(entry)

    @staticmethod
    def _snapshot_json_value(value, *, depth: int, nodes: list[int]):
        nodes[0] += 1
        if nodes[0] > 10_000 or depth > 32:
            raise ValidationError("tool arguments exceed structural limits")
        if value is None or type(value) in (bool, int):
            return value
        if type(value) is float:
            if not math.isfinite(value):
                raise ValidationError("tool arguments must not contain NaN or infinity")
            return value
        if type(value) is str:
            nodes[1] += len(value)
            if nodes[1] > 1_000_000:
                raise ValidationError("tool arguments exceed the total size limit")
            return validate_input(value, field="tool argument", max_len=100_000)
        if type(value) is list:
            source = value.copy()
            if len(source) > 10_000:
                raise ValidationError("tool argument list is too large")
            return [ToolRegistry._snapshot_json_value(item, depth=depth + 1, nodes=nodes) for item in source]
        if type(value) is dict:
            source = value.copy()
            if len(source) > 10_000:
                raise ValidationError("tool argument object is too large")
            copied = {}
            for key, item in source.items():
                validate_input(key, field="tool argument key", max_len=1024)
                nodes[1] += len(key)
                if nodes[1] > 1_000_000:
                    raise ValidationError("tool arguments exceed the total size limit")
                copied[key] = ToolRegistry._snapshot_json_value(item, depth=depth + 1, nodes=nodes)
            return copied
        raise ValidationError(f"unsupported tool argument type {type(value).__name__}")

    def execute(self, tool_name: str, args: dict, *, caller: str = "anonymous") -> str:
        validate_identifier(tool_name, field="tool name")
        validate_identifier(caller, field="caller")
        if type(args) is not dict:
            self._log(tool_name, caller, False, "args must be a plain dict")
            raise ValidationError("args must be a plain dict")
        with self._lock:
            tool = self._tools.get(tool_name)
            granted = tool_name in self._grants.get(caller, set())
        if tool is None:
            self._log(tool_name, caller, False, "unknown tool")
            raise NotFoundError(f"unknown tool {tool_name!r}")
        if self._strict and not granted:
            self._log(tool_name, caller, False, "permission denied")
            raise AuthorizationError(f"caller {caller!r} lacks permission for {tool_name!r}")
        try:
            source = args.copy()
            if len(source) > 10_000:
                raise ValidationError("tool argument object is too large")
            arguments = {}
            nodes = [0, 0]
            for key, value in source.items():
                validate_input(key, field="tool argument key", max_len=1024)
                nodes[1] += len(key)
                if nodes[1] > 1_000_000:
                    raise ValidationError("tool arguments exceed the total size limit")
                arguments[key] = self._snapshot_json_value(value, depth=0, nodes=nodes)
        except ValidationError:
            self._log(tool_name, caller, False, "invalid argument structure")
            raise

        for arg_name, (arg_type, required) in tool.arg_schema.items():
            if arg_name not in arguments:
                if required:
                    self._log(tool_name, caller, False, f"missing arg {arg_name}")
                    raise ValidationError(f"missing required argument {arg_name!r}")
                continue
            value = arguments[arg_name]
            valid_types = arg_type if isinstance(arg_type, tuple) else (arg_type,)
            valid = isinstance(value, valid_types)
            # bool is a subclass of int in Python; don't silently authorize
            # booleans as integer tool arguments.
            if isinstance(value, bool) and int in valid_types and bool not in valid_types:
                valid = False
            if not valid:
                self._log(tool_name, caller, False, f"bad type for {arg_name}")
                expected = " or ".join(t.__name__ for t in valid_types)
                raise ValidationError(
                    f"argument {arg_name!r} must be {expected}, got {type(value).__name__}"
                )
            if isinstance(value, str):
                validate_input(value, field=f"argument {arg_name}", max_len=100_000)
        if tool.arg_schema:
            unexpected = set(arguments) - set(tool.arg_schema)
            if unexpected:
                self._log(tool_name, caller, False, "unexpected arguments")
                raise ValidationError(f"unexpected arguments: {sorted(unexpected)}")

        # No input values or handler output are copied to the audit trail.
        self._log(tool_name, caller, True, "authorized")
        result = tool.handler(arguments)
        if not isinstance(result, str):
            raise ValidationError("tool handler must return a string")
        validate_input(result, field="tool result", max_len=100_000)
        return result
