"""Canonical identity for approval-bound delegated work.

The legacy ``Approval.arguments`` field remains the exact arguments for canonical
 tool calls.  Delegated work additionally needs a binding document so a decision
cannot be moved to another mission, step, agent, tool, or payload.  This module
keeps construction and comparison in one place for the gate and durable dispatcher.
"""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from ..permissions.policy import arguments_equal


def _value(step: Any, name: str, default: Any = None) -> Any:
    if isinstance(step, Mapping):
        return step.get(name, default)
    return getattr(step, name, default)


def _plain(value: Any) -> Any:
    """Copy JSON-like containers without retaining mapping proxies."""
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return deepcopy(value)


def legacy_delegation_arguments(mission_id: str, step_id: str) -> dict[str, str]:
    """The old lookup shape, retained for read compatibility with existing clients."""
    return {"mission_id": mission_id, "step_id": step_id}


def delegation_binding(
    step: Any,
    *,
    mission_id: str,
    agent_id: str,
    tool_name: str | None = None,
    arguments: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the complete identity that one approval authorizes.

    ``arguments`` defaults to the complete delegated payload.  Callers with a
    nested tool contract may supply the resolved tool argument mapping explicitly;
    the payload is still retained in the binding through ``payload`` so no routing
    or revision input can change unnoticed.
    """
    payload = _plain(dict(_value(step, "payload", {}) or {}))
    capability = str(_value(step, "required_capability", "") or "")
    actual_tool = tool_name or _value(step, "required_tool") or payload.get("tool")
    if not isinstance(actual_tool, str) or not actual_tool.strip():
        actual_tool = f"delegate:{capability}"
    actual_arguments = _plain(dict(arguments)) if arguments is not None else _plain(payload)
    return {
        "mission_id": mission_id,
        "step_id": str(_value(step, "step_id")),
        "agent_id": agent_id,
        "tool": actual_tool,
        "arguments": actual_arguments,
        "payload": payload,
    }


def binding_matches(expected: Mapping[str, Any] | None, actual: Mapping[str, Any] | None) -> bool:
    """Structural, type-strict comparison shared by gate and dispatch validation."""
    return arguments_equal(expected, actual)


__all__ = [
    "binding_matches",
    "delegation_binding",
    "legacy_delegation_arguments",
]
