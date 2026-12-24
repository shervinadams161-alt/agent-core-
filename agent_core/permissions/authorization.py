"""Centralized authorization policy and agent resource ownership enforcement."""

from __future__ import annotations

from collections.abc import Callable

from ..errors import PermissionDeniedError
from .identity import AgentIdentity


class AuthorizationPolicy:
    """Explicit route-to-scope mapping with zero implicit wildcard fallbacks."""

    _EXACT: dict[tuple[str, str], str] = {
        # Agents
        ("POST", "/v1/agents"): "agents:write",
        ("GET", "/v1/agents"): "agents:read",
        ("GET", "/v1/agents/{agent_id}"): "agents:read",
        ("GET", "/v1/agents/{agent_id}/configuration"): "agents:read",
        ("GET", "/v1/agents/{agent_id}/health"): "agents:read",
        ("GET", "/v1/agents/{agent_id}/lifecycle"): "agents:read",
        ("GET", "/v1/agents/{agent_id}/memories"): "agents:read",
        ("POST", "/v1/agents/{agent_id}/initialize"): "agents:write",
        ("POST", "/v1/agents/{agent_id}/status"): "agents:write",
        ("POST", "/v1/agents/{agent_id}/shutdown"): "agents:write",
        ("PUT", "/v1/agents/{agent_id}/permissions"): "agents:write",
        ("PUT", "/v1/agents/{agent_id}/model-config"): "agents:write",
        # Sessions
        ("GET", "/v1/sessions"): "sessions:read",
        ("GET", "/v1/sessions/{session_id}"): "sessions:read",
        ("GET", "/v1/sessions/{session_id}/messages"): "sessions:read",
        ("POST", "/v1/sessions"): "sessions:write",
        ("POST", "/v1/sessions/expire"): "sessions:write",
        ("POST", "/v1/sessions/{session_id}/activate"): "sessions:write",
        ("POST", "/v1/sessions/{session_id}/idle"): "sessions:write",
        ("POST", "/v1/sessions/{session_id}/close"): "sessions:write",
        ("POST", "/v1/sessions/{session_id}/fail"): "sessions:write",
        # Tasks & Approvals
        ("GET", "/v1/tasks"): "tasks:read",
        ("GET", "/v1/tasks/{task_id}"): "tasks:read",
        ("GET", "/v1/tasks/{task_id}/history"): "tasks:read",
        ("GET", "/v1/tasks/{task_id}/steps"): "tasks:read",
        ("GET", "/v1/tasks/{task_id}/attempts"): "tasks:read",
        ("GET", "/v1/approvals"): "tasks:read",
        ("GET", "/v1/approvals/{approval_id}"): "tasks:read",
        ("POST", "/v1/tasks"): "tasks:write",
        ("POST", "/v1/tasks/recover"): "tasks:write",
        ("POST", "/v1/tasks/{task_id}/cancel"): "tasks:write",
        ("POST", "/v1/tasks/{task_id}/retry"): "tasks:write",
        ("POST", "/v1/approvals/{approval_id}/decision"): "operator:admin",
        ("POST", "/v1/tokens/revoke"): "operator:admin",
        ("GET", "/v1/tokens/revocations"): "operator:admin",
        ("POST", "/v1/tasks/{task_id}/execute"): "agent:run",
        ("POST", "/v1/tasks/{task_id}/resume"): "agent:run",
        # Reasoning / Goals
        ("GET", "/v1/goals"): "reasoning:read",
        ("POST", "/v1/goals"): "reasoning:write",
        ("POST", "/v1/goals/{goal_id}/plan"): "reasoning:write",
        # Durable reasoning lifecycle sessions
        ("POST", "/v1/reasoning/sessions"): "reasoning:write",
        ("GET", "/v1/reasoning/sessions"): "reasoning:read",
        ("GET", "/v1/reasoning/sessions/{session_id}"): "reasoning:read",
        ("POST", "/v1/reasoning/sessions/{session_id}/continue"): "reasoning:write",
        ("POST", "/v1/reasoning/sessions/{session_id}/clarify"): "reasoning:write",
        ("POST", "/v1/reasoning/sessions/{session_id}/approve"): "operator:admin",
        ("POST", "/v1/reasoning/sessions/{session_id}/cancel"): "reasoning:write",
        ("POST", "/v1/reasoning/sessions/{session_id}/recover"): "reasoning:write",
        ("GET", "/v1/reasoning/sessions/{session_id}/tools"): "reasoning:read",
        ("GET", "/v1/reasoning/sessions/{session_id}/iterations"): "reasoning:read",
        ("GET", "/v1/reasoning/sessions/{session_id}/events"): "reasoning:read",
        ("GET", "/v1/reasoning/sessions/{session_id}/budget"): "reasoning:read",
        ("GET", "/v1/reasoning/sessions/{session_id}/progress"): "reasoning:read",
        # Distributed worker node management and dispatch
        ("POST", "/v1/nodes/register"): "operator:admin",
        ("POST", "/v1/nodes/heartbeat"): "missions:write",
        ("POST", "/v1/nodes/capacity"): "operator:admin",
        ("POST", "/v1/nodes/dispatch"): "missions:write",
        ("POST", "/v1/nodes/ack"): "missions:write",
        ("POST", "/v1/nodes/lease/renew"): "missions:write",
        ("POST", "/v1/nodes/complete"): "missions:write",
        ("POST", "/v1/nodes/fail"): "missions:write",
        ("POST", "/v1/nodes/disconnect"): "missions:write",
        ("GET", "/v1/nodes/health"): "operator:admin",
        # Multi-step plans
        ("GET", "/v1/plans"): "reasoning:read",
        ("GET", "/v1/plans/{plan_id}"): "reasoning:read",
        ("POST", "/v1/plans"): "reasoning:write",
        ("POST", "/v1/plans/{plan_id}/execute"): "reasoning:write",
        ("POST", "/v1/plans/{plan_id}/revise"): "reasoning:write",
        ("POST", "/v1/plans/{plan_id}/cancel"): "reasoning:write",
        ("GET", "/v1/plans/{plan_id}/graph"): "reasoning:read",
        ("GET", "/v1/plans/{plan_id}/steps"): "reasoning:read",
        ("POST", "/v1/plans/{plan_id}/replan"): "reasoning:write",
        ("POST", "/v1/plans/{plan_id}/recover"): "reasoning:write",
        # Workflows
        ("GET", "/v1/workflows"): "workflow:read",
        ("POST", "/v1/workflows"): "workflow:run",
        ("POST", "/v1/workflows/{workflow_id}/cancel"): "workflow:run",
        # Supervisor
        ("POST", "/v1/supervisor/coordinate"): "supervisor:coordinate",
        ("GET", "/v1/supervisor/roster"): "supervisor:coordinate",
        # Mission 5: operator-driven missions (require_operator in the handlers).
        ("POST", "/v1/missions"): "supervisor:coordinate",
        ("GET", "/v1/missions/{mission_id}"): "supervisor:coordinate",
        ("POST", "/v1/missions/{mission_id}/run"): "supervisor:coordinate",
        ("POST", "/v1/missions/{mission_id}/cancel"): "supervisor:coordinate",
        ("GET", "/v1/missions/{mission_id}/requests"): "supervisor:coordinate",
        ("GET", "/v1/missions/{mission_id}/requests/{request_id}/history"): "supervisor:coordinate",
        ("POST", "/v1/missions/{mission_id}/requests/{request_id}/answer"): "supervisor:coordinate",
        ("POST", "/v1/missions/{mission_id}/requests/{request_id}/cancel"): "supervisor:coordinate",
        # Mission 5: external worker reports (agent tokens only, bound to the assigned agent).
        ("GET", "/v1/missions/{mission_id}/steps/{step_id}/assignment"): "mission:work",
        ("POST", "/v1/missions/{mission_id}/steps/{step_id}/result"): "mission:work",
        ("POST", "/v1/missions/{mission_id}/steps/{step_id}/clarifications"): "mission:work",
        ("POST", "/v1/missions/{mission_id}/steps/{step_id}/handoffs"): "mission:work",
        ("POST", "/v1/missions/{mission_id}/steps/{step_id}/heartbeat"): "mission:work",
        ("GET", "/v1/mission-scheduler"): "supervisor:coordinate",
        ("GET", "/v1/missions/report"): "supervisor:coordinate",
        # Mission 5: approval lifecycle.
        ("GET", "/v1/approvals/{approval_id}/history"): "tasks:read",
        ("POST", "/v1/approvals/{approval_id}/cancel"): "operator:admin",
        ("POST", "/v1/approvals/{approval_id}/revoke"): "operator:admin",
        ("POST", "/v1/approvals/expire"): "operator:admin",
        # Peer collaboration. Participation, state, deadlines, and rate limits are enforced by the
        # bus; these scopes gate the route, and the handlers never accept a caller-chosen role.
        ("POST", "/v1/conversations"): "supervisor:coordinate",
        ("GET", "/v1/conversations/{conversation_id}"): "conversation:read",
        ("POST", "/v1/conversations/{conversation_id}/close"): "supervisor:coordinate",
        ("POST", "/v1/conversations/{conversation_id}/messages"): "conversation:write",
        ("GET", "/v1/conversations/{conversation_id}/messages"): "conversation:read",
        ("POST", "/v1/conversations/{conversation_id}/handoffs"): "conversation:write",
        ("POST", "/v1/artifacts/{artifact_id}/grants"): "artifact:share",
        ("DELETE", "/v1/artifacts/{artifact_id}/grants/{agent_id}"): "artifact:share",
        ("GET", "/v1/artifacts/{artifact_id}"): "artifact:read",
        ("GET", "/v1/artifacts/{artifact_id}/content"): "artifact:read",
        # Memory
        ("GET", "/v1/memories"): "memory:read",
        ("GET", "/v1/memories/{memory_id}"): "memory:read",
        ("POST", "/v1/memories"): "memory:write",
        ("PATCH", "/v1/memories/{memory_id}"): "memory:write",
        ("DELETE", "/v1/memories/{memory_id}"): "memory:write",
        # Scoped knowledge ingestion, retrieval and research
        ("GET", "/v1/agents/{agent_id}/knowledge/documents/{document_id}"): "knowledge:read",
        ("GET", "/v1/agents/{agent_id}/knowledge/search"): "knowledge:read",
        ("GET", "/v1/agents/{agent_id}/knowledge/research/{plan_id}"): "knowledge:read",
        (
            "GET",
            "/v1/agents/{agent_id}/knowledge/research/{plan_id}/evidence-plan",
        ): "knowledge:read",
        ("POST", "/v1/agents/{agent_id}/knowledge/answer"): "knowledge:read",
        ("POST", "/v1/agents/{agent_id}/knowledge/documents"): "knowledge:write",
        ("POST", "/v1/agents/{agent_id}/knowledge/research"): "knowledge:write",
        ("POST", "/v1/agents/{agent_id}/knowledge/research/{plan_id}/evidence"): "knowledge:write",
        ("POST", "/v1/agents/{agent_id}/knowledge/research/{plan_id}/claims"): "knowledge:write",
        (
            "POST",
            "/v1/agents/{agent_id}/knowledge/research/{plan_id}/questions/{question_id}/status",
        ): "knowledge:write",
        # Chat (Control Panel synchronous turn; static bearer or this scope)
        ("POST", "/v1/chat"): "chat:write",
        # Observability / Tools / Providers
        ("GET", "/v1/evaluation/report"): "observability:read",
        ("GET", "/v1/events"): "observability:read",
        ("GET", "/v1/providers"): "observability:read",
        ("GET", "/v1/tools"): "observability:read",
        ("GET", "/v1/tools/{name}"): "observability:read",
        # Operator-only endpoints (the static operator token or an operator:admin scope)
        ("GET", "/v1/audit"): "operator:admin",
        ("PATCH", "/v1/tools/{name}"): "operator:admin",
        ("POST", "/v1/tokens"): "operator:admin",
        # Meta / operational endpoints: static bearer token or operator:admin scope
        ("GET", "/v1/docs"): "operator:admin",
        ("GET", "/v1/openapi.json"): "operator:admin",
        ("GET", "/v1/config"): "operator:admin",
        ("GET", "/v1/metrics"): "operator:admin",
        ("GET", "/v1/metrics/prometheus"): "operator:admin",
        ("GET", "/v1/diagnostics"): "operator:admin",
        ("POST", "/v1/budget/reset"): "operator:admin",
        ("GET", "/v1/budget/report"): "operator:admin",
        ("PUT", "/v1/budget/scopes/{scope_key}"): "operator:admin",
        ("GET", "/v1/queue"): "operator:admin",
        ("GET", "/v1/worker"): "operator:admin",
        ("POST", "/v1/worker/start"): "operator:admin",
        ("POST", "/v1/worker/stop"): "operator:admin",
        ("GET", "/v1/models"): "operator:admin",
        ("POST", "/v1/models/route"): "operator:admin",
        ("GET", "/v1/traces"): "operator:admin",
    }

    @classmethod
    def required_scope(cls, method: str, route_template: str) -> str:
        key = (method.upper(), route_template)
        if key in cls._EXACT:
            return cls._EXACT[key]
        # Prefix fallback only for sub-paths with explicit resource scopes (never agent:run)
        if route_template.startswith("/v1/goals"):
            return "reasoning:read" if method.upper() == "GET" else "reasoning:write"
        if route_template.startswith("/v1/plans"):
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
        raise PermissionDeniedError("access denied", details={"resource_type": resource_type})
