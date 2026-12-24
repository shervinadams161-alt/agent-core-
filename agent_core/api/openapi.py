"""Declarative route table and the OpenAPI document generated from it.

:data:`ROUTES` is the single description of the HTTP surface: every route the
router registers has exactly one :class:`RouteSpec` here, and the document
served at ``GET /v1/openapi.json`` is built from the same data as the
``GET /v1/docs`` inventory.  ``tests/unit/test_openapi.py`` asserts that the
router and this table are identical, so a route can never exist without a
specification or the other way round.

The specification describes the contract that is actually implemented: the
auth level of each route (public / bearer / operator), path and query
parameters, the request body fields, and the response envelope.  It is a
description, not a validator — handlers remain the authority on validation.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ..events.contracts import AUDIT_CATEGORIES
from ..models import AgentStatus, ApprovalStatus, TaskStatus

OPENAPI_VERSION = "3.1.0"
API_TITLE = "SELF Agent Core API"

#: Routes that are part of the API surface but not listed in ``GET /v1/docs``.
_UNINVENTORIED_PATHS = frozenset({"/", "/v1/docs"})

_PATH_PARAM_RE = re.compile(r"\{([a-zA-Z_]+)\}")


@dataclass(frozen=True, slots=True)
class QueryParam:
    name: str
    description: str
    type: str = "string"  # string | integer | boolean
    enum: tuple[str, ...] = ()

    def to_schema(self) -> dict[str, Any]:
        schema: dict[str, Any] = {"type": self.type}
        if self.enum:
            schema["enum"] = list(self.enum)
        return schema


@dataclass(frozen=True, slots=True)
class BodyField:
    name: str
    type: str  # string | integer | number | boolean | object | array
    description: str = ""
    required: bool = False

    def to_schema(self) -> dict[str, Any]:
        schema: dict[str, Any] = {"type": self.type}
        if self.description:
            schema["description"] = self.description
        return schema


@dataclass(frozen=True, slots=True)
class RouteSpec:
    method: str
    path: str
    summary: str
    tag: str
    auth: str = "bearer"  # public | bearer | operator
    query: tuple[QueryParam, ...] = ()
    body: tuple[BodyField, ...] = ()
    success: tuple[int, ...] = (200,)
    list_key: str | None = None
    response_content_type: str = "application/json"


def Q(name: str, description: str, type: str = "string", enum: Iterable[str] = ()) -> QueryParam:
    return QueryParam(name=name, description=description, type=type, enum=tuple(enum))


def B(name: str, type: str, description: str = "", *, required: bool = False) -> BodyField:
    return BodyField(name=name, type=type, description=description, required=required)


_LIMIT = Q("limit", "Page size (integer, clamped to 1..1000; default 100).", "integer")
_OFFSET = Q("offset", "Number of items to skip (non-negative integer).", "integer")
_PAGE = (_LIMIT, _OFFSET)
#: Windows that end at the newest item: offset counts back from the newest.
_PAGE_FROM_NEWEST = (
    _LIMIT,
    Q("offset", "Number of items to skip, counted back from the newest item.", "integer"),
)

_TASK_STATUSES = tuple(status.value for status in TaskStatus)
_APPROVAL_STATUSES = tuple(status.value for status in ApprovalStatus)
_AGENT_STATUSES = tuple(status.value for status in AgentStatus)
_AUDIT_CATEGORIES = tuple(sorted(AUDIT_CATEGORIES))
_MEMORY_PAGE = (
    Q("limit", "Page size (integer, clamped to 1..100; default 10).", "integer"),
    _OFFSET,
)
_MEMORY_LIST = (
    Q("q", "Search query; records must match at least one of its terms."),
    Q("scope", "Comma-separated scopes: agent, session, shared."),
    Q("kind", "Comma-separated record kinds."),
    Q("tags", "Comma-separated tags; a record must carry all of them."),
    Q("include_superseded", "true to include superseded records as history."),
)


def _route(
    method: str,
    path: str,
    summary: str,
    tag: str,
    *,
    auth: str = "bearer",
    query: tuple[QueryParam, ...] = (),
    body: tuple[BodyField, ...] = (),
    success: tuple[int, ...] = (200,),
    list_key: str | None = None,
    response_content_type: str = "application/json",
) -> RouteSpec:
    return RouteSpec(
        method=method,
        path=path,
        summary=summary,
        tag=tag,
        auth=auth,
        query=query,
        body=body,
        success=success,
        list_key=list_key,
        response_content_type=response_content_type,
    )


ROUTES: tuple[RouteSpec, ...] = (
    # -- meta ---------------------------------------------------------------
    _route(
        "GET",
        "/",
        "landing page",
        "meta",
        auth="public",
        response_content_type="text/html; charset=utf-8",
    ),
    _route(
        "GET",
        "/ui/agent-core-control-panel-fa.html",
        "Control Panel UI (static prototype)",
        "meta",
        auth="public",
        response_content_type="text/html; charset=utf-8",
    ),
    _route("GET", "/v1/health", "public liveness check", "meta", auth="public", success=(200, 503)),
    _route("GET", "/v1/version", "public version info", "meta", auth="public"),
    _route("GET", "/v1/docs", "endpoint inventory", "meta"),
    _route(
        "GET", "/v1/openapi.json", "OpenAPI 3.1 document generated from the route table", "meta"
    ),
    _route("GET", "/v1/config", "effective config (secrets reduced to presence flags)", "meta"),
    # -- observability ------------------------------------------------------
    _route("GET", "/v1/metrics", "in-process and persisted metrics as JSON", "observability"),
    _route(
        "GET",
        "/v1/metrics/prometheus",
        "metrics in Prometheus text exposition format",
        "observability",
        response_content_type="text/plain; version=0.0.4; charset=utf-8",
    ),
    _route(
        "GET",
        "/v1/diagnostics",
        "version, schema, uptime, storage, entity counts, stuck tasks, provider health, "
        "recent errors and the configuration snapshot",
        "observability",
        query=(
            Q(
                "stuck_after_seconds",
                "A running task older than this is reported as stuck.",
                "integer",
            ),
        ),
    ),
    # -- agents -------------------------------------------------------------
    _route(
        "POST",
        "/v1/agents",
        "register an agent",
        "agents",
        body=(
            B("name", "string", "Unique name (^[a-z0-9][a-z0-9_-]{0,63}$).", required=True),
            B("description", "string"),
            B("version", "string"),
            B("capabilities", "array"),
            B("allowed_tools", "array", "Tool grants; empty by default (default-deny)."),
            B("max_tool_calls_per_task", "integer"),
            B("metadata", "object"),
            B("activate", "boolean", "true (default) moves registered -> ready."),
            B("system_prompt", "string"),
            B("preferred_provider", "string"),
            B("preferred_model", "string"),
        ),
        success=(201,),
    ),
    _route("GET", "/v1/agents", "list agents", "agents", query=_PAGE, list_key="agents"),
    _route("GET", "/v1/agents/{agent_id}", "get an agent", "agents"),
    _route("GET", "/v1/agents/{agent_id}/configuration", "agent config + tool schemas", "agents"),
    _route(
        "GET",
        "/v1/agents/{agent_id}/health",
        "agent health: status, task counts, recent failures, activity, sessions, memory, tools",
        "agents",
    ),
    _route(
        "GET",
        "/v1/agents/{agent_id}/lifecycle",
        "agent lifecycle events in order",
        "agents",
        query=_PAGE,
        list_key="events",
    ),
    _route(
        "POST",
        "/v1/agents/{agent_id}/initialize",
        "validate grants against the tool registry and move registered -> ready",
        "agents",
    ),
    _route(
        "POST",
        "/v1/agents/{agent_id}/shutdown",
        "operator only: idempotent shutdown (cancels the agent's tasks, then suspends or archives)",
        "agents",
        auth="operator",
        body=(
            B("mode", "string", "suspend (default) or archive."),
            B("reason", "string"),
        ),
    ),
    _route(
        "POST",
        "/v1/agents/{agent_id}/status",
        "transition agent lifecycle",
        "agents",
        body=(
            B("status", "string", "Target status.", required=True),
            B("reason", "string"),
        ),
    ),
    _route(
        "PUT",
        "/v1/agents/{agent_id}/permissions",
        "operator only: change tool grants",
        "agents",
        auth="operator",
        body=(
            B("allowed_tools", "array", "Complete replacement grant list.", required=True),
            B("max_tool_calls_per_task", "integer"),
        ),
    ),
    _route(
        "PUT",
        "/v1/agents/{agent_id}/model-config",
        "operator only: set system prompt and model preference",
        "agents",
        auth="operator",
        body=(
            B("system_prompt", "string"),
            B("preferred_provider", "string"),
            B("preferred_model", "string"),
        ),
    ),
    _route(
        "GET",
        "/v1/agents/{agent_id}/memories",
        "memories visible to an agent (own + shared)",
        "memories",
        query=(*_MEMORY_LIST, Q("session_id", "Restrict to one session."), *_MEMORY_PAGE),
        list_key="memories",
    ),
    # -- sessions -----------------------------------------------------------
    _route(
        "POST",
        "/v1/sessions",
        "create a session",
        "sessions",
        body=(
            B("agent_id", "string", required=True),
            B("title", "string"),
            B("metadata", "object"),
            B("ttl_seconds", "integer", "Lifetime from now; 0 = no expiry."),
            B("expires_at", "string", "Absolute ISO-8601 deadline."),
        ),
        success=(201,),
    ),
    _route(
        "POST",
        "/v1/sessions/expire",
        "operator only: close sessions past their expiry",
        "sessions",
        auth="operator",
    ),
    _route(
        "GET",
        "/v1/sessions",
        "list sessions",
        "sessions",
        query=(Q("agent_id", "Only sessions of this agent."), *_PAGE),
        list_key="sessions",
    ),
    _route("GET", "/v1/sessions/{session_id}", "get a session", "sessions"),
    _route("POST", "/v1/sessions/{session_id}/activate", "session -> active", "sessions"),
    _route("POST", "/v1/sessions/{session_id}/idle", "session -> idle", "sessions"),
    _route(
        "POST",
        "/v1/sessions/{session_id}/close",
        "session -> closed",
        "sessions",
        body=(B("reason", "string"),),
    ),
    _route(
        "POST",
        "/v1/sessions/{session_id}/fail",
        "session -> failed",
        "sessions",
        body=(B("reason", "string"),),
    ),
    _route(
        "GET",
        "/v1/sessions/{session_id}/messages",
        "session conversation transcript (newest window first; offset counts back from the newest)",
        "sessions",
        query=_PAGE_FROM_NEWEST,
        list_key="messages",
    ),
    # -- tasks --------------------------------------------------------------
    _route(
        "POST",
        "/v1/tasks",
        "create a task",
        "tasks",
        body=(
            B("agent_id", "string", required=True),
            B("session_id", "string", required=True),
            B("title", "string", required=True),
            B("input", "object", "Tool plan ({steps: [...]}) or model task ({prompt: ...})."),
            B("metadata", "object"),
            B("priority", "string", "low | normal | high | urgent."),
            B("depends_on", "array", "Task ids (may cross agents) that must succeed first."),
            B("timeout_seconds", "number", "Per-attempt execution timeout."),
            B("max_attempts", "integer", "1..10."),
            B("not_before", "string", "ISO-8601 earliest start."),
        ),
        success=(201,),
    ),
    _route(
        "POST",
        "/v1/tasks/recover",
        "operator only: recover tasks orphaned by a terminated executor",
        "tasks",
        auth="operator",
        body=(
            B(
                "confirm",
                "boolean",
                "Must be true; only run with no other executor.",
                required=True,
            ),
        ),
    ),
    _route(
        "GET",
        "/v1/tasks",
        "list tasks",
        "tasks",
        query=(
            Q("agent_id", "Only tasks of this agent."),
            Q("session_id", "Only tasks of this session."),
            Q("status", "Only tasks in this status.", enum=_TASK_STATUSES),
            *_PAGE,
        ),
        list_key="tasks",
    ),
    _route("GET", "/v1/tasks/{task_id}", "get a task", "tasks"),
    _route(
        "GET",
        "/v1/tasks/{task_id}/history",
        "task, transitions, executions, approvals, attempts, steps",
        "tasks",
    ),
    _route(
        "GET",
        "/v1/tasks/{task_id}/steps",
        "persisted plan-step checkpoints",
        "tasks",
        query=_PAGE,
        list_key="steps",
    ),
    _route(
        "GET",
        "/v1/tasks/{task_id}/attempts",
        "execution attempt history",
        "tasks",
        query=_PAGE,
        list_key="attempts",
    ),
    _route("POST", "/v1/tasks/{task_id}/execute", "enqueue and execute a task", "tasks"),
    _route("POST", "/v1/tasks/{task_id}/resume", "resume a task after approval", "tasks"),
    _route(
        "POST",
        "/v1/tasks/{task_id}/cancel",
        "cancel a task",
        "tasks",
        body=(B("reason", "string"),),
    ),
    _route("POST", "/v1/tasks/{task_id}/retry", "release a scheduled retry now", "tasks"),
    _route(
        "GET", "/v1/queue", "queue statistics, runnable and blocked tasks", "queue", query=_PAGE
    ),
    # -- worker -------------------------------------------------------------
    _route("GET", "/v1/worker", "background worker status", "worker"),
    _route(
        "POST",
        "/v1/worker/start",
        "operator only: start the background worker",
        "worker",
        auth="operator",
    ),
    _route(
        "POST",
        "/v1/worker/stop",
        "operator only: stop the background worker",
        "worker",
        auth="operator",
    ),
    # -- approvals ----------------------------------------------------------
    _route(
        "GET",
        "/v1/approvals",
        "list approvals",
        "approvals",
        query=(
            Q("task_id", "Only approvals of this task."),
            Q("status", "Only approvals in this status.", enum=_APPROVAL_STATUSES),
            *_PAGE,
        ),
        list_key="approvals",
    ),
    _route("GET", "/v1/approvals/{approval_id}", "get an approval", "approvals"),
    _route(
        "POST",
        "/v1/approvals/{approval_id}/decision",
        "operator only: approve/reject",
        "approvals",
        auth="operator",
        body=(
            B("approve", "boolean", required=True),
            B("reason", "string"),
        ),
    ),
    # -- tools --------------------------------------------------------------
    _route(
        "GET",
        "/v1/tools",
        "list registered tools, schemas, risk and enable state",
        "tools",
        query=_PAGE,
        list_key="tools",
    ),
    _route("GET", "/v1/tools/{name}", "get a tool schema, risk and enable state", "tools"),
    _route(
        "PATCH",
        "/v1/tools/{name}",
        "operator only: enable or disable a tool",
        "tools",
        auth="operator",
        body=(B("enabled", "boolean", required=True),),
    ),
    # -- providers / models -------------------------------------------------
    _route(
        "GET",
        "/v1/providers",
        "list model providers with health and public config",
        "models",
        query=_PAGE,
        list_key="providers",
    ),
    _route(
        "GET",
        "/v1/models",
        "list models exposed by registered providers",
        "models",
        query=_PAGE,
        list_key="models",
    ),
    _route(
        "POST",
        "/v1/models/route",
        "explain the routing decision for a request",
        "models",
        body=(
            B("provider", "string"),
            B("model", "string"),
            B("streaming", "boolean"),
            B("structured_output", "boolean"),
            B("tool_calls", "boolean"),
            B("min_context_tokens", "integer"),
            B("min_output_tokens", "integer"),
            B("max_output_tokens", "integer"),
        ),
    ),
    _route(
        "POST",
        "/v1/chat",
        "synchronous chat reply via the model router (Control Panel)",
        "chat",
        body=(
            B(
                "message",
                "string",
                "User message (required, non-empty, max 8000 characters).",
                required=True,
            ),
            B(
                "model",
                "string",
                "Optional model name; defaults to the persona chat policy "
                "(gemini-3.5-flash-lite when exposed) or the router default.",
            ),
            B(
                "conversation_id",
                "string",
                "Optional client conversation identifier, echoed in the response.",
            ),
            B(
                "system_hint",
                "string",
                "Optional soft hint appended after the server persona prompt "
                "(max 1000 characters; cannot override the locked persona).",
            ),
        ),
        success=(200,),
    ),
    # -- memories -----------------------------------------------------------
    _route(
        "POST",
        "/v1/memories",
        "create a memory record (acting agent or operator)",
        "memories",
        body=(
            B("agent_id", "string", "Owner of the record.", required=True),
            B("content", "string", required=True),
            B("session_id", "string"),
            B("kind", "string"),
            B("scope", "string", "agent | session | shared."),
            B("key", "string"),
            B("data", "object"),
            B("tags", "array"),
            B("importance", "number"),
            B("confidence", "number"),
            B("source", "string"),
            B("expires_at", "string"),
            B("ttl_seconds", "integer"),
            B("on_conflict", "string", "supersede | keep_existing | merge."),
        ),
        success=(200, 201),
    ),
    _route(
        "GET",
        "/v1/memories",
        "search memory records readable by the acting agent",
        "memories",
        query=(
            *_MEMORY_LIST,
            Q("agent_id", "Acting agent (required without the operator key)."),
            Q("session_id", "Acting session."),
            Q("owner_agent_id", "Restrict to records owned by this agent."),
            *_MEMORY_PAGE,
        ),
        list_key="memories",
    ),
    _route("GET", "/v1/memories/{memory_id}", "read a memory record", "memories"),
    _route(
        "PATCH",
        "/v1/memories/{memory_id}",
        "update a memory record (expected_version)",
        "memories",
        body=(
            B("expected_version", "integer", "Optimistic-concurrency token.", required=True),
            B("content", "string"),
            B("data", "object"),
            B("tags", "array"),
            B("importance", "number"),
            B("confidence", "number"),
            B("source", "string"),
            B("expires_at", "string"),
            B("ttl_seconds", "integer"),
        ),
    ),
    _route("DELETE", "/v1/memories/{memory_id}", "delete a memory record", "memories"),
    # -- events / audit / traces --------------------------------------------
    _route(
        "GET",
        "/v1/events",
        "internal event log",
        "events",
        query=(
            Q("aggregate_id", "Only events of this aggregate."),
            Q("aggregate_type", "Aggregate type required for agent-scoped callers."),
            Q("type", "Only events of this type."),
            *_PAGE,
        ),
        list_key="events",
    ),
    _route(
        "GET",
        "/v1/audit",
        "operator only: audit trail by category with cursor",
        "events",
        auth="operator",
        query=(
            Q("category", "Audit category.", enum=_AUDIT_CATEGORIES),
            Q("aggregate_type", "Only events of this aggregate type."),
            Q("aggregate_id", "Only events of this aggregate."),
            Q("cursor", "Exclusive event-id cursor; preferred over offset."),
            *_PAGE,
        ),
        list_key="events",
    ),
    _route(
        "GET",
        "/v1/traces",
        "recent execution spans (offset counts back from the newest)",
        "observability",
        query=_PAGE,
        list_key="spans",
    ),
    _route(
        "POST",
        "/v1/tokens",
        "issue a scoped HMAC-SHA256 agent token",
        "auth",
        auth="operator",
        body=(
            B("agent_id", "string", "target agent id", required=True),
            B("scopes", "array", "granted scopes"),
            B("ttl_seconds", "integer", "token lifetime in seconds"),
        ),
    ),
    _route(
        "POST",
        "/v1/tokens/revoke",
        "revoke a token by token ID or presented token (operator only)",
        "auth",
        auth="operator",
        body=(
            B("token_or_jti", "string", "token or token identifier to revoke", required=True),
            B("reason", "string", "audit reason"),
            B("token_family", "string", "optional token family label"),
        ),
    ),
    _route(
        "GET",
        "/v1/tokens/revocations",
        "list token revocation audit entries without token hashes (operator only)",
        "auth",
        auth="operator",
        query=(Q("limit", "maximum results", "integer"), Q("offset", "result offset", "integer")),
        list_key="revocations",
    ),
    _route(
        "POST",
        "/v1/goals",
        "create a reasoning goal",
        "reasoning",
        body=(
            B("description", "string", "goal description", required=True),
            B("priority", "integer", "goal priority"),
            B("parent_id", "string", "optional parent goal id"),
        ),
    ),
    _route(
        "GET",
        "/v1/goals",
        "list reasoning goals",
        "reasoning",
        query=_PAGE,
        list_key="goals",
    ),
    _route(
        "POST",
        "/v1/goals/{goal_id}/plan",
        "generate and optionally execute a reasoning plan for a goal",
        "reasoning",
        body=(
            B("agent_id", "string", "target agent id"),
            B("session_id", "string", "target session id"),
            B("execute", "boolean", "execute materialized task"),
            B("tool_mapping", "object", "step-to-tool mapping"),
        ),
    ),
    _route(
        "POST",
        "/v1/workflows",
        "execute a tool-step workflow through TaskService",
        "workflows",
        body=(
            B("workflow_id", "string", "workflow identifier", required=True),
            B("agent_id", "string", "executing agent id", required=True),
            B("session_id", "string", "session id", required=True),
            B("steps", "array", "ordered/dependent tool steps", required=True),
            B("deadline_s", "number", "workflow-wide deadline in seconds"),
        ),
        success=(201,),
    ),
    _route(
        "POST",
        "/v1/plans",
        "create a verified multi-step plan",
        "planning",
        body=(
            B("goal", "string", "goal to decompose into steps", required=True),
            B("steps", "array", "explicit steps (id, tool, arguments, depends_on?, expect?)"),
            B("strategy", "string", "auto | deterministic | model (default auto)"),
            B("rationale", "string", "rationale for explicit steps"),
            B("agent_id", "string", "agent the plan is bound to"),
            B("session_id", "string", "session the plan is bound to"),
            B("provider", "string", "model provider hint (model strategy)"),
            B("model", "string", "model hint (model strategy)"),
            B(
                "execution_mode",
                "string",
                "sequential | dag | mission (default sequential)",
            ),
            B("max_concurrent", "integer", "DAG concurrency bound"),
            B("auto_replan", "boolean", "enable bounded automatic replanning"),
            B("max_plan_tokens", "integer", "plan-scoped token ceiling (0 = none)"),
            B("max_plan_cost_usd", "number", "plan-scoped cost ceiling"),
            B("max_plan_seconds", "number", "wall-clock plan deadline"),
            B("goal_spec", "object", "structured goal understanding"),
            B("success_criteria", "array", "deterministic evaluation criteria"),
            B("require_clarification", "boolean", "fail when goal needs clarification"),
            B(
                "decision_policy",
                "object",
                "Evidence and consensus policy persisted with the plan.",
            ),
            B(
                "review_policy",
                "object",
                "Independent review policy persisted with the plan; requires decision_policy.",
            ),
        ),
        success=(201,),
    ),
    _route(
        "GET",
        "/v1/plans",
        "list multi-step plans",
        "planning",
        query=(
            Q("status", "Only plans in this status."),
            Q("agent_id", "Only plans bound to this agent."),
            *_PAGE,
        ),
        list_key="plans",
    ),
    _route(
        "GET",
        "/v1/plans/{plan_id}",
        "read a plan with revisions and verification report",
        "planning",
    ),
    _route(
        "POST",
        "/v1/plans/{plan_id}/execute",
        "materialize and run a plan through the task runtime",
        "planning",
        body=(
            B("agent_id", "string", "agent to execute as"),
            B("session_id", "string", "session to execute in"),
        ),
    ),
    _route(
        "POST",
        "/v1/plans/{plan_id}/revise",
        "replace a plan's steps with a new revision",
        "planning",
        body=(
            B("feedback", "string", "feedback that shapes the revision"),
            B("steps", "array", "explicit replacement steps"),
            B("strategy", "string", "auto | deterministic | model"),
            B("rationale", "string", "rationale for explicit steps"),
            B("provider", "string", "model provider hint"),
            B("model", "string", "model hint"),
        ),
    ),
    _route(
        "POST",
        "/v1/plans/{plan_id}/cancel",
        "cancel an active plan and its task",
        "planning",
        body=(B("reason", "string", "cancellation reason"),),
    ),
    _route(
        "GET",
        "/v1/plans/{plan_id}/graph",
        "validated DAG scheduling analysis: batches, critical path, slack",
        "planning",
    ),
    _route(
        "GET",
        "/v1/plans/{plan_id}/steps",
        "durable per-step execution state for a plan revision (mission_id links a mission plan)",
        "planning",
        query=(Q("revision", "Plan revision (default current).", "integer"),),
    ),
    _route(
        "POST",
        "/v1/plans/{plan_id}/replan",
        "bounded feedback-driven replanning that preserves successful steps",
        "planning",
        body=(
            B("feedback", "string", "feedback used by the planning strategy"),
            B("force", "boolean", "allow replanning even when auto_replan is off"),
        ),
    ),
    _route(
        "POST",
        "/v1/plans/{plan_id}/recover",
        "recover interrupted step tasks and resume an active DAG plan",
        "planning",
    ),
    _route(
        "GET",
        "/v1/workflows",
        "list persisted workflows",
        "workflows",
        query=_PAGE,
        list_key="workflows",
    ),
    _route(
        "POST",
        "/v1/workflows/{workflow_id}/cancel",
        "request cancellation of an active workflow",
        "workflows",
        success=(202,),
    ),
    _route(
        "POST",
        "/v1/supervisor/coordinate",
        "operator-only: delegate steps via SupervisorAgent through canonical runtime; "
        "returns decision, review_status and consensus_accepted",
        "multi-agent",
        auth="operator",
        body=(
            B(
                "steps",
                "array",
                "delegated steps with capabilities, depends_on, idempotent, "
                "requires_approval, allowed_handoffs, required_tool, and exact payload",
                required=True,
            ),
            B(
                "coordination_id",
                "string",
                "Durable coordination id; repeat it to resume the same approval and graph state.",
            ),
            B("deadline_seconds", "number", "Whole-coordination deadline in seconds."),
            B(
                "decision_policy",
                "object",
                "Evidence and consensus policy; enables the decision and consensus gate.",
            ),
            B(
                "review_policy",
                "object",
                "Independent review policy; requires decision_policy and review_tool.",
            ),
        ),
    ),
    _route(
        "GET",
        "/v1/supervisor/roster",
        "operator-only: non-sensitive roster of registered workers, health, and capacity",
        "multi-agent",
        auth="operator",
    ),
    _route(
        "POST",
        "/v1/missions",
        "operator only: create an external-worker mission (steps are durable; nothing runs yet)",
        "missions",
        auth="operator",
        body=(
            B(
                "steps",
                "array",
                "delegated steps (step_id, required_capability, depends_on, "
                "idempotent, requires_approval, allowed_handoffs)",
                required=True,
            ),
            B("priority", "integer", "0..100, higher runs first (default 0)"),
            B("deadline_seconds", "number", "missions past this deadline are failed"),
            B(
                "decision_policy",
                "object",
                "Evidence and consensus policy persisted for every mission advance.",
            ),
            B(
                "review_policy",
                "object",
                "Independent reviewer policy persisted for every mission advance; "
                "requires decision_policy.",
            ),
        ),
        success=(201,),
    ),
    _route(
        "GET",
        "/v1/missions/report",
        "operator only: read-only mission outcomes, success and failure ratios, request and "
        "worker counts, queue state, counters, and budget-ledger spend",
        "missions",
        auth="operator",
    ),
    _route(
        "GET",
        "/v1/missions/{mission_id}",
        "operator only: mission status, durable policies, decision/review/dissent/evidence, "
        "resolution trail, and original-step assignment state",
        "missions",
        auth="operator",
    ),
    _route(
        "POST",
        "/v1/missions/{mission_id}/run",
        "operator only: advance the mission once (dispatch, apply worker reports and answers, "
        "pause on approval or worker wait); resumes from durable state",
        "missions",
        auth="operator",
        body=(B("deadline_seconds", "number", "optional per-run deadline"),),
    ),
    _route(
        "POST",
        "/v1/missions/{mission_id}/cancel",
        "operator only: cancel a mission, its open requests, and every unconsumed approval",
        "missions",
        auth="operator",
    ),
    _route(
        "GET",
        "/v1/missions/{mission_id}/requests",
        "operator only: clarification, handoff, and assignment records of a mission",
        "missions",
        auth="operator",
        query=(
            Q(
                "kind",
                "Only requests of this kind.",
                enum=("assignment", "clarification", "handoff"),
            ),
        ),
    ),
    _route(
        "GET",
        "/v1/missions/{mission_id}/requests/{request_id}/history",
        "operator only: append-only state history of one request",
        "missions",
        auth="operator",
    ),
    _route(
        "POST",
        "/v1/missions/{mission_id}/requests/{request_id}/answer",
        "operator only: answer an open clarification (applied on the next run)",
        "missions",
        auth="operator",
        body=(B("answer", "string", "answer text, 1-2000 characters", required=True),),
    ),
    _route(
        "POST",
        "/v1/missions/{mission_id}/requests/{request_id}/cancel",
        "operator only: cancel an open or answered clarification or an accepted handoff",
        "missions",
        auth="operator",
        body=(B("reason", "string"),),
    ),
    _route(
        "GET",
        "/v1/missions/{mission_id}/steps/{step_id}/assignment",
        "worker (agent token, scope mission:work): read only this assignment's exact step "
        "definition and clarification after validating its durable approval binding",
        "missions",
    ),
    _route(
        "POST",
        "/v1/missions/{mission_id}/steps/{step_id}/result",
        "worker: report success or failure of the assigned step after revalidating its lease "
        "and exact approval binding (idempotent by correlation_id)",
        "missions",
        body=(
            B("correlation_id", "string", "1-128 chars of A-Z a-z 0-9 . _ : -", required=True),
            B("outcome", "string", "succeeded or failed", required=True),
            B("output", "string", "required and non-empty when outcome is succeeded"),
            B("error", "string"),
        ),
        success=(200, 201),
    ),
    _route(
        "POST",
        "/v1/missions/{mission_id}/steps/{step_id}/clarifications",
        "worker: ask the operator a question; the step pauses until answered (idempotent by "
        "correlation_id)",
        "missions",
        body=(
            B("correlation_id", "string", required=True),
            B("question", "string", "1-1000 characters", required=True),
        ),
        success=(200, 201),
    ),
    _route(
        "POST",
        "/v1/missions/{mission_id}/steps/{step_id}/handoffs",
        "worker: request handoff to a capability listed in the step's allowed_handoffs; the "
        "Supervisor chooses the recipient (idempotent by correlation_id)",
        "missions",
        body=(
            B("correlation_id", "string", required=True),
            B("capability", "string", "capability to hand off to", required=True),
            B("reason", "string", "at most 500 characters"),
        ),
        success=(200, 201),
    ),
    _route(
        "POST",
        "/v1/missions/{mission_id}/steps/{step_id}/heartbeat",
        "worker: renew the lease after revalidating the current assignment and approval "
        "binding; refused once the lease has lapsed",
        "missions",
    ),
    _route(
        "GET",
        "/v1/mission-scheduler",
        "operator only: scheduler state, queue, counters, quarantined work and worker health",
        "missions",
        auth="operator",
    ),
    _route(
        "GET",
        "/v1/approvals/{approval_id}/history",
        "state changes of one approval (requested, decided, consumed, released, cancelled, "
        "revoked, expired)",
        "approvals",
    ),
    _route(
        "POST",
        "/v1/approvals/{approval_id}/cancel",
        "operator only: cancel one pending approval (a decided or expired approval is never "
        "rewritten)",
        "approvals",
        auth="operator",
        body=(B("reason", "string"),),
    ),
    _route(
        "POST",
        "/v1/approvals/{approval_id}/revoke",
        "operator only: revoke a pending or approved-but-unconsumed approval",
        "approvals",
        auth="operator",
        body=(B("reason", "string"),),
    ),
    _route(
        "POST",
        "/v1/approvals/expire",
        "operator only: expire every pending or approved approval past its deadline",
        "approvals",
        auth="operator",
    ),
    # -- peer collaboration -------------------------------------------------
    _route(
        "POST",
        "/v1/conversations",
        "supervisor: open a persisted conversation between named agents (bounded turns, deadline)",
        "conversations",
        body=(
            B("participants", "array", "at least two agent ids", required=True),
            B("max_turns", "integer", "turn budget, default 12"),
            B("deadline_at", "string", "ISO-8601; messages after it are refused"),
            B("mission_id", "string"),
        ),
        success=(201,),
    ),
    _route(
        "GET",
        "/v1/conversations/{conversation_id}",
        "participant or supervisor: conversation metadata (non-participants get 403)",
        "conversations",
    ),
    _route(
        "POST",
        "/v1/conversations/{conversation_id}/close",
        "supervisor: close a conversation; refuses further messages and revokes handoff grants",
        "conversations",
        body=(B("reason", "string"),),
    ),
    _route(
        "POST",
        "/v1/conversations/{conversation_id}/messages",
        "participant agent: send a peer message (idempotent by message_id; rate and size limited)",
        "conversations",
        body=(
            B("recipient_id", "string", required=True),
            B(
                "message_type",
                "string",
                "request, reply, proposal, review, disagreement, or collaboration",
                required=True,
            ),
            B("payload", "object", "JSON object, at most the message size limit"),
            B("message_id", "string", "client idempotency key, unique per sender"),
            B("correlation_id", "string", "1-128 characters of A-Z a-z 0-9 . _ : -", required=True),
            B("deadline_at", "string", "ISO-8601"),
        ),
        success=(201,),
    ),
    _route(
        "GET",
        "/v1/conversations/{conversation_id}/messages",
        "participant or supervisor: the delivered transcript of a conversation",
        "conversations",
    ),
    _route(
        "POST",
        "/v1/conversations/{conversation_id}/handoffs",
        "participant agent: hand the conversation to another participant with context: artifacts "
        "the sender can read are granted to the recipient until the conversation ends",
        "conversations",
        body=(
            B("recipient_id", "string", required=True),
            B("summary", "string", required=True),
            B("artifact_ids", "array", "artifacts the sender can read"),
            B("memory_refs", "array", "shared-memory references the sender can read"),
            B("message_id", "string"),
            B("correlation_id", "string", "1-128 characters of A-Z a-z 0-9 . _ : -", required=True),
            B("deadline_at", "string"),
        ),
        success=(201,),
    ),
    _route(
        "POST",
        "/v1/artifacts/{artifact_id}/grants",
        "producer agent or operator: grant an agent read access, optionally until expires_at",
        "artifacts",
        body=(
            B("agent_id", "string", required=True),
            B("expires_at", "string", "ISO-8601, must be in the future"),
            B("scope_id", "string"),
        ),
        success=(201,),
    ),
    _route(
        "DELETE",
        "/v1/artifacts/{artifact_id}/grants/{agent_id}",
        "producer agent or operator: revoke an agent's read access",
        "artifacts",
    ),
    _route(
        "GET",
        "/v1/artifacts/{artifact_id}",
        "producer or granted agent (unexpired grant) or operator: artifact reference",
        "artifacts",
    ),
    _route(
        "GET",
        "/v1/artifacts/{artifact_id}/content",
        "producer or granted agent (unexpired grant) or operator: content, base64 in JSON",
        "artifacts",
    ),
    _route(
        "GET",
        "/v1/evaluation/report",
        "run behavioral system evaluation over persisted runtime state",
        "observability",
    ),
    _route(
        "GET",
        "/v1/budget/report",
        "operator only: scoped usage and cost report (exact decimal cost; provider-reported "
        "and estimated usage counted separately; unknown pricing never costed)",
        "observability",
        auth="operator",
    ),
    _route(
        "PUT",
        "/v1/budget/scopes/{scope_key}",
        "operator only: create or replace a hard budget limit for one scope "
        "(agent, task, role, supervisor, coordination, mission, provider); audited",
        "observability",
        auth="operator",
        body=(
            B("reason", "string", "why the limit changed (required)", required=True),
            B("max_total_tokens", "integer", "cap on total tokens; null = unlimited"),
            B("max_input_tokens", "integer", "cap on input tokens; null = unlimited"),
            B("max_output_tokens", "integer", "cap on output tokens; null = unlimited"),
            B("max_cost_usd", "string", "cap on cost as a decimal string; null = unlimited"),
            B("warn_fraction", "number", "warn at this fraction of the cap (0 < x <= 1)"),
        ),
    ),
    _route(
        "POST",
        "/v1/budget/reset",
        "operator only: clear provider budget usage and reservations (requires confirm)",
        "observability",
        auth="operator",
        body=(B("confirm", "boolean", "must be true to erase recorded usage", required=True),),
    ),
    # ---- Scoped knowledge ingestion, retrieval and evidence-backed research ----
    _route(
        "POST",
        "/v1/agents/{agent_id}/knowledge/documents",
        "ingest a UTF-8 text, Markdown, JSON or CSV document into an agent/project scope",
        "knowledge",
        body=(
            B("project", "string", "knowledge project namespace (default: default)"),
            B("source_id", "string", "stable source identifier within the scope", required=True),
            B(
                "format",
                "string",
                "text, markdown, json or csv (or a registered parser)",
                required=True,
            ),
            B("content", "string", "UTF-8 document content; exactly one of content/content_base64"),
            B(
                "content_base64",
                "string",
                "base64-encoded document bytes; exactly one of content/content_base64",
            ),
            B("source_uri", "string", "optional source attribution URI"),
            B("metadata", "object", "exact-match metadata attached to this version"),
        ),
        success=(201,),
    ),
    _route(
        "GET",
        "/v1/agents/{agent_id}/knowledge/documents/{document_id}",
        "read a scoped knowledge document version",
        "knowledge",
        query=(
            Q("project", "Knowledge project namespace (default: default)."),
            Q("version", "Specific positive document version; default latest.", "integer"),
        ),
    ),
    _route(
        "GET",
        "/v1/agents/{agent_id}/knowledge/search",
        "search scoped knowledge chunks lexically, semantically or with hybrid scoring",
        "knowledge",
        query=(
            Q("project", "Knowledge project namespace (default: default)."),
            Q("q", "Non-empty search text (required)."),
            Q(
                "mode",
                "lexical, semantic or hybrid (default hybrid).",
                enum=("lexical", "semantic", "hybrid"),
            ),
            Q("source_id", "Only chunks from this source identifier."),
            Q("document_id", "Only chunks from this document identifier."),
            Q(
                "versions",
                "latest or all document versions (default latest).",
                enum=("latest", "all"),
            ),
            Q("version", "Specific positive document version.", "integer"),
            Q("metadata", "JSON object of exact metadata filters."),
            Q("limit", "Maximum hits (integer, 1..1000; default 10).", "integer"),
            Q(
                "candidate_limit",
                "Maximum scoped candidates embedded (integer, 1..10000; default 1000).",
                "integer",
            ),
        ),
    ),
    _route(
        "POST",
        "/v1/agents/{agent_id}/knowledge/research",
        "create a scoped research plan with explicit questions or deterministic decomposition",
        "knowledge",
        body=(
            B("project", "string", "knowledge project namespace (default: default)"),
            B("objective", "string", "research objective (required)", required=True),
            B(
                "questions",
                "array",
                "explicit question strings; omitted uses deterministic decomposition",
            ),
        ),
        success=(201,),
    ),
    _route(
        "GET",
        "/v1/agents/{agent_id}/knowledge/research/{plan_id}",
        "read scoped research questions, exact evidence, claims, progress and contradictions",
        "knowledge",
        query=(Q("project", "Knowledge project namespace (default: default)."),),
    ),
    _route(
        "GET",
        "/v1/agents/{agent_id}/knowledge/research/{plan_id}/evidence-plan",
        "return local retrieval candidates for unanswered research questions "
        "without collecting evidence",
        "knowledge",
        query=(
            Q("project", "Knowledge project namespace (default: default)."),
            Q("limit", "Candidates per question (integer, 1..100; default 5).", "integer"),
        ),
    ),
    _route(
        "POST",
        "/v1/agents/{agent_id}/knowledge/research/{plan_id}/evidence",
        "add an exact quote from a scoped knowledge chunk as research evidence",
        "knowledge",
        body=(
            B("project", "string", "knowledge project namespace (default: default)"),
            B("question_id", "string", "research question identifier", required=True),
            B("chunk_id", "string", "scoped knowledge chunk identifier", required=True),
            B("quote", "string", "exact substring of the source chunk", required=True),
            B("quality", "object", "optional host-supplied quality metadata"),
        ),
        success=(201,),
    ),
    _route(
        "POST",
        "/v1/agents/{agent_id}/knowledge/research/{plan_id}/claims",
        "add a structured claim linked to evidence from the same research question",
        "knowledge",
        body=(
            B("project", "string", "knowledge project namespace (default: default)"),
            B("question_id", "string", "research question identifier", required=True),
            B("subject", "string", "claim subject", required=True),
            B("predicate", "string", "claim predicate", required=True),
            B("value", "string", "claim value", required=True),
            B("evidence_ids", "array", "evidence identifiers from this question", required=True),
            B("uncertainty", "string", "uncertainty label (default: unassessed)"),
        ),
        success=(201,),
    ),
    _route(
        "POST",
        "/v1/agents/{agent_id}/knowledge/research/{plan_id}/questions/{question_id}/status",
        "mark a research question open or answered; answering requires evidence",
        "knowledge",
        body=(
            B("project", "string", "knowledge project namespace (default: default)"),
            B("status", "string", "open or answered", required=True),
        ),
    ),
    _route(
        "POST",
        "/v1/agents/{agent_id}/knowledge/answer",
        "validate a host/model draft answer against freshly retrieved scoped citations",
        "knowledge",
        body=(
            B("project", "string", "knowledge project namespace (default: default)"),
            B("query", "string", "retrieval question (required)", required=True),
            B("mode", "string", "lexical, semantic or hybrid (default hybrid)"),
            B("max_context_chars", "integer", "evidence context character budget (default 4000)"),
            B(
                "answer",
                "object",
                "draft with claims and citation_id/quote citations",
                required=True,
            ),
        ),
    ),
    _route(
        "POST",
        "/v1/reasoning/sessions",
        "create (and optionally start) a persisted iterative reasoning session",
        "reasoning",
        body=(
            B("request", "string", "user request text", required=True),
            B(
                "agent_id",
                "string",
                "owning agent ID (defaults to caller identity for agent tokens)",
            ),
            B("task_id", "string", "optional linked task ID"),
            B("session_id", "string", "optional explicit session ID"),
            B("conversation_session_id", "string", "optional conversation session ID"),
            B("objective", "string", "explicit objective override"),
            B("constraints", "array", "constraint strings preserved across replans"),
            B("context", "object", "initial sanitized reasoning context"),
            B("max_iterations", "integer", "maximum loop iterations"),
            B("max_tool_calls", "integer", "maximum tool calls"),
            B("deadline_seconds", "number", "relative deadline in seconds"),
            B("metadata", "object", "optional metadata"),
            B("auto_start", "boolean", "run immediately after creation"),
        ),
        success=(201,),
    ),
    _route(
        "GET",
        "/v1/reasoning/sessions",
        "list persisted reasoning sessions (paginated and filtered)",
        "reasoning",
        query=(
            Q("agent_id", "string", "filter by agent ID"),
            Q("task_id", "string", "filter by task ID"),
            Q("state", "string", "filter by lifecycle state"),
            Q("limit", "integer", "page size"),
            Q("offset", "integer", "page offset"),
        ),
    ),
    _route(
        "GET",
        "/v1/reasoning/sessions/{session_id}",
        "get reasoning session details, plan, evidence, and completion verdict",
        "reasoning",
    ),
    _route(
        "POST",
        "/v1/reasoning/sessions/{session_id}/continue",
        "continue executing an active reasoning session",
        "reasoning",
    ),
    _route(
        "POST",
        "/v1/reasoning/sessions/{session_id}/clarify",
        "submit a clarification answer and resume without restarting completed work",
        "reasoning",
        body=(B("answer", "string", "user clarification answer", required=True),),
    ),
    _route(
        "POST",
        "/v1/reasoning/sessions/{session_id}/approve",
        "operator only: decide a canonical ApprovalService record for this reasoning session",
        "reasoning",
        auth="operator",
        body=(
            B("approval_id", "string", "canonical approval record ID", required=True),
            B("approve", "boolean", "true to approve, false to deny", required=True),
            B("actor", "string", "approving operator identifier"),
            B("reason", "string", "decision rationale"),
            B("resume", "boolean", "resume session if awaiting_approval"),
        ),
    ),
    _route(
        "POST",
        "/v1/reasoning/sessions/{session_id}/cancel",
        "request cooperative cancellation for a reasoning session",
        "reasoning",
        body=(B("reason", "string", "cancellation reason"),),
    ),
    _route(
        "POST",
        "/v1/reasoning/sessions/{session_id}/recover",
        "recover an interrupted non-terminal reasoning session from persisted state",
        "reasoning",
    ),
    _route(
        "GET",
        "/v1/reasoning/sessions/{session_id}/tools",
        "list normalized tool execution history for a reasoning session",
        "reasoning",
        query=(Q("limit", "integer", "page size"), Q("offset", "integer", "page offset")),
    ),
    _route(
        "GET",
        "/v1/reasoning/sessions/{session_id}/iterations",
        "list iteration history for a reasoning session",
        "reasoning",
        query=(Q("limit", "integer", "page size"), Q("offset", "integer", "page offset")),
    ),
    _route(
        "GET",
        "/v1/reasoning/sessions/{session_id}/events",
        "list canonical lifecycle events for a reasoning session",
        "reasoning",
        query=(Q("limit", "integer", "page size"), Q("offset", "integer", "page offset")),
    ),
    _route(
        "GET",
        "/v1/reasoning/sessions/{session_id}/budget",
        "get persisted and live canonical BudgetLedger status for a reasoning session",
        "reasoning",
    ),
    _route(
        "GET",
        "/v1/reasoning/sessions/{session_id}/progress",
        "get progress summary, blocked/failed steps, and current state",
        "reasoning",
    ),
    RouteSpec(
        "POST",
        "/v1/nodes/register",
        "Register or rotate a distributed worker node",
        tag="nodes",
        auth="operator",
        body=(
            B("node_id", "string", "Worker node identifier.", required=True),
            B("token", "string", "High-entropy node credential (min 32 chars).", required=True),
            B("capacity", "integer", "Max concurrent leased messages.", required=True),
            B("agent_ids", "array", "Agent IDs this node is permitted to execute."),
        ),
        success=(201,),
    ),
    RouteSpec(
        "POST",
        "/v1/nodes/heartbeat",
        "Record worker node liveness heartbeat",
        tag="nodes",
        body=(B("node_id", "string", "Worker node identifier.", required=True),),
    ),
    RouteSpec(
        "POST",
        "/v1/nodes/capacity",
        "Update worker node capacity or state",
        tag="nodes",
        auth="operator",
        body=(
            B("node_id", "string", "Worker node identifier.", required=True),
            B("capacity", "integer", "New node capacity."),
            B("state", "string", "Node state (active, draining, retired)."),
        ),
    ),
    RouteSpec(
        "POST",
        "/v1/nodes/dispatch",
        "Lease ready work messages to an authenticated worker node (at-least-once)",
        tag="nodes",
        body=(
            B("node_id", "string", "Worker node identifier.", required=True),
            B("queue", "string", "Queue name (defaults to canonical mission queue)."),
            B("limit", "integer", "Maximum leases to claim."),
        ),
    ),
    RouteSpec(
        "POST",
        "/v1/nodes/ack",
        "Acknowledge an active lease and extend its expiry",
        tag="nodes",
        body=(
            B("node_id", "string", "Worker node identifier.", required=True),
            B("message_id", "string", "Leased message ID.", required=True),
            B("fence", "integer", "Current lease fence token.", required=True),
        ),
    ),
    RouteSpec(
        "POST",
        "/v1/nodes/lease/renew",
        "Renew an active worker message lease",
        tag="nodes",
        body=(
            B("node_id", "string", "Worker node identifier.", required=True),
            B("message_id", "string", "Leased message ID.", required=True),
            B("fence", "integer", "Current lease fence token.", required=True),
        ),
    ),
    RouteSpec(
        "POST",
        "/v1/nodes/complete",
        "Complete a fenced worker message lease",
        tag="nodes",
        body=(
            B("node_id", "string", "Worker node identifier.", required=True),
            B("message_id", "string", "Leased message ID.", required=True),
            B("fence", "integer", "Current lease fence token.", required=True),
            B("outcome", "string", "Worker result status (default: succeeded)."),
            B("output", "string", "Worker result payload."),
            B("error", "string", "Worker result error, if any."),
        ),
    ),
    RouteSpec(
        "POST",
        "/v1/nodes/fail",
        "Report a failed attempt (nack) for a fenced lease",
        tag="nodes",
        body=(
            B("node_id", "string", "Worker node identifier.", required=True),
            B("message_id", "string", "Leased message ID.", required=True),
            B("fence", "integer", "Current lease fence token.", required=True),
            B("error", "string", "Failure reason."),
        ),
    ),
    RouteSpec(
        "POST",
        "/v1/nodes/disconnect",
        "Gracefully drain and disconnect an authenticated worker node",
        tag="nodes",
        body=(B("node_id", "string", "Worker node identifier.", required=True),),
    ),
    RouteSpec(
        "GET",
        "/v1/nodes/health",
        "Inspect distributed transport queue health and dead-letter count",
        tag="nodes",
        auth="operator",
        query=(Q("queue", "Queue name (default: missions)."),),
    ),
)


def endpoint_inventory() -> list[tuple[str, str, str]]:
    """``(method, path, description)`` for every inventoried route."""
    return [
        (spec.method, spec.path, spec.summary)
        for spec in ROUTES
        if spec.path not in _UNINVENTORIED_PATHS
    ]


def route_keys() -> list[tuple[str, str]]:
    """``(method, path)`` for every route, in declaration order."""
    return [(spec.method, spec.path) for spec in ROUTES]


def _operation_id(spec: RouteSpec) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", spec.path).strip("_")
    return f"{spec.method.lower()}_{slug}"


def _security(auth: str) -> list[dict[str, list[str]]]:
    if auth == "public":
        return []
    if auth == "operator":
        return [{"bearerAuth": [], "operatorKey": []}]
    return [{"bearerAuth": []}]


def _success_schema(spec: RouteSpec) -> dict[str, Any]:
    if spec.list_key is None:
        return {"type": "object"}
    return {
        "type": "object",
        "properties": {
            spec.list_key: {"type": "array", "items": {}},
            "count": {"type": "integer", "description": "Items on this page."},
            "limit": {"type": "integer"},
            "offset": {"type": "integer"},
            "has_more": {"type": "boolean"},
        },
        "required": [spec.list_key, "count", "limit", "offset", "has_more"],
    }


def _operation(spec: RouteSpec) -> dict[str, Any]:
    parameters: list[dict[str, Any]] = [
        {
            "name": name,
            "in": "path",
            "required": True,
            "schema": {"type": "string"},
        }
        for name in _PATH_PARAM_RE.findall(spec.path)
    ]
    parameters.extend(
        {
            "name": param.name,
            "in": "query",
            "required": False,
            "description": param.description,
            "schema": param.to_schema(),
        }
        for param in spec.query
    )
    responses: dict[str, Any] = {}
    for status in spec.success:
        responses[str(status)] = {
            "description": spec.summary,
            "content": {spec.response_content_type: {"schema": _success_schema(spec)}},
        }
    for status, name in (
        (400, "BadRequest"),
        (401, "Unauthorized"),
        (404, "NotFound"),
        (409, "Conflict"),
        (429, "RateLimited"),
        (500, "InternalError"),
    ):
        if status == 401 and spec.auth == "public":
            continue
        responses[str(status)] = {"$ref": f"#/components/responses/{name}"}
    operation: dict[str, Any] = {
        "operationId": _operation_id(spec),
        "summary": spec.summary,
        "tags": [spec.tag],
        "security": _security(spec.auth),
        "parameters": parameters,
        "responses": responses,
        "x-agent-core-auth": spec.auth,
    }
    if spec.body:
        properties = {field.name: field.to_schema() for field in spec.body}
        required = [field.name for field in spec.body if field.required]
        operation["requestBody"] = {
            "required": bool(required),
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": properties,
                        **({"required": required} if required else {}),
                    }
                }
            },
        }
    return operation


def _error_response(description: str) -> dict[str, Any]:
    return {
        "description": description,
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
    }


def build_openapi_document(*, version: str) -> dict[str, Any]:
    """The OpenAPI 3.1 document for the ``/v1`` API."""
    paths: dict[str, dict[str, Any]] = {}
    for spec in ROUTES:
        paths.setdefault(spec.path, {})[spec.method.lower()] = _operation(spec)
    return {
        "openapi": OPENAPI_VERSION,
        "info": {
            "title": API_TITLE,
            "version": version,
            "description": (
                "Runtime foundation for registerable, permissioned agents. Every /v1 route "
                "requires the bearer token when one is configured, except /v1/health and "
                "/v1/version. Operator routes additionally require the X-Operator-Key header. "
                "Knowledge routes allow scoped agent tokens only in the default project; "
                "non-default projects require the trusted static operator bearer. List "
                "endpoints page with limit/offset and return count, limit, offset and "
                'has_more. Errors are {"error": {"code", "message", "details"?}}. Every '
                "response carries X-Request-Id."
            ),
        },
        "servers": [{"url": "/"}],
        "paths": paths,
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer"},
                "operatorKey": {"type": "apiKey", "in": "header", "name": "X-Operator-Key"},
            },
            "schemas": {
                "Error": {
                    "type": "object",
                    "properties": {
                        "error": {
                            "type": "object",
                            "properties": {
                                "code": {"type": "string"},
                                "message": {"type": "string"},
                                "details": {"type": "object"},
                            },
                            "required": ["code", "message"],
                        }
                    },
                    "required": ["error"],
                }
            },
            "responses": {
                "BadRequest": _error_response("Validation error."),
                "Unauthorized": _error_response("Missing or invalid bearer token / operator key."),
                "NotFound": _error_response("The referenced entity does not exist."),
                "Conflict": _error_response("The request conflicts with the current state."),
                "RateLimited": _error_response("Rate limit exceeded (only when enabled)."),
                "InternalError": _error_response("Unexpected server error."),
            },
        },
    }


def spec_for(method: str, path: str) -> RouteSpec | None:
    for spec in ROUTES:
        if spec.method == method.upper() and spec.path == path:
            return spec
    return None


__all__ = [
    "API_TITLE",
    "OPENAPI_VERSION",
    "ROUTES",
    "BodyField",
    "QueryParam",
    "RouteSpec",
    "build_openapi_document",
    "endpoint_inventory",
    "route_keys",
    "spec_for",
]
