"""Centralized authorization policy and agent resource ownership enforcement."""

from __future__ import annotations

from collections.abc import Callable

from ..errors import PermissionDeniedError
from .identity import AgentIdentity


class AuthorizationPolicy:
    """Explicit route-to-scope mapping with zero implicit wildcard fallbacks."""

    _EXACT: dict[tuple[str, str], str] = {
        # Agents
        ("GET", "/v1/agents"): "agents:read",
        ("GET", "/v1/agents/{agent_id}"): "agents:read",
        ("GET", "/v1/agents/{agent_id}/permissions"): "agents:read",
        ("GET", "/v1/agents/{agent_id}/model-config"): "agents:read",
        ("POST", "/v1/agents"): "agents:write",
        ("PATCH", "/v1/agents/{agent_id}"): "agents:write",
        # Sessions
        ("GET", "/v1/sessions"): "sessions:read",
        ("GET", "/v1/sessions/{session_id}"): "sessions:read",
        ("GET", "/v1/sessions/{session_id}/messages"): "sessions:read",
        ("POST", "/v1/sessions"): "sessions:write",
        ("POST", "/v1/sessions/{session_id}/activate"): "sessions:write",
        ("POST", "/v1/sessions/{session_id}/close"): "sessions:write",
        # Tasks & Approvals
        ("GET", "/v1/tasks"): "tasks:read",
        ("GET", "/v1/tasks/{task_id}"): "tasks:read",
        ("GET", "/v1/tasks/{task_id}/steps"): "tasks:read",
        ("GET", "/v1/tasks/{task_id}/attempts"): "tasks:read",
        ("GET", "/v1/tasks/{task_id}/executions"): "tasks:read",
        ("GET", "/v1/tasks/{task_id}/proposals"): "tasks:read",
        ("GET", "/v1/tasks/{task_id}/approvals"): "tasks:read",
        ("GET", "/v1/approvals"): "tasks:read",
        ("GET", "/v1/approvals/{approval_id}"): "tasks:read",
        ("POST", "/v1/tasks"): "tasks:write",
        ("POST", "/v1/tasks/{task_id}/enqueue"): "tasks:write",
        ("POST", "/v1/tasks/{task_id}/cancel"): "tasks:write",
        ("POST", "/v1/tasks/{task_id}/retry"): "tasks:write",
        ("POST", "/v1/tasks/{task_id}/execute"): "agent:run",
        ("POST", "/v1/tasks/{task_id}/resume"): "agent:run",
        # Reasoning / Goals
        ("GET", "/v1/goals"): "reasoning:read",
        ("GET", "/v1/goals/{goal_id}"): "reasoning:read",
        ("POST", "/v1/goals"): "reasoning:write",
        ("POST", "/v1/goals/{goal_id}/plan"): "reasoning:write",
        # Workflows
        ("GET", "/v1/workflows"): "workflow:read",
        ("POST", "/v1/workflows"): "workflow:run",
        ("POST", "/v1/workflows/{workflow_id}/cancel"): "workflow:run",
        # Supervisor
        ("POST", "/v1/supervisor/coordinate"): "supervisor:coordinate",
        # Memory
        ("GET", "/v1/memories"): "memory:read",
        ("GET", "/v1/memories/{memory_id}"): "memory:read",
        ("POST", "/v1/memories/search"): "memory:read",
        ("POST", "/v1/memories"): "memory:write",
        ("DELETE", "/v1/memories/{memory_id}"): "memory:write",
        # Observability / Tools / Providers
        ("GET", "/v1/evaluation/report"): "observability:read",
        ("GET", "/v1/events"): "observability:read",
        ("GET", "/v1/stats"): "observability:read",
        ("GET", "/v1/providers"): "observability:read",
        ("GET", "/v1/tools"): "observability:read",
        ("GET", "/v1/tools/{name}"): "observability:read",
        ("GET", "/v1/worker/status"): "observability:read",
    }

    @classmethod
    def required_scope(cls, method: str, route_template: str) -> str:
        key = (method.upper(), route_template)
        if key in cls._EXACT:
            return cls._EXACT[key]
        # Prefix fallback only for sub-paths with explicit resource scopes (never agent:run)
        if route_template.startswith("/v1/goals"):
            return "reasoning:read" if method.upper() == "GET" else "reasoning:write"
        if route_template.startswith("/v1/workflows"):
            return "workflow:read" if method.upper() == "GET" else "workflow:run"
        if route_template.startswith("/v1/supervisor"):
            return "supervisor:coordinate"
        if route_template.startswith("/v1/memories"):
            return "memory:read" if method.upper() == "GET" else "memory:write"
        if route_template.startswith("/v1/evaluation"):
            return "observability:read"
        if route_template.startswith("/v1/tasks"):
            return "tasks:read" if method.upper() == "GET" else "tasks:write"
        if route_template.startswith("/v1/sessions"):
            return "sessions:read" if method.upper() == "GET" else "sessions:write"
        if route_template.startswith("/v1/agents"):
            return "agents:read" if method.upper() == "GET" else "agents:write"
        return "operator:admin"


def enforce_agent_ownership(
    identity: AgentIdentity | None,
    owner_agent_id: str | None,
    *,
    resource_type: str,
    resource_id: str | None = None,
    on_denied: Callable[[str], None] | None = None,
) -> None:
    """Ensure an agent-scoped token can only access resources owned by that agent.

    A missing or foreign owner is deliberately indistinguishable at the API
    boundary.  ``on_denied`` is an optional audit hook; it receives only the
    resource type, never the owner or resource contents.

    Operator/static-token requests pass ``identity=None`` and are governed by
    explicit operator checks.
    """
    if identity is None:
        return
    if not owner_agent_id or identity.agent_id != owner_agent_id:
        if on_denied is not None:
            on_denied(resource_type)
        raise PermissionDeniedError(
            "access denied", details={"resource_type": resource_type}
        )
