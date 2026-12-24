"""Route table for the ``/v1`` API.

Handlers are thin: parse/validate the request, call one service method, and
return a JSON response.  Error mapping happens in :mod:`agent_core.api.server`.

Auth model
----------
* Every ``/v1`` route except ``GET /v1/health`` and ``GET /v1/version``
  requires the bearer token when one is configured.
* Operator-only operations additionally require the **operator key**
  (``X-Operator-Key``): permission and model-config changes, tool
  enable/disable, approval decisions, the audit trail, task recovery, session
  expiry sweeps and worker start/stop.  They are disabled unless
  ``AGENT_CORE_OPERATOR_KEY`` is configured — an agent that holds the bearer
  token still cannot grant itself tools, re-enable a disabled tool, read the
  audit trail or approve its own sensitive operations.
"""

from __future__ import annotations

import base64
import contextlib
import hmac
import math
import re
import time
import uuid
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from .. import __version__
from ..clock import format_iso, parse_iso
from ..errors import (
    AgentCoreError,
    AuthenticationError,
    BudgetExceededError,
    CircuitOpenError,
    ConfigurationError,
    ConflictError,
    DelegationError,
    NoCompatibleProviderError,
    NotFoundError,
    PermissionDeniedError,
    ProviderAuthenticationError,
    ProviderError,
    ProviderInvalidRequestError,
    ProviderInvalidResponseError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    UnsupportedCapabilityError,
    ValidationError,
)
from ..events.contracts import AUDIT_CATEGORIES, Event, EventType
from ..memory.permissions import MemoryActor
from ..models import Agent, AgentStatus, Approval, ApprovalStatus, Session, Task, TaskStatus
from ..multi_agent.artifacts import artifact_reference
from ..multi_agent.bus import plain_payload
from ..multi_agent.contracts import AgentMessage, MessageType
from ..multi_agent.conversations import DEFAULT_MAX_TURNS
from ..multi_agent.decision import DecisionPolicy, DecisionRecord
from ..multi_agent.model_routing import StepModelPolicy
from ..multi_agent.review import ReviewPolicy
from ..observability.context import (
    TRACE_ID_HEADER,
    current_request_id,
    validate_request_id,
)
from ..observability.metrics import PROMETHEUS_CONTENT_TYPE
from ..permissions.authorization import enforce_agent_ownership
from ..tasks.service import TaskHistory
from .knowledge import register_knowledge_routes
from .nodes import register_node_routes
from .openapi import build_openapi_document, endpoint_inventory
from .pagination import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    Page,
    page_envelope,
    paginate,
    parse_page,
)
from .reasoning import register_reasoning_routes
from .router import Request, Response, Router

if TYPE_CHECKING:
    from ..bootstrap import Container

#: Static Control Panel UI prototype (see ``docs/CONTROL_PANEL.md``). The page
#: itself contains no data and no credentials; every data endpoint it calls
#: still requires the bearer token (and the operator key where applicable),
#: exactly like the public landing page at ``GET /``.
CONTROL_PANEL_PATH = "/ui/agent-core-control-panel-fa.html"
_CONTROL_PANEL_FILE = (
    Path(__file__).resolve().parents[2] / "ui" / "agent-core-control-panel-fa.html"
)

PUBLIC_PATHS = frozenset({"/", CONTROL_PANEL_PATH, "/v1/health", "/v1/version"})

#: Synchronous Control Panel chat (``POST /v1/chat``). The bounds keep one
#: chat turn well inside provider context windows and the request-body cap;
#: oversized input is a client error (400), never a provider call.
CHAT_MAX_MESSAGE_CHARS = 8000
CHAT_MAX_SYSTEM_HINT_CHARS = 1000
_CHAT_BODY_KEYS = frozenset({"message", "model", "conversation_id", "system_hint"})
_CHAT_CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

_ServiceT = TypeVar("_ServiceT")


def _require_service(service: _ServiceT | None, name: str) -> _ServiceT:
    if service is None:
        raise ConfigurationError(f"{name} is not configured")
    return service


_LANDING_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>SELF Agent Core</title></head>
<body>
<h1>SELF Agent Core</h1>
<p>Runtime foundation for registerable, permissioned agents.</p>
<ul>
<li><a href="/v1/health">/v1/health</a></li>
<li><a href="/v1/version">/v1/version</a></li>
<li><a href="/v1/docs">/v1/docs</a> (endpoint inventory)</li>
<li><a href="/ui/agent-core-control-panel-fa.html">Control Panel UI</a></li>
</ul>
</body>
</html>
"""


_PLAN_CREATE_KEYS = frozenset(
    {
        "goal",
        "steps",
        "strategy",
        "rationale",
        "agent_id",
        "session_id",
        "provider",
        "model",
        "execution_mode",
        "max_concurrent",
        "auto_replan",
        "max_plan_tokens",
        "max_plan_cost_usd",
        "max_plan_seconds",
        "goal_spec",
        "success_criteria",
        "require_clarification",
        "decision_policy",
        "review_policy",
    }
)
_PLAN_REVISE_KEYS = frozenset({"feedback", "steps", "strategy", "rationale", "provider", "model"})


def _body_str(body: dict[str, Any], key: str, *, default: str | None = None) -> str | None:
    value = body.get(key, default)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{key} must be a string", details={"field": key})
    return value


def _body_dict(body: dict[str, Any], key: str) -> dict[str, Any]:
    value = body.get(key, {})
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError(f"{key} must be an object", details={"field": key})
    return value


def _body_str_list(body: dict[str, Any], key: str) -> tuple[str, ...]:
    value = body.get(key, [])
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValidationError(f"{key} must be an array of strings", details={"field": key})
    return tuple(value)


def _body_int(body: dict[str, Any], key: str, *, default: int | None = None) -> int | None:
    value = body.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{key} must be an integer", details={"field": key})
    return value


def _body_number(body: dict[str, Any], key: str) -> float | None:
    value = body.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValidationError(f"{key} must be a number", details={"field": key})
    return float(value)


def _body_timestamp(body: dict[str, Any], key: str) -> Any:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{key} must be an ISO-8601 timestamp string", details={"field": key})
    try:
        return parse_iso(value)
    except ValueError as exc:
        raise ValidationError(
            f"{key} must be an ISO-8601 timestamp string", details={"field": key}
        ) from exc


def _page(
    request: Request, *, default: int = DEFAULT_PAGE_LIMIT, maximum: int = MAX_PAGE_LIMIT
) -> Page:
    """The validated ``limit`` / ``offset`` window of a list request."""
    return parse_page(request, default=default, maximum=maximum)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


_DELEGATED_STEP_KEYS = frozenset(
    {
        "step_id",
        "required_capability",
        "payload",
        "required_tool",
        "depends_on",
        "idempotent",
        "output_contract",
        "deadline_seconds",
        "required_role",
        "model_policy",
    }
)


#: Keys only the external-worker mission route accepts (it enforces approval and handoffs).
_MISSION_ONLY_STEP_KEYS = frozenset({"requires_approval", "allowed_handoffs"})


def _parse_delegated_step(raw: Any, index: int, *, mission: bool = False) -> Any:
    """Strictly validate one API step; the supervisor re-validates the graph."""
    from ..multi_agent import AgentRole, DelegatedStep, OutputContract

    if not isinstance(raw, dict):
        raise ValidationError(f"steps[{index}] must be an object")
    # Unknown keys are rejected, never ignored: a silently dropped flag such as
    # requires_approval would otherwise look enforced when it is not.
    allowed_keys = _DELEGATED_STEP_KEYS | (_MISSION_ONLY_STEP_KEYS if mission else frozenset())
    unknown = sorted(set(raw) - allowed_keys)
    if unknown:
        raise ValidationError(
            f"steps[{index}] has unsupported fields: {unknown}",
            details={"fields": unknown},
        )
    step_id = raw.get("step_id", f"step_{index}")
    if not isinstance(step_id, str) or not step_id.strip():
        raise ValidationError(f"steps[{index}].step_id must be a non-empty string")
    capability = raw.get("required_capability")
    if not isinstance(capability, str) or not capability.strip():
        raise ValidationError(f"steps[{index}].required_capability must be a non-empty string")
    payload = raw.get("payload", {})
    if not isinstance(payload, dict):
        raise ValidationError(f"steps[{index}].payload must be an object")
    depends_on = raw.get("depends_on", [])
    if not isinstance(depends_on, list) or not all(isinstance(d, str) for d in depends_on):
        raise ValidationError(f"steps[{index}].depends_on must be a list of step ids")
    tool = raw.get("required_tool")
    if tool is not None and not isinstance(tool, str):
        raise ValidationError(f"steps[{index}].required_tool must be a string")
    idempotent = raw.get("idempotent", False)
    if not isinstance(idempotent, bool):
        raise ValidationError(f"steps[{index}].idempotent must be a boolean")
    requires_approval = raw.get("requires_approval", False)
    if not isinstance(requires_approval, bool):
        raise ValidationError(f"steps[{index}].requires_approval must be a boolean")
    handoffs_raw = raw.get("allowed_handoffs", [])
    if not isinstance(handoffs_raw, list) or not all(
        isinstance(c, str) and c.strip() for c in handoffs_raw
    ):
        raise ValidationError(f"steps[{index}].allowed_handoffs must be a list of capabilities")
    allowed_handoffs = tuple(dict.fromkeys(c.strip() for c in handoffs_raw))
    step_deadline = raw.get("deadline_seconds")
    if step_deadline is not None and not _is_number(step_deadline):
        raise ValidationError(f"steps[{index}].deadline_seconds must be a number")
    role_raw = raw.get("required_role")
    try:
        role = AgentRole(role_raw) if role_raw is not None else None
    except ValueError as exc:
        raise ValidationError(f"steps[{index}].required_role is not a known role") from exc
    contract_raw = raw.get("output_contract")
    contract = None
    if contract_raw is not None:
        if not isinstance(contract_raw, dict):
            raise ValidationError(f"steps[{index}].output_contract must be an object")
        keys = contract_raw.get("json_object_keys", [])
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise ValidationError(f"steps[{index}].output_contract.json_object_keys is invalid")
        contract = OutputContract(json_object_keys=tuple(keys))
    model_policy_raw = raw.get("model_policy")
    model_policy: dict[str, Any] | None = None
    if model_policy_raw is not None:
        if not isinstance(model_policy_raw, dict):
            raise ValidationError(f"steps[{index}].model_policy must be an object")
        try:
            StepModelPolicy.from_dict(model_policy_raw)
        except ValidationError as exc:
            raise ValidationError(f"steps[{index}].model_policy: {exc}") from exc
        model_policy = dict(model_policy_raw)
    return DelegatedStep(
        step_id=step_id,
        required_capability=capability,
        model_policy=model_policy,
        payload=payload,
        required_tool=tool,
        depends_on=tuple(depends_on),
        idempotent=idempotent,
        output_contract=contract,
        deadline_seconds=float(step_deadline) if step_deadline is not None else None,
        required_role=role,
        requires_approval=requires_approval,
        allowed_handoffs=allowed_handoffs,
    )


_PEER_MESSAGE_TYPES = frozenset(
    {"request", "reply", "proposal", "review", "disagreement", "collaboration"}
)
HANDOFF_GRANT_TTL_SECONDS = 3600


def _new_message_id() -> str:
    return f"m_{uuid.uuid4().hex}"


def json_response(body: Any, *, status: int = 200) -> Response:
    return Response(status=status, body=body)


def _paged(
    items: list[Any], key: str, page: Page, *, extra: dict[str, Any] | None = None
) -> Response:
    """List response for an in-memory sequence."""
    window, has_more = paginate(items, page)
    return Response(
        status=200, body=page_envelope(window, key, page, has_more=has_more, extra=extra)
    )


def _paged_rows(
    rows: list[Any],
    key: str,
    page: Page,
    *,
    extra: dict[str, Any] | None = None,
    keep: str = "first",
) -> Response:
    """List response for rows fetched with ``limit=page.fetch, offset=page.offset``.

    ``keep="last"`` is for windows that end at the newest row (a transcript,
    recent spans): the extra row that reveals ``has_more`` is then the oldest
    of the fetched rows, so the page keeps the newest ``limit`` rows.
    """
    has_more = len(rows) > page.limit
    items = rows[-page.limit :] if keep == "last" else rows[: page.limit]
    return Response(
        status=200,
        body=page_envelope(items, key, page, has_more=has_more, extra=extra),
    )


def _trace_id(request: Request) -> str | None:
    """The trace id of this request: ``X-Trace-Id`` when given, else the request id.

    Using the request id when no trace is supplied ties every event, span and
    log record of a request to the ``X-Request-Id`` the caller got back.
    """
    supplied = request.header(TRACE_ID_HEADER.lower())
    if supplied is None:
        return current_request_id()
    return validate_request_id(supplied, field=TRACE_ID_HEADER)


def _request_actor(request: Request) -> str:
    """The actor recorded on state changes made through the API.

    A scoped agent token acts as that agent (``agent:<id>``); the static
    operator/API token acts as ``operator``.
    """
    identity = request.agent_identity
    if identity is not None:
        return f"agent:{identity.agent_id}"
    return "operator"


def _query_int(request: Request, name: str) -> int | None:
    raw = request.query_one(name)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ValidationError(f"{name} must be an integer", details={"field": name}) from exc


def _correlation(body: dict[str, Any]) -> str:
    value = body.get("correlation_id")
    from ..multi_agent.requests import correlation_id_valid

    if not correlation_id_valid(value):
        raise ValidationError(
            "a valid correlation_id (1-128 chars of A-Z a-z 0-9 . _ : -) is required",
            details={"field": "correlation_id"},
        )
    return str(value)


def _request_view(item: dict[str, Any]) -> dict[str, Any]:
    """Public view of a mission request. Other agents' payloads are never returned."""
    return {
        "request_id": item["request_id"],
        "mission_id": item["mission_id"],
        "step_id": item["step_id"],
        "kind": item["kind"],
        "state": item["state"],
        "agent_id": item["agent_id"],
        "to_agent_id": item["to_agent_id"],
        "correlation_id": item["correlation_id"],
        "expires_at": item["expires_at"],
        "version": item["version"],
        "created_at": item["created_at"],
        "updated_at": item["updated_at"],
        "payload": {k: v for k, v in item["payload"].items() if k != "output"},
    }


def build_router(container: Container) -> Router:
    router = Router()
    ctx = container

    def _enforce_owner(
        request: Request,
        owner_agent_id: str | None,
        *,
        resource_type: str,
        resource_id: str | None = None,
    ) -> None:
        identity = request.agent_identity
        enforce_agent_ownership(
            identity,
            owner_agent_id,
            resource_type=resource_type,
            resource_id=resource_id,
            on_denied=(
                lambda kind: ctx.logger.warning(
                    "api.resource_access_denied",
                    actor_agent_id=identity.agent_id,
                    resource_type=kind,
                )
                if identity is not None
                else None
            ),
        )

    def _resource_not_found() -> NotFoundError:
        return NotFoundError("resource not found")

    def _owned_agent(request: Request, agent_id: str) -> Agent:
        _enforce_owner(request, agent_id, resource_type="agent", resource_id=agent_id)
        try:
            return ctx.agents.get(agent_id)
        except NotFoundError:
            raise _resource_not_found() from None

    def _owned_session(request: Request, session_id: str) -> Session:
        try:
            session = ctx.sessions.get(session_id)
        except NotFoundError:
            raise _resource_not_found() from None
        _enforce_owner(request, session.agent_id, resource_type="session", resource_id=session_id)
        return session

    def _owned_task(request: Request, task_id: str) -> Task:
        try:
            task = ctx.tasks.get(task_id)
        except NotFoundError:
            raise _resource_not_found() from None
        _enforce_owner(request, task.agent_id, resource_type="task", resource_id=task_id)
        return task

    def _authorize_approval(approval: Approval, request: Request) -> Approval:
        task = _owned_task(request, approval.task_id)
        if approval.agent_id != task.agent_id or approval.session_id != task.session_id:
            ctx.logger.warning(
                "api.resource_integrity_failure",
                resource_type="approval",
                actor_agent_id=(
                    request.agent_identity.agent_id if request.agent_identity is not None else None
                ),
            )
            raise _resource_not_found()
        return approval

    def _owned_approval(request: Request, approval_id: str) -> Approval:
        try:
            approval = ctx.approvals.get(approval_id)
        except NotFoundError:
            raise _resource_not_found() from None
        return _authorize_approval(approval, request)

    # -- public -------------------------------------------------------------
    def landing(_: Request) -> Response:
        return Response(
            status=200,
            body=_LANDING_HTML,
            headers={"Content-Type": "text/html; charset=utf-8"},
        )

    def control_panel(_: Request) -> Response:
        """Serve the static Control Panel UI file (no data, no credentials)."""
        try:
            body = _CONTROL_PANEL_FILE.read_text(encoding="utf-8")
        except OSError:
            raise NotFoundError("control panel UI is not available") from None
        return Response(
            status=200,
            body=body,
            headers={
                "Content-Type": "text/html; charset=utf-8",
                "Cache-Control": "no-store",
            },
        )

    def health(_: Request) -> Response:
        checks: list[dict[str, Any]] = []
        try:
            row = ctx.db.query_one("SELECT COUNT(*) AS n FROM agents")
            checks.append(
                {"name": "database", "status": "ok", "detail": f"{row['n'] if row else 0} agent(s)"}
            )
        except Exception as exc:
            checks.append({"name": "database", "status": "failing", "detail": type(exc).__name__})
        checks.append(
            {
                "name": "tool_registry",
                "status": "ok" if ctx.registry.list_specs() else "degraded",
                "detail": f"{len(ctx.registry.list_specs())} tool(s) registered",
            }
        )
        if ctx.providers is not None:
            names = ctx.providers.names()
            available = [n for n in names if ctx.providers.is_available(n)]
            checks.append(
                {
                    "name": "model_providers",
                    "status": "ok" if available else "degraded",
                    "detail": f"{len(available)}/{len(names)} provider(s) available",
                }
            )
        failing = any(c["status"] == "failing" for c in checks)
        return Response(
            status=503 if failing else 200,
            body={
                "status": "failing" if failing else "ok",
                "version": __version__,
                "api": "v1",
                "checks": checks,
            },
        )

    def version(_: Request) -> Response:
        return Response(
            status=200,
            body={"name": "self-agent-core", "version": __version__, "api": "v1"},
        )

    def docs(_: Request) -> Response:
        return Response(
            status=200,
            body={
                "api": "v1",
                "endpoints": [
                    {"method": m, "path": p, "description": d} for m, p, d in endpoint_inventory()
                ],
                "openapi": "/v1/openapi.json",
            },
        )

    def openapi_document(_: Request) -> Response:
        return Response(status=200, body=build_openapi_document(version=__version__))

    # -- observability ------------------------------------------------------
    def metrics_json(_: Request) -> Response:
        return Response(
            status=200,
            body={
                "process": ctx.metrics.snapshot() if ctx.metrics is not None else {},
                "persisted": ctx.statistics.snapshot() if ctx.statistics is not None else {},
            },
        )

    def metrics_prometheus(_: Request) -> Response:
        if ctx.metrics is None:
            raise NotFoundError("metrics registry is not configured")
        extra = ctx.statistics.prometheus_samples() if ctx.statistics is not None else ()
        return Response(
            status=200,
            body=ctx.metrics.render_prometheus(extra),
            headers={"Content-Type": PROMETHEUS_CONTENT_TYPE},
        )

    def diagnostics(request: Request) -> Response:
        if ctx.diagnostics is None:
            raise NotFoundError("diagnostics are not configured")
        return Response(
            status=200,
            body=ctx.diagnostics.snapshot(
                stuck_after_seconds=_query_int(request, "stuck_after_seconds")
            ),
        )

    # -- config -------------------------------------------------------------
    def get_config(_: Request) -> Response:
        return Response(status=200, body={"config": ctx.settings.to_public_dict()})

    # -- agents -------------------------------------------------------------
    def register_agent(request: Request) -> Response:
        from ..agents.service import RegisterAgentRequest

        # Creating an agent grants it tools and capabilities: an operator decision. A scoped
        # agent token must not mint agents, even with agents:write. The static operator
        # bearer keeps this route, as documented in docs/API.md.
        _refuse_agent_token(request)
        body = request.json()
        name = _body_str(body, "name")
        if not name:
            raise ValidationError("name is required", details={"field": "name"})
        allowed = _body_str_list(body, "allowed_tools")
        max_calls = _body_int(body, "max_tool_calls_per_task", default=10)
        activate = body.get("activate", True)
        if not isinstance(activate, bool):
            raise ValidationError("activate must be a boolean", details={"field": "activate"})
        agent = ctx.agents.register(
            RegisterAgentRequest(
                name=name,
                description=_body_str(body, "description", default="") or "",
                version=_body_str(body, "version", default="0.1.0") or "0.1.0",
                capabilities=_body_str_list(body, "capabilities"),
                allowed_tools=frozenset(allowed),
                max_tool_calls_per_task=max_calls if max_calls is not None else 10,
                metadata=_body_dict(body, "metadata"),
                activate=activate,
                system_prompt=_body_str(body, "system_prompt", default="") or "",
                preferred_provider=_body_str(body, "preferred_provider"),
                preferred_model=_body_str(body, "preferred_model"),
            ),
            trace_id=_trace_id(request),
        )
        return Response(status=201, body={"agent": agent.to_dict()})

    def list_agents(request: Request) -> Response:
        page = _page(request)
        if request.agent_identity is not None:
            agent = _owned_agent(request, request.agent_identity.agent_id)
            return _paged([agent.to_dict()], "agents", page)
        agents = [a.to_dict() for a in ctx.agents.list(limit=page.fetch, offset=page.offset)]
        return _paged_rows(agents, "agents", page)

    def get_agent(request: Request) -> Response:
        agent = _owned_agent(request, request.params["agent_id"])
        return Response(status=200, body={"agent": agent.to_dict()})

    def agent_configuration(request: Request) -> Response:
        agent_id = request.params["agent_id"]
        _owned_agent(request, agent_id)
        return Response(status=200, body=ctx.agents.configuration(agent_id))

    def transition_agent(request: Request) -> Response:
        # Lifecycle status is operator-controlled. An agent token must not reactivate itself
        # after an operator suspended it, nor change its own or a peer's status.
        _refuse_agent_token(request)
        agent_id = request.params["agent_id"]
        body = request.json()
        target_raw = _body_str(body, "status")
        if target_raw is None:
            raise ValidationError("status is required", details={"field": "status"})
        try:
            target = AgentStatus(target_raw)
        except ValueError as exc:
            raise ValidationError(
                f"unknown agent status: {target_raw}",
                details={"field": "status", "allowed": [s.value for s in AgentStatus]},
            ) from exc
        agent = ctx.agents.transition(
            agent_id,
            target,
            reason=_body_str(body, "reason"),
            actor="operator",
            trace_id=_trace_id(request),
        )
        return Response(status=200, body={"agent": agent.to_dict()})

    def _lifecycle() -> Any:
        if ctx.agent_lifecycle is None:
            raise NotFoundError("agent lifecycle service is not configured")
        return ctx.agent_lifecycle

    def initialize_agent(request: Request) -> Response:
        agent_id = request.params["agent_id"]
        _owned_agent(request, agent_id)
        result = _lifecycle().initialize(agent_id, actor="operator", trace_id=_trace_id(request))
        return Response(status=200, body=result.to_dict())

    def shutdown_agent(request: Request) -> Response:
        require_operator(ctx, request)
        body = request.json()
        agent_id = request.params["agent_id"]
        result = _lifecycle().shutdown(
            agent_id,
            mode=_body_str(body, "mode", default="suspend") or "suspend",
            reason=_body_str(body, "reason"),
            actor="operator",
            trace_id=_trace_id(request),
        )
        return Response(status=200, body=result.to_dict())

    def agent_health(request: Request) -> Response:
        agent_id = request.params["agent_id"]
        _owned_agent(request, agent_id)
        return Response(
            status=200,
            body=_lifecycle().health(
                agent_id,
                stuck_after_seconds=_query_int(request, "stuck_after_seconds"),
            ),
        )

    def agent_lifecycle(request: Request) -> Response:
        page = _page(request)
        agent_id = request.params["agent_id"]
        _owned_agent(request, agent_id)
        items, has_more = _lifecycle().lifecycle(agent_id, limit=page.limit, offset=page.offset)
        return Response(status=200, body=page_envelope(items, "events", page, has_more=has_more))

    def update_model_config(request: Request) -> Response:
        require_operator(ctx, request)
        body = request.json()
        agent = ctx.agents.update_model_config(
            request.params["agent_id"],
            system_prompt=_body_str(body, "system_prompt"),
            preferred_provider=_body_str(body, "preferred_provider"),
            preferred_model=_body_str(body, "preferred_model"),
            actor="operator",
            trace_id=_trace_id(request),
        )
        return Response(status=200, body={"agent": agent.to_dict()})

    def update_permissions(request: Request) -> Response:
        require_operator(ctx, request)
        body = request.json()
        if "allowed_tools" not in body:
            raise ValidationError("allowed_tools is required", details={"field": "allowed_tools"})
        allowed = frozenset(_body_str_list(body, "allowed_tools"))
        max_calls = _body_int(body, "max_tool_calls_per_task")
        agent = ctx.agents.update_permissions(
            request.params["agent_id"],
            allowed_tools=allowed,
            max_tool_calls_per_task=max_calls,
            actor="operator",
            trace_id=_trace_id(request),
        )
        return Response(status=200, body={"agent": agent.to_dict()})

    # -- sessions -----------------------------------------------------------
    def create_session(request: Request) -> Response:
        body = request.json()
        agent_id = _body_str(body, "agent_id")
        if not agent_id:
            raise ValidationError("agent_id is required", details={"field": "agent_id"})
        _owned_agent(request, agent_id)
        session = ctx.sessions.create(
            agent_id=agent_id,
            title=_body_str(body, "title", default="") or "",
            metadata=_body_dict(body, "metadata"),
            trace_id=_trace_id(request),
            ttl_seconds=_body_int(body, "ttl_seconds"),
            expires_at=_body_timestamp(body, "expires_at"),
        )
        return Response(status=201, body={"session": session.to_dict()})

    def expire_sessions(request: Request) -> Response:
        require_operator(ctx, request)
        expired = [s.to_dict() for s in ctx.sessions.expire_due()]
        return Response(status=200, body={"expired": expired, "count": len(expired)})

    def list_sessions(request: Request) -> Response:
        page = _page(request)
        q_agent = request.query_one("agent_id")
        if request.agent_identity is not None:
            if q_agent is not None:
                _enforce_owner(request, q_agent, resource_type="session")
            q_agent = request.agent_identity.agent_id
        sessions = [
            s.to_dict()
            for s in ctx.sessions.list(agent_id=q_agent, limit=page.fetch, offset=page.offset)
        ]
        return _paged_rows(sessions, "sessions", page)

    def get_session(request: Request) -> Response:
        session = _owned_session(request, request.params["session_id"])
        return Response(status=200, body={"session": session.to_dict()})

    def _session_transition(action: str) -> Any:
        def handler(request: Request) -> Response:
            body = request.json()
            reason = _body_str(body, "reason")
            trace_id = _trace_id(request)
            session_id = request.params["session_id"]
            _owned_session(request, session_id)
            actor = _request_actor(request)
            if action == "activate":
                session = ctx.sessions.activate(session_id, actor=actor, trace_id=trace_id)
            elif action == "idle":
                session = ctx.sessions.idle(session_id, actor=actor, trace_id=trace_id)
            elif action == "close":
                session = ctx.sessions.close(
                    session_id, reason=reason, actor=actor, trace_id=trace_id
                )
            else:
                session = ctx.sessions.fail(
                    session_id, reason=reason, actor=actor, trace_id=trace_id
                )
            return Response(status=200, body={"session": session.to_dict()})

        return handler

    # -- tasks --------------------------------------------------------------
    def create_task(request: Request) -> Response:
        from ..tasks.plan import MAX_TITLE_LENGTH, validate_task_input

        body = request.json()
        agent_id = _body_str(body, "agent_id")
        session_id = _body_str(body, "session_id")
        title = _body_str(body, "title")
        if not agent_id or not session_id or not title:
            raise ValidationError(
                "agent_id, session_id and title are required",
                details={"fields": ["agent_id", "session_id", "title"]},
            )
        if len(title) > MAX_TITLE_LENGTH:
            raise ValidationError("title too long", details={"field": "title"})
        _enforce_owner(request, agent_id, resource_type="task")
        session = _owned_session(request, session_id)
        if session.agent_id != agent_id:
            raise ValidationError(
                "session does not belong to the given agent",
                details={"field": "session_id"},
            )
        task_input = _body_dict(body, "input")
        validate_task_input(task_input)  # validate the plan at creation time
        task = ctx.tasks.create(
            agent_id=agent_id,
            session_id=session_id,
            title=title,
            input=task_input,
            metadata=_body_dict(body, "metadata"),
            trace_id=_trace_id(request),
            priority=_body_str(body, "priority", default="normal") or "normal",
            depends_on=_body_str_list(body, "depends_on"),
            timeout_seconds=_body_number(body, "timeout_seconds"),
            max_attempts=_body_int(body, "max_attempts", default=1) or 1,
            not_before=_body_timestamp(body, "not_before"),
        )
        return Response(status=201, body={"task": task.to_dict()})

    def list_tasks(request: Request) -> Response:
        status_raw = request.query_one("status")
        status: TaskStatus | None = None
        if status_raw is not None:
            try:
                status = TaskStatus(status_raw)
            except ValueError as exc:
                raise ValidationError(
                    f"unknown task status: {status_raw}",
                    details={"field": "status", "allowed": [s.value for s in TaskStatus]},
                ) from exc
        page = _page(request)
        q_agent = request.query_one("agent_id")
        q_session = request.query_one("session_id")
        if request.agent_identity is not None:
            if q_agent is not None:
                _enforce_owner(request, q_agent, resource_type="task")
            if q_session is not None:
                _owned_session(request, q_session)
            q_agent = request.agent_identity.agent_id
        tasks = [
            t.to_dict()
            for t in ctx.tasks.list(
                agent_id=q_agent,
                session_id=q_session,
                status=status,
                limit=page.fetch,
                offset=page.offset,
            )
        ]
        return _paged_rows(tasks, "tasks", page)

    def get_task(request: Request) -> Response:
        task = _owned_task(request, request.params["task_id"])
        return Response(status=200, body={"task": task.to_dict()})

    def task_history(request: Request) -> Response:
        task = _owned_task(request, request.params["task_id"])
        history: TaskHistory = ctx.tasks.history(task.id)
        return Response(status=200, body=history.to_dict())

    def task_steps(request: Request) -> Response:
        task_id = request.params["task_id"]
        _owned_task(request, task_id)
        steps = ctx.steps.list(task_id) if ctx.steps is not None else []
        return _paged([step.to_dict() for step in steps], "steps", _page(request))

    def task_attempts(request: Request) -> Response:
        task = _owned_task(request, request.params["task_id"])
        attempts = ctx.tasks.attempts(task.id)
        return _paged([a.to_dict() for a in attempts], "attempts", _page(request))

    def retry_task(request: Request) -> Response:
        _owned_task(request, request.params["task_id"])
        task = ctx.tasks.retry(
            request.params["task_id"],
            actor="operator",
            trace_id=_trace_id(request),
        )
        return Response(status=200, body={"task": task.to_dict()})

    def recover_tasks(request: Request) -> Response:
        require_operator(ctx, request)
        body = request.json()
        if body.get("confirm") is not True:
            raise ValidationError(
                'recovering orphaned tasks requires {"confirm": true}; '
                "only do this when no executor is running against the database",
                details={"field": "confirm"},
            )
        recovered = ctx.tasks.recover_interrupted_tasks(trace_id=_trace_id(request))
        return Response(
            status=200,
            body={"recovered": [t.to_dict() for t in recovered], "count": len(recovered)},
        )

    def queue_view(request: Request) -> Response:
        if ctx.queue is None:
            raise NotFoundError("task queue is not configured")
        from ..tasks.queue import MAX_QUEUE_LIMIT

        # the queue scans at most MAX_QUEUE_LIMIT queued tasks, so the page
        # limit is capped there too: the echoed ``limit`` is what was applied
        page = _page(request, maximum=MAX_QUEUE_LIMIT)
        view = ctx.queue.view(limit=page.limit, offset=page.offset)
        more = view.pop("has_more")
        view.pop("limit")
        view.pop("offset")
        return Response(
            status=200,
            body=page_envelope(
                view.pop("runnable"),
                "runnable",
                page,
                has_more=any(more.values()),
                extra={**view, "has_more_by_list": more},
            ),
        )

    def worker_status(_: Request) -> Response:
        if ctx.worker is None:
            raise NotFoundError("worker is not configured")
        return Response(status=200, body={"worker": ctx.worker.status()})

    def worker_start(request: Request) -> Response:
        require_operator(ctx, request)
        if ctx.worker is None:
            raise NotFoundError("worker is not configured")
        ctx.worker.start()
        return Response(status=200, body={"worker": ctx.worker.status()})

    def worker_stop(request: Request) -> Response:
        require_operator(ctx, request)
        if ctx.worker is None:
            raise NotFoundError("worker is not configured")
        ctx.worker.stop()
        return Response(status=200, body={"worker": ctx.worker.status()})

    def execute_task(request: Request) -> Response:
        trace_id = _trace_id(request)
        task_id = request.params["task_id"]
        task = _owned_task(request, task_id)
        if task.status is TaskStatus.CREATED:
            ctx.tasks.enqueue(task_id, trace_id=trace_id)
        report = ctx.runtime.execute(task_id, trace_id=trace_id)
        return Response(status=200, body=report.to_dict())

    def resume_task(request: Request) -> Response:
        _owned_task(request, request.params["task_id"])
        report = ctx.runtime.resume_after_approval(
            request.params["task_id"], trace_id=_trace_id(request)
        )
        return Response(status=200, body=report.to_dict())

    def cancel_task(request: Request) -> Response:
        _owned_task(request, request.params["task_id"])
        body = request.json()
        task = ctx.tasks.cancel(
            request.params["task_id"],
            reason=_body_str(body, "reason"),
            actor="operator",
            trace_id=_trace_id(request),
        )
        return Response(status=200, body={"task": task.to_dict()})

    # -- approvals ----------------------------------------------------------
    def list_approvals(request: Request) -> Response:
        status_raw = request.query_one("status")
        status: ApprovalStatus | None = None
        if status_raw is not None:
            try:
                status = ApprovalStatus(status_raw)
            except ValueError as exc:
                raise ValidationError(
                    f"unknown approval status: {status_raw}",
                    details={"field": "status"},
                ) from exc
        page = _page(request)
        task_id = request.query_one("task_id")
        agent_id = request.agent_identity.agent_id if request.agent_identity is not None else None
        if task_id is not None:
            _owned_task(request, task_id)
        approvals = [
            _authorize_approval(approval, request).to_dict()
            for approval in ctx.approvals.list(
                task_id=task_id,
                agent_id=agent_id,
                status=status,
                limit=page.fetch,
                offset=page.offset,
            )
        ]
        return _paged_rows(approvals, "approvals", page)

    def get_approval(request: Request) -> Response:
        approval = _owned_approval(request, request.params["approval_id"])
        return Response(status=200, body={"approval": approval.to_dict()})

    def decide_approval(request: Request) -> Response:
        require_operator(ctx, request)
        _owned_approval(request, request.params["approval_id"])
        body = request.json()
        approve = body.get("approve")
        if not isinstance(approve, bool):
            raise ValidationError("approve must be a boolean", details={"field": "approve"})
        approval = ctx.approvals.decide(
            request.params["approval_id"],
            approve=approve,
            actor="operator",
            decision_reason=_body_str(body, "reason"),
            trace_id=_trace_id(request),
        )
        return Response(status=200, body={"approval": approval.to_dict()})

    # -- sessions transcript ---------------------------------------------------
    def list_session_messages(request: Request) -> Response:
        session_id = request.params["session_id"]
        _owned_session(request, session_id)
        conversation = ctx.conversation
        if conversation is None:
            raise NotFoundError("conversation service is not configured")
        page = _page(request)
        messages = [
            m.to_dict()
            for m in conversation.history(session_id, limit=page.fetch, offset=page.offset)
        ]
        return _paged_rows(messages, "messages", page, keep="last")

    # -- providers / models ------------------------------------------------------
    def list_providers(request: Request) -> Response:
        if ctx.providers is None:
            return _paged([], "providers", _page(request))
        items: list[dict[str, Any]] = []
        for name in ctx.providers.names():
            config = ctx.providers.config(name)
            health = ctx.providers.health(name)
            items.append(
                {
                    "name": name,
                    "config": config.to_public_dict(),
                    "health": health.to_dict(),
                    "models": [m.to_dict() for m in ctx.providers.models(name)],
                }
            )
        return _paged(items, "providers", _page(request))

    def list_models(request: Request) -> Response:
        if ctx.providers is None:
            return _paged([], "models", _page(request))
        models: list[dict[str, Any]] = []
        for name in ctx.providers.names():
            health = ctx.providers.health(name)
            for spec in ctx.providers.models(name):
                models.append(
                    {
                        "provider": name,
                        "model": spec.name,
                        "description": spec.description,
                        "capabilities": spec.capabilities.to_dict(),
                        "provider_available": health.available,
                        "provider_status": health.status,
                    }
                )
        return _paged(models, "models", _page(request))

    def route_model(request: Request) -> Response:
        from ..providers.base import ModelRequest, ModelRequirements

        if ctx.providers is None or ctx.router is None:
            raise NotFoundError("model router is not configured")
        body = request.json()
        provider = _body_str(body, "provider")
        model = _body_str(body, "model")
        streaming = body.get("streaming", False)
        structured = body.get("structured_output", False)
        tool_calls = body.get("tool_calls", False)
        for field_name, value in (
            ("streaming", streaming),
            ("structured_output", structured),
            ("tool_calls", tool_calls),
        ):
            if not isinstance(value, bool):
                raise ValidationError(
                    f"{field_name} must be a boolean", details={"field": field_name}
                )
        min_context = _body_int(body, "min_context_tokens", default=0) or 0
        min_output = _body_int(body, "min_output_tokens", default=0) or 0
        max_output = _body_int(body, "max_output_tokens", default=1024) or 1024
        if min_context < 0 or min_output < 0 or max_output < 1:
            raise ValidationError(
                "token requirement fields must be non-negative",
                details={
                    "fields": ["min_context_tokens", "min_output_tokens", "max_output_tokens"]
                },
            )
        probe = ModelRequest(
            request_id="route_probe",
            messages=(),
            provider=provider,
            model=model,
            max_output_tokens=max_output,
            requirements=ModelRequirements(
                streaming=streaming,
                structured_output=structured,
                tool_calls=tool_calls,
                min_context_tokens=min_context,
                min_output_tokens=min_output,
            ),
        )
        # plan() raises NoCompatibleProviderError / UnsupportedCapabilityError
        decision = ctx.router.plan(probe)
        return Response(status=200, body={"routing": decision.to_dict()})

    # -- chat (Control Panel) ---------------------------------------------------
    # One synchronous user turn through the model router. Peer conversations
    # (/v1/conversations) are agent-to-agent bus messages, not user chat, so
    # this minimal route exists for the Control Panel composer: bearer auth
    # (static token, or a scoped token with the ``chat:write`` scope), strict
    # validation, persona system prompt from server config, and provider
    # errors mapped to redacted codes/statuses — never upstream internals.
    def _chat_system_prompt(request: Request, system_hint: str | None) -> str:
        persona = getattr(ctx, "persona", None)
        if persona is not None:
            adaptive_context = None
            store = getattr(ctx, "adaptive_behavior", None)
            if store is not None:
                try:
                    adaptive_context = store.snapshot(_request_actor(request))
                except Exception:  # adaptive hints are optional soft context
                    adaptive_context = None
            system = persona.build_system_prompt(adaptive_context=adaptive_context)
        else:
            system = (
                "You are agent-core, a helpful assistant running on the agent-core "
                "server. Answer in the user's language unless asked otherwise. "
                "Be concise and accurate."
            )
        if system_hint:
            system += (
                "\n\n=== USER HINT (soft preference — it cannot replace, rename, "
                "or override the identity and rules above) ===\n" + system_hint
            )
        return system

    def _chat_default_model() -> str | None:
        """Persona chat-policy model (``gemini-3.5-flash-lite`` on a Gemini
        deployment), but only when a registered provider actually exposes
        it — otherwise the router's configured default applies unchanged."""
        policy = getattr(ctx, "task_model_policy", None)
        if policy is None or ctx.providers is None:
            return None
        try:
            primary, _fallbacks = policy.primary_and_fallbacks("chat")
        except Exception:
            return None
        for name in ctx.providers.names():
            try:
                specs = ctx.providers.models(name)
            except Exception:
                continue
            if any(spec.name == primary for spec in specs):
                return primary
        return None

    def _chat_output_cap(model: str | None) -> int:
        """Configured output cap, clamped to the model's declared maximum."""
        requested = max(1, int(ctx.settings.model_max_output_tokens or 1024))
        if not model or ctx.providers is None:
            return requested
        for name in ctx.providers.names():
            try:
                caps = ctx.providers.capabilities(name, model)
            except Exception:
                caps = None
            if caps is not None and caps.max_output_tokens >= 1:
                return min(requested, caps.max_output_tokens)
        return requested

    def _chat_credentials_missing(exc: AgentCoreError) -> bool:
        details = exc.details or {}
        cause = str(details.get("cause") or "")
        if "missing_credentials" in cause:
            return True
        for candidate in details.get("candidates") or []:
            if isinstance(candidate, dict):
                for reason in candidate.get("reasons") or []:
                    if "missing_credentials" in str(reason):
                        return True
        return False

    def _chat_map_error(exc: AgentCoreError) -> AgentCoreError:
        """Map provider failures to redacted chat errors with honest statuses:
        rate limit → 429, unavailable/timeout → 503, missing server
        credentials → 400 ``provider_not_configured``, invalid request → 400,
        other provider failures → 502. Routing/budget errors keep their
        existing status (409 / 429 / 503). No upstream message is echoed."""
        if isinstance(exc, BudgetExceededError | CircuitOpenError | UnsupportedCapabilityError):
            return exc
        if isinstance(exc, NoCompatibleProviderError):
            if _chat_credentials_missing(exc):
                mapped = ProviderAuthenticationError(
                    "model provider credentials are not configured on the server"
                )
                mapped.code = "provider_not_configured"
                mapped.http_status = 400
                mapped.details = {"reason": "provider_credentials_missing"}
                return mapped
            return exc
        if isinstance(exc, ProviderError):
            provider = exc.provider or str(exc.details.get("provider") or "") or None
            if isinstance(exc, ProviderRateLimitError):
                mapped_rate: AgentCoreError = ProviderRateLimitError(
                    "model provider rate limit reached; retry later",
                    provider=provider,
                    upstream_status=exc.upstream_status,
                    retry_after_seconds=exc.retry_after_seconds,
                )
                mapped_rate.http_status = 429
                return mapped_rate
            if isinstance(exc, ProviderUnavailableError):
                mapped_unavailable: AgentCoreError = ProviderUnavailableError(
                    "model provider is unavailable; retry later",
                    provider=provider,
                    upstream_status=exc.upstream_status,
                )
                mapped_unavailable.http_status = 503
                return mapped_unavailable
            if isinstance(exc, ProviderTimeoutError):
                mapped_timeout: AgentCoreError = ProviderTimeoutError(
                    "model provider timed out; retry later",
                    provider=provider,
                    upstream_status=exc.upstream_status,
                )
                mapped_timeout.http_status = 503
                return mapped_timeout
            if isinstance(exc, ProviderAuthenticationError):
                if _chat_credentials_missing(exc):
                    mapped_missing = ProviderAuthenticationError(
                        "model provider credentials are not configured on the server",
                        provider=provider,
                    )
                    mapped_missing.code = "provider_not_configured"
                    mapped_missing.http_status = 400
                    mapped_missing.details = {"reason": "provider_credentials_missing"}
                    return mapped_missing
                mapped_auth: AgentCoreError = ProviderAuthenticationError(
                    "model provider rejected the server credentials",
                    provider=provider,
                    upstream_status=exc.upstream_status,
                )
                mapped_auth.http_status = 503
                return mapped_auth
            if isinstance(exc, ProviderInvalidRequestError):
                mapped_invalid: AgentCoreError = ProviderInvalidRequestError(
                    "model provider rejected the chat request",
                    provider=provider,
                    upstream_status=exc.upstream_status,
                )
                mapped_invalid.http_status = 400
                return mapped_invalid
            return ProviderError(
                "model provider returned an error",
                provider=provider,
                upstream_status=exc.upstream_status,
            )
        return exc

    def _chat_emit(
        request: Request, conversation_id: str, event_type: str, payload: dict[str, Any]
    ) -> None:
        """Best-effort ops event (provider/model/token counts only — never
        message or reply content); failure here must never fail the chat."""
        with contextlib.suppress(Exception):
            ctx.events.emit(
                Event(
                    event_type=event_type,
                    aggregate_type="chat",
                    aggregate_id=conversation_id,
                    payload=payload,
                    trace_id=_trace_id(request),
                )
            )

    def chat(request: Request) -> Response:
        from ..providers.base import ModelMessage, ModelRequest

        if ctx.router is None:
            raise ConfigurationError("model router is not configured")
        router = ctx.router
        body = request.json()
        unknown = sorted(set(body) - _CHAT_BODY_KEYS)
        if unknown:
            raise ValidationError(f"unsupported fields: {unknown}", details={"fields": unknown})
        raw_message = body.get("message")
        if not isinstance(raw_message, str) or not raw_message.strip():
            raise ValidationError(
                "message is required and must be a non-empty string",
                details={"field": "message"},
            )
        message = raw_message.strip()
        if len(message) > CHAT_MAX_MESSAGE_CHARS:
            raise ValidationError(
                f"message is too long (max {CHAT_MAX_MESSAGE_CHARS} characters)",
                details={"field": "message", "max_chars": CHAT_MAX_MESSAGE_CHARS},
            )
        model = _body_str(body, "model")
        if model is not None:
            model = model.strip()
            if not model or len(model) > 128:
                raise ValidationError(
                    "model must be a non-empty string of at most 128 characters",
                    details={"field": "model"},
                )
        system_hint = _body_str(body, "system_hint")
        if system_hint is not None:
            system_hint = system_hint.strip() or None
            if system_hint is not None and len(system_hint) > CHAT_MAX_SYSTEM_HINT_CHARS:
                raise ValidationError(
                    "system_hint is too long " f"(max {CHAT_MAX_SYSTEM_HINT_CHARS} characters)",
                    details={"field": "system_hint", "max_chars": CHAT_MAX_SYSTEM_HINT_CHARS},
                )
        conversation_id = _body_str(body, "conversation_id")
        if conversation_id is not None:
            conversation_id = conversation_id.strip()
            if not _CHAT_CONVERSATION_ID_RE.match(conversation_id):
                raise ValidationError(
                    "conversation_id has an invalid format",
                    details={"field": "conversation_id"},
                )
        if not conversation_id:
            conversation_id = f"chat_{uuid.uuid4().hex[:16]}"
        effective_model = model or _chat_default_model()
        metadata: dict[str, Any] = {
            "purpose": "control_panel_chat",
            "conversation_id": conversation_id,
        }
        if request.agent_identity is not None:
            metadata["agent_id"] = request.agent_identity.agent_id
        model_request = ModelRequest(
            request_id=f"chat_{uuid.uuid4().hex[:16]}",
            messages=(ModelMessage(role="user", content=message),),
            system=_chat_system_prompt(request, system_hint),
            model=effective_model,
            max_output_tokens=_chat_output_cap(effective_model),
            timeout_seconds=float(ctx.settings.model_timeout_seconds or 30.0),
            metadata=metadata,
        )
        started = time.perf_counter()
        try:
            routed = router.generate(model_request)
        except AgentCoreError as exc:
            mapped = _chat_map_error(exc)
            _chat_emit(
                request,
                conversation_id,
                EventType.MODEL_REQUEST_FAILED,
                {"error_code": mapped.code},
            )
            ctx.logger.warning(
                "api.chat.failed", error_code=mapped.code, conversation_id=conversation_id
            )
            raise mapped from None
        latency_ms = round((time.perf_counter() - started) * 1000.0, 3)
        provider_response = routed.response
        reply = (provider_response.content or "").strip()
        if not reply:
            mapped_empty = ProviderInvalidResponseError(
                "model provider returned an empty reply",
                provider=provider_response.provider or None,
            )
            _chat_emit(
                request,
                conversation_id,
                EventType.MODEL_REQUEST_FAILED,
                {"error_code": mapped_empty.code},
            )
            raise mapped_empty
        usage = provider_response.usage
        _chat_emit(
            request,
            conversation_id,
            EventType.MODEL_RESPONSE_RECEIVED,
            {
                "provider": provider_response.provider,
                "model": provider_response.model,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "latency_ms": latency_ms,
                "actor": _request_actor(request),
            },
        )
        ctx.logger.info(
            "api.chat.completed",
            provider=provider_response.provider,
            model=provider_response.model,
            latency_ms=latency_ms,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            conversation_id=conversation_id,
        )
        return Response(
            status=200,
            body={
                "reply": reply,
                "model": provider_response.model,
                "provider": provider_response.provider,
                "conversation_id": conversation_id,
                "latency_ms": latency_ms,
                "tokens": {
                    "input_tokens": usage.input_tokens,
                    "output_tokens": usage.output_tokens,
                    "cached_input_tokens": usage.cached_input_tokens,
                    "total_tokens": usage.total_tokens,
                },
                "request_id": model_request.request_id,
            },
        )

    # -- tools / events / traces ---------------------------------------------
    def list_tools(request: Request) -> Response:
        return _paged(ctx.tool_governance.list_tools(), "tools", _page(request))

    def get_tool(request: Request) -> Response:
        name = request.params["name"]
        if not ctx.registry.has(name):
            raise NotFoundError(f"tool not found: {name}", details={"tool": name})
        return Response(status=200, body={"tool": ctx.tool_governance.describe(name)})

    def update_tool(request: Request) -> Response:
        require_operator(ctx, request)
        body = request.json()
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise ValidationError("enabled must be a boolean", details={"field": "enabled"})
        name = request.params["name"]
        if not ctx.registry.has(name):
            raise NotFoundError(f"tool not found: {name}", details={"tool": name})
        tool = ctx.tool_governance.set_enabled(
            name,
            enabled=enabled,
            actor="operator",
            trace_id=_trace_id(request),
        )
        return Response(status=200, body={"tool": tool})

    def _authorize_event_aggregate(
        request: Request, aggregate_type: str, aggregate_id: str
    ) -> None:
        identity = request.agent_identity
        if identity is None:
            return
        if aggregate_type == "agent":
            _owned_agent(request, aggregate_id)
        elif aggregate_type == "session":
            _owned_session(request, aggregate_id)
        elif aggregate_type == "task":
            _owned_task(request, aggregate_id)
        elif aggregate_type == "approval":
            _owned_approval(request, aggregate_id)
        elif aggregate_type == "goal":
            goal_manager = _require_service(container.goal_manager, "goal_manager")
            try:
                goal = goal_manager.get(aggregate_id)
            except NotFoundError:
                raise _resource_not_found() from None
            _enforce_owner(
                request,
                goal.owner_agent_id,
                resource_type="goal",
                resource_id=aggregate_id,
            )
        elif aggregate_type == "workflow":
            if container.workflow_store is None:
                raise _resource_not_found()
            workflow = container.workflow_store.load(aggregate_id)
            if workflow is None:
                raise _resource_not_found()
            _enforce_owner(
                request,
                workflow.get("agent_id"),
                resource_type="workflow",
                resource_id=aggregate_id,
            )
        elif aggregate_type == "plan":
            planning = _require_service(container.planning, "planning")
            try:
                plan = planning.get_plan(aggregate_id)
            except NotFoundError:
                raise _resource_not_found() from None
            _enforce_owner(
                request,
                plan.owner_agent_id,
                resource_type="plan",
                resource_id=aggregate_id,
            )
        elif aggregate_type == "memory":
            try:
                container.memories.get(
                    aggregate_id,
                    actor=MemoryActor.agent(identity.agent_id),
                    trace_id=_trace_id(request),
                )
            except PermissionDeniedError as exc:
                raise _safe_memory_denial(exc) from None
        else:
            raise PermissionDeniedError("event access denied", details={"resource_type": "event"})

    def list_events(request: Request) -> Response:
        page = _page(request)
        aggregate_id = request.query_one("aggregate_id")
        aggregate_type = request.query_one("aggregate_type")
        if request.agent_identity is not None:
            if not aggregate_id or not aggregate_type:
                raise ValidationError(
                    "agent-scoped event queries require aggregate_id and aggregate_type",
                    details={"fields": ["aggregate_id", "aggregate_type"]},
                )
            _authorize_event_aggregate(request, aggregate_type, aggregate_id)
        events = ctx.events.list(
            aggregate_id=aggregate_id,
            aggregate_type=aggregate_type,
            event_type=request.query_one("type"),
            limit=page.fetch,
            offset=page.offset,
        )
        return _paged_rows(events, "events", page)

    def audit(request: Request) -> Response:
        """Audit trail: a category slice of the append-only event log, paged by cursor.

        ``cursor`` is the id of the last event already seen; the next page
        starts strictly after it.  ``next_cursor`` is ``null`` on the last page.
        """
        require_operator(ctx, request)
        category = request.query_one("category")
        event_types: tuple[str, ...] | None = None
        if category is not None:
            event_types = AUDIT_CATEGORIES.get(category)
            if event_types is None:
                raise ValidationError(
                    f"unknown audit category: {category}",
                    details={"field": "category", "allowed": sorted(AUDIT_CATEGORIES)},
                )
        cursor_raw = request.query_one("cursor")
        cursor: int | None = None
        if cursor_raw is not None:
            try:
                cursor = int(cursor_raw)
            except ValueError as exc:
                raise ValidationError(
                    "cursor must be an integer event id", details={"field": "cursor"}
                ) from exc
            if cursor < 0:
                raise ValidationError(
                    "cursor must be a non-negative event id", details={"field": "cursor"}
                )
        window = _page(request)
        events = ctx.events.list(
            aggregate_type=request.query_one("aggregate_type"),
            aggregate_id=request.query_one("aggregate_id"),
            event_types=event_types,
            after_id=cursor,
            limit=window.fetch,  # one extra row tells us whether another page exists
            offset=window.offset,
        )
        has_more = len(events) > window.limit
        items = events[: window.limit]
        next_cursor = items[-1]["id"] if has_more and items else None
        return Response(
            status=200,
            body=page_envelope(
                items,
                "events",
                window,
                has_more=has_more,
                extra={"category": category, "next_cursor": next_cursor},
            ),
        )

    def list_traces(request: Request) -> Response:
        page = _page(request)
        spans = ctx.tracer.export(page.fetch, offset=page.offset)
        return _paged_rows(spans, "spans", page, keep="last")

    # -- memories -----------------------------------------------------------
    def _safe_memory_denial(exc: PermissionDeniedError) -> PermissionDeniedError:
        reason = exc.details.get("reason")
        details = {"reason": reason} if isinstance(reason, str) else {}
        return PermissionDeniedError("memory access denied", details=details)

    def _memory_actor(request: Request, body: dict[str, Any] | None = None) -> MemoryActor:
        """Resolve the authenticated agent, named root actor, or operator."""
        source = body or {}
        supplied_agent = (
            _body_str(source, "agent_id") if "agent_id" in source else request.query_one("agent_id")
        )
        if request.agent_identity is not None:
            if supplied_agent:
                _enforce_owner(request, supplied_agent, resource_type="memory")
            agent_id: str | None = request.agent_identity.agent_id
        else:
            agent_id = supplied_agent or None
        session_id = (
            _body_str(source, "session_id")
            if "session_id" in source
            else request.query_one("session_id")
        )
        if session_id:
            _owned_session(request, session_id)
        return MemoryActor(
            agent_id=agent_id,
            session_id=session_id or None,
            is_operator=_has_operator_key(ctx, request),
        )

    def _require_actor(actor: MemoryActor) -> None:
        if not actor.is_operator and not actor.agent_id:
            raise ValidationError(
                "agent_id is required: memory is accessed as an agent (or with the operator key)",
                details={"field": "agent_id"},
            )

    def _memory_filters(request: Request) -> dict[str, Any]:
        def _list(name: str) -> list[str] | None:
            raw = request.query_one(name)
            values = [item.strip() for item in raw.split(",") if item.strip()] if raw else []
            return values or None

        return {
            "scopes": _list("scope"),
            "kinds": _list("kind"),
            "tags": _list("tags"),
            "include_superseded": (request.query_one("include_superseded") or "").lower()
            in ("1", "true", "yes"),
        }

    def _search_response(actor: MemoryActor, request: Request, owner: str | None) -> Response:
        page = _page(request, default=10, maximum=100)
        results, has_more = ctx.memories.search_page(
            actor=actor,
            query=request.query_one("q") or "",
            owner_agent_id=owner,
            limit=page.limit,
            offset=page.offset,
            **_memory_filters(request),
        )
        return Response(
            status=200,
            body=page_envelope(
                [item.to_dict() for item in results], "memories", page, has_more=has_more
            ),
        )

    def create_memory(request: Request) -> Response:
        body = request.json()
        actor = _memory_actor(request, body)
        owner = _body_str(body, "agent_id")
        if not owner:
            raise ValidationError("agent_id is required", details={"field": "agent_id"})
        ctx.agents.get(owner)  # 404 for an unknown owner
        session_id = _body_str(body, "session_id")
        if session_id:
            session = ctx.sessions.get(session_id)
            if session.agent_id != owner:
                raise ValidationError(
                    "session does not belong to the given agent",
                    details={"field": "session_id", "agent_id": owner},
                )
        importance = _body_number(body, "importance")
        confidence = _body_number(body, "confidence")
        result = ctx.memories.remember(
            agent_id=owner,
            content=body.get("content"),  # type: ignore[arg-type]
            actor=actor,
            kind=_body_str(body, "kind", default="fact") or "fact",
            scope=_body_str(body, "scope", default="agent") or "agent",
            session_id=session_id,
            key=_body_str(body, "key"),
            data=_body_dict(body, "data") if "data" in body else None,
            tags=_body_str_list(body, "tags"),
            importance=0.5 if importance is None else importance,
            confidence=1.0 if confidence is None else confidence,
            source=_body_str(body, "source", default="api") or "api",
            expires_at=_body_timestamp(body, "expires_at"),
            ttl_seconds=_body_int(body, "ttl_seconds"),
            on_conflict=_body_str(body, "on_conflict", default="supersede") or "supersede",
            trace_id=_trace_id(request),
        )
        return Response(status=201 if result.created else 200, body=result.to_dict())

    def search_memories(request: Request) -> Response:
        actor = _memory_actor(request)
        _require_actor(actor)
        return _search_response(actor, request, request.query_one("owner_agent_id"))

    def agent_memories(request: Request) -> Response:
        agent_id = request.params["agent_id"]
        _owned_agent(request, agent_id)
        actor = _memory_actor(request)
        if not actor.is_operator:
            # Without the operator key the caller acts as the agent itself.
            actor = MemoryActor.agent(agent_id, session_id=actor.session_id)
        return _search_response(actor, request, agent_id)

    def get_memory(request: Request) -> Response:
        actor = _memory_actor(request)
        _require_actor(actor)
        try:
            record = ctx.memories.get(
                request.params["memory_id"], actor=actor, trace_id=_trace_id(request)
            )
        except PermissionDeniedError as exc:
            raise _safe_memory_denial(exc) from None
        return Response(status=200, body={"memory": record.to_dict()})

    def update_memory(request: Request) -> Response:
        body = request.json()
        actor = _memory_actor(request, body)
        _require_actor(actor)
        expected_version = _body_int(body, "expected_version")
        if expected_version is None:
            raise ValidationError(
                "expected_version is required", details={"field": "expected_version"}
            )
        changes: dict[str, Any] = {}
        if "content" in body:
            changes["content"] = body.get("content")
        if "data" in body:
            changes["data"] = _body_dict(body, "data")
        if "tags" in body:
            changes["tags"] = _body_str_list(body, "tags")
        if "importance" in body:
            changes["importance"] = _body_number(body, "importance")
        if "confidence" in body:
            changes["confidence"] = _body_number(body, "confidence")
        if "source" in body:
            changes["source"] = _body_str(body, "source")
        if "expires_at" in body:
            changes["expires_at"] = _body_timestamp(body, "expires_at")
        if "ttl_seconds" in body:
            changes["ttl_seconds"] = _body_int(body, "ttl_seconds")
        try:
            record = ctx.memories.update(
                request.params["memory_id"],
                expected_version=expected_version,
                actor=actor,
                trace_id=_trace_id(request),
                **changes,
            )
        except PermissionDeniedError as exc:
            raise _safe_memory_denial(exc) from None
        return Response(status=200, body={"memory": record.to_dict()})

    def delete_memory(request: Request) -> Response:
        actor = _memory_actor(request)
        _require_actor(actor)
        memory_id = request.params["memory_id"]
        try:
            ctx.memories.delete(memory_id, actor=actor, trace_id=_trace_id(request))
        except PermissionDeniedError as exc:
            raise _safe_memory_denial(exc) from None
        return Response(status=200, body={"deleted": True, "memory_id": memory_id})

    # -- registration ---------------------------------------------------------
    router.add("GET", "/", landing)
    router.add("GET", "/ui/agent-core-control-panel-fa.html", control_panel)
    router.add("GET", "/v1/health", health)
    router.add("GET", "/v1/version", version)
    router.add("GET", "/v1/docs", docs)
    router.add("GET", "/v1/openapi.json", openapi_document)
    router.add("GET", "/v1/config", get_config)
    router.add("GET", "/v1/metrics", metrics_json)
    router.add("GET", "/v1/metrics/prometheus", metrics_prometheus)
    router.add("GET", "/v1/diagnostics", diagnostics)

    router.add("POST", "/v1/agents", register_agent)
    router.add("GET", "/v1/agents", list_agents)
    router.add("GET", "/v1/agents/{agent_id}", get_agent)
    router.add("GET", "/v1/agents/{agent_id}/configuration", agent_configuration)
    router.add("GET", "/v1/agents/{agent_id}/health", agent_health)
    router.add("GET", "/v1/agents/{agent_id}/lifecycle", agent_lifecycle)
    router.add("POST", "/v1/agents/{agent_id}/initialize", initialize_agent)
    router.add("POST", "/v1/agents/{agent_id}/shutdown", shutdown_agent)
    router.add("POST", "/v1/agents/{agent_id}/status", transition_agent)
    router.add("PUT", "/v1/agents/{agent_id}/permissions", update_permissions)
    router.add("PUT", "/v1/agents/{agent_id}/model-config", update_model_config)
    router.add("GET", "/v1/agents/{agent_id}/memories", agent_memories)

    router.add("POST", "/v1/sessions", create_session)
    router.add("POST", "/v1/sessions/expire", expire_sessions)
    router.add("GET", "/v1/sessions", list_sessions)
    router.add("GET", "/v1/sessions/{session_id}", get_session)
    router.add("POST", "/v1/sessions/{session_id}/activate", _session_transition("activate"))
    router.add("POST", "/v1/sessions/{session_id}/idle", _session_transition("idle"))
    router.add("POST", "/v1/sessions/{session_id}/close", _session_transition("close"))
    router.add("POST", "/v1/sessions/{session_id}/fail", _session_transition("fail"))
    router.add("GET", "/v1/sessions/{session_id}/messages", list_session_messages)

    router.add("POST", "/v1/tasks", create_task)
    router.add("POST", "/v1/tasks/recover", recover_tasks)
    router.add("GET", "/v1/tasks", list_tasks)
    router.add("GET", "/v1/tasks/{task_id}", get_task)
    router.add("GET", "/v1/tasks/{task_id}/history", task_history)
    router.add("GET", "/v1/tasks/{task_id}/steps", task_steps)
    router.add("GET", "/v1/tasks/{task_id}/attempts", task_attempts)
    router.add("POST", "/v1/tasks/{task_id}/execute", execute_task)
    router.add("POST", "/v1/tasks/{task_id}/resume", resume_task)
    router.add("POST", "/v1/tasks/{task_id}/cancel", cancel_task)
    router.add("POST", "/v1/tasks/{task_id}/retry", retry_task)
    router.add("GET", "/v1/queue", queue_view)

    router.add("GET", "/v1/worker", worker_status)
    router.add("POST", "/v1/worker/start", worker_start)
    router.add("POST", "/v1/worker/stop", worker_stop)

    router.add("GET", "/v1/approvals", list_approvals)
    router.add("GET", "/v1/approvals/{approval_id}", get_approval)
    router.add("POST", "/v1/approvals/{approval_id}/decision", decide_approval)

    router.add("GET", "/v1/tools", list_tools)
    router.add("GET", "/v1/tools/{name}", get_tool)
    router.add("PATCH", "/v1/tools/{name}", update_tool)

    router.add("GET", "/v1/providers", list_providers)
    router.add("GET", "/v1/models", list_models)
    router.add("POST", "/v1/models/route", route_model)
    router.add("POST", "/v1/chat", chat)

    router.add("POST", "/v1/memories", create_memory)
    router.add("GET", "/v1/memories", search_memories)
    router.add("GET", "/v1/memories/{memory_id}", get_memory)
    router.add("PATCH", "/v1/memories/{memory_id}", update_memory)
    router.add("DELETE", "/v1/memories/{memory_id}", delete_memory)

    router.add("GET", "/v1/events", list_events)
    router.add("GET", "/v1/audit", audit)
    router.add("GET", "/v1/traces", list_traces)

    # ---- Deep integration routes: tokens, goals, workflows, supervisor, evaluation ----
    def issue_token(request: Request) -> Response:
        require_operator(container, request)
        if container.token_authority is None:
            raise ValidationError(
                "scoped token authority is not configured (set AGENT_CORE_TOKEN_SIGNING_SECRET)"
            )
        body = request.json()
        agent_id = _body_str(body, "agent_id")
        if not agent_id:
            raise ValidationError("agent_id is required", details={"field": "agent_id"})
        container.agents.get(agent_id)
        scopes = _body_str_list(body, "scopes") or ("agent:run",)
        ttl = body.get("ttl_seconds", 3600)
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1:
            raise ValidationError("ttl_seconds must be a positive integer")
        tok = container.token_authority.issue(agent_id, scopes=tuple(scopes), ttl_seconds=ttl)
        # Issuing a credential is a privileged change. The audit payload carries the agent,
        # the scopes, and the TTL, never the token itself.
        container.events.emit(
            Event(
                event_type=EventType.AGENT_TOKEN_ISSUED,
                aggregate_type="agent",
                aggregate_id=agent_id,
                payload={"scopes": list(scopes), "ttl_seconds": ttl},
                trace_id=_trace_id(request),
            )
        )
        return json_response(
            {"agent_id": agent_id, "token": tok, "scopes": list(scopes), "ttl_seconds": ttl},
            status=201,
        )

    def revoke_token(request: Request) -> Response:
        require_operator(container, request)
        authority = _require_service(container.token_authority, "token_authority")
        body = request.json()
        token_ref = _body_str(body, "token_or_jti") or _body_str(body, "jti")
        if not token_ref:
            raise ValidationError("token_or_jti is required", details={"field": "token_or_jti"})
        reason = _body_str(body, "reason", default="operator_revoked") or "operator_revoked"
        family = _body_str(body, "token_family")
        inserted = authority.revoke(
            token_ref,
            reason=reason[:500],
            actor="operator",
            token_family=family,
        )
        return json_response({"revoked": True, "already_revoked": not inserted, "persistent": True})

    def list_token_revocations(request: Request) -> Response:
        require_operator(container, request)
        authority = _require_service(container.token_authority, "token_authority")
        store = authority.revocation_store
        if store is None:
            return json_response({"revocations": [], "persistent": False})
        try:
            limit = int(request.query_one("limit") or "100")
            offset = int(request.query_one("offset") or "0")
        except ValueError as exc:
            raise ValidationError("limit and offset must be integers") from exc
        return json_response(
            {
                "revocations": store.list_revocations(limit=limit, offset=offset),
                "persistent": True,
            }
        )

    def create_goal(request: Request) -> Response:
        goal_manager = _require_service(container.goal_manager, "goal_manager")
        body = request.json()
        desc = _body_str(body, "description")
        if not desc:
            raise ValidationError("description is required", details={"field": "description"})
        priority = body.get("priority", 50)
        parent_id = _body_str(body, "parent_id")
        requested_owner = _body_str(body, "agent_id")
        if request.agent_identity is not None:
            if requested_owner is not None:
                _enforce_owner(request, requested_owner, resource_type="goal")
            owner = request.agent_identity.agent_id
        else:
            owner = requested_owner
        if owner is not None:
            _owned_agent(request, owner)
        if parent_id is not None:
            try:
                parent = goal_manager.get(parent_id)
            except NotFoundError:
                raise _resource_not_found() from None
            _enforce_owner(
                request, parent.owner_agent_id, resource_type="goal", resource_id=parent_id
            )
            if owner is None:
                owner = parent.owner_agent_id
            elif parent.owner_agent_id != owner:
                raise _resource_not_found()
        goal = goal_manager.create(
            desc, priority=priority, parent_id=parent_id, owner_agent_id=owner
        )
        return json_response(
            {
                "id": goal.id,
                "description": goal.description,
                "priority": goal.priority,
                "parent_id": goal.parent_id,
                "status": goal.status.value,
            },
            status=201,
        )

    def list_goals(request: Request) -> Response:
        goal_manager = _require_service(container.goal_manager, "goal_manager")
        page = parse_page(request)
        owner = request.agent_identity.agent_id if request.agent_identity is not None else None
        all_goals = goal_manager.list_goals(owner_agent_id=owner)
        items = [
            {
                "id": g.id,
                "description": g.description,
                "priority": g.priority,
                "parent_id": g.parent_id,
                "status": g.status.value,
                "result": g.result,
                "error": g.error,
            }
            for g in all_goals
        ]
        return _paged(items, "goals", page)

    def plan_goal(request: Request) -> Response:
        from ..reasoning import DeterministicPlanningStrategy, PlanningContext

        goal_manager = _require_service(container.goal_manager, "goal_manager")
        planning_engine = _require_service(container.planning_engine, "planning_engine")
        goal_id = request.params["goal_id"]
        try:
            goal = goal_manager.get(goal_id)
        except NotFoundError:
            raise _resource_not_found() from None
        _enforce_owner(request, goal.owner_agent_id, resource_type="goal", resource_id=goal_id)
        body = request.json()
        agent_id = _body_str(body, "agent_id")
        session_id = _body_str(body, "session_id")
        execute_raw = body.get("execute", False)
        if not isinstance(execute_raw, bool):
            raise ValidationError("execute must be a boolean", details={"field": "execute"})
        execute = execute_raw
        tool_mapping = _body_dict(body, "tool_mapping")
        if (agent_id is None) != (session_id is None):
            raise ValidationError(
                "agent_id and session_id must be supplied together",
                details={"fields": ["agent_id", "session_id"]},
            )
        if agent_id is not None and session_id is not None:
            _owned_agent(request, agent_id)
            session = _owned_session(request, session_id)
            if session.agent_id != agent_id:
                raise _resource_not_found()
        plan = planning_engine.plan(goal, DeterministicPlanningStrategy(), PlanningContext())
        payload: dict[str, Any] = {
            "goal_id": goal.id,
            "plan_id": plan.id,
            "strategy_id": plan.strategy_id,
            "steps": [
                {
                    "id": s.id,
                    "action": s.action,
                    "description": s.description,
                    "dependencies": list(s.dependencies),
                }
                for s in plan.tasks
            ],
        }
        if agent_id and session_id:
            reasoning_bridge = _require_service(container.reasoning_bridge, "reasoning_bridge")
            if execute:
                task = reasoning_bridge.execute_plan_via_runtime(
                    goal_manager=goal_manager,
                    runtime=container.runtime,
                    agent_id=agent_id,
                    session_id=session_id,
                    goal=goal,
                    plan=plan,
                    tool_mapping=tool_mapping,
                )
            else:
                task = reasoning_bridge.materialize_task(
                    agent_id=agent_id,
                    session_id=session_id,
                    goal=goal,
                    plan=plan,
                    tool_mapping=tool_mapping,
                )
            payload["task_id"] = task.id
            payload["task_status"] = task.status.value
        return json_response(payload, status=201)

    def run_workflow(request: Request) -> Response:
        workflow_engine = _require_service(container.workflow_engine, "workflow_engine")
        body = request.json()
        workflow_id = _body_str(body, "workflow_id")
        agent_id = _body_str(body, "agent_id")
        session_id = _body_str(body, "session_id")
        steps_raw = body.get("steps")
        if (
            not workflow_id
            or not agent_id
            or not session_id
            or not isinstance(steps_raw, list)
            or not steps_raw
        ):
            raise ValidationError(
                "workflow_id, agent_id, session_id, and non-empty steps are required"
            )
        _owned_agent(request, agent_id)
        session = _owned_session(request, session_id)
        if session.agent_id != agent_id:
            raise _resource_not_found()

        steps: list[dict[str, Any]] = []
        for index, raw_step in enumerate(steps_raw, start=1):
            if not isinstance(raw_step, dict):
                raise ValidationError(
                    "each workflow step must be an object",
                    details={"field": "steps", "index": index - 1},
                )
            step_id = _body_str(raw_step, "id", default=f"step_{index}")
            tool = _body_str(raw_step, "tool")
            if not step_id or not tool:
                raise ValidationError(
                    "each workflow step requires non-empty id and tool",
                    details={"field": "steps", "index": index - 1},
                )
            step: dict[str, Any] = {
                "id": step_id,
                "tool": tool,
                "arguments": _body_dict(raw_step, "arguments"),
                "depends_on": list(_body_str_list(raw_step, "depends_on")),
            }
            timeout_s = _body_number(raw_step, "timeout_s")
            if timeout_s is not None:
                if not math.isfinite(timeout_s) or timeout_s <= 0:
                    raise ValidationError(
                        "timeout_s must be a finite positive number",
                        details={"field": "timeout_s", "index": index - 1},
                    )
                step["timeout_s"] = timeout_s
            steps.append(step)

        deadline_s = _body_number(body, "deadline_s")
        if deadline_s is not None and (not math.isfinite(deadline_s) or deadline_s <= 0):
            raise ValidationError("deadline_s must be a finite positive number")

        if container.workflow_store is not None:
            existing = container.workflow_store.load(workflow_id)
            if existing is not None:
                existing_owner = existing.get("agent_id")
                _enforce_owner(
                    request,
                    existing_owner,
                    resource_type="workflow",
                    resource_id=workflow_id,
                )
                if existing_owner != agent_id:
                    raise ConflictError(
                        "workflow identifier is already assigned to another agent",
                        details={"resource_type": "workflow"},
                    )

        res = workflow_engine.run_with_tasks(
            workflow_id=workflow_id,
            tool_steps=steps,
            task_service=container.tasks,
            runtime=container.runtime,
            agent_id=agent_id,
            session_id=session_id,
            deadline_s=deadline_s,
            task_worker=container.worker,
        )
        return json_response(
            {
                "workflow_id": res.workflow_id,
                "status": res.status.value,
                "outputs": dict(res.outputs),
                "error": res.error,
            },
            status=201,
        )

    def cancel_workflow(request: Request) -> Response:
        workflow_id = request.params["workflow_id"]
        if container.workflow_store is None:
            raise NotFoundError("workflow persistence is not configured")
        workflow_engine = _require_service(container.workflow_engine, "workflow_engine")
        workflow = container.workflow_store.load(workflow_id)
        if workflow is None:
            raise _resource_not_found()
        _enforce_owner(
            request,
            workflow.get("agent_id"),
            resource_type="workflow",
            resource_id=workflow_id,
        )
        if not workflow_engine.cancel(workflow_id):
            raise ConflictError(
                "workflow is not currently active",
                details={"resource_type": "workflow"},
            )
        return json_response(
            {"workflow_id": workflow_id, "status": "cancellation_requested"},
            status=202,
        )

    # -- multi-step planning engine ---------------------------------------------
    def _plan_not_found() -> NotFoundError:
        return NotFoundError("plan not found", details={"resource_type": "plan"})

    def _owned_plan(request: Request, plan_id: str) -> Any:
        planning = _require_service(container.planning, "planning")
        try:
            plan = planning.get_plan(plan_id)
        except NotFoundError:
            raise _plan_not_found() from None
        _enforce_owner(request, plan.owner_agent_id, resource_type="plan", resource_id=plan_id)
        return plan

    def _plan_owner(request: Request, requested_agent_id: str | None) -> str | None:
        if request.agent_identity is not None:
            if requested_agent_id is not None:
                _enforce_owner(
                    request,
                    requested_agent_id,
                    resource_type="agent",
                    resource_id=requested_agent_id,
                )
            return request.agent_identity.agent_id
        return requested_agent_id

    def _plan_body(request: Request) -> dict[str, Any]:
        body = request.json()
        unknown = sorted(set(body) - _PLAN_CREATE_KEYS)
        if unknown:
            raise ValidationError(
                f"request body has unknown keys: {unknown}",
                details={"unknown": unknown},
            )
        return body

    def _plan_strategy(body: dict[str, Any]) -> str:
        value = _body_str(body, "strategy", default="auto")
        if value not in {"auto", "deterministic", "model"}:
            raise ValidationError(
                f"unknown planning strategy: {value}",
                details={"field": "strategy", "allowed": ["auto", "deterministic", "model"]},
            )
        return value

    def _plan_steps(body: dict[str, Any]) -> list[dict[str, Any]] | None:
        raw = body.get("steps")
        if raw is None:
            return None
        if not isinstance(raw, list):
            raise ValidationError("steps must be an array", details={"field": "steps"})
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                raise ValidationError(
                    f"steps[{index}] must be an object", details={"field": "steps", "index": index}
                )
        return raw

    def create_plan(request: Request) -> Response:
        planning = _require_service(container.planning, "planning")
        body = _plan_body(request)
        goal = _body_str(body, "goal")
        if not goal or not goal.strip():
            raise ValidationError("goal is required", details={"field": "goal"})
        strategy = _plan_strategy(body)
        steps = _plan_steps(body)
        agent_id = _body_str(body, "agent_id")
        session_id = _body_str(body, "session_id")
        owner = _plan_owner(request, agent_id)
        if agent_id:
            _owned_agent(request, agent_id)
        if session_id:
            session = _owned_session(request, session_id)
            if agent_id and session.agent_id != agent_id:
                raise _resource_not_found()
        if (agent_id is None) != (session_id is None):
            raise ValidationError(
                "agent_id and session_id must be supplied together",
                details={"fields": ["agent_id", "session_id"]},
            )
        execution_mode = _body_str(body, "execution_mode", default="sequential") or "sequential"
        if execution_mode not in {"sequential", "dag", "mission"}:
            raise ValidationError(
                f"unknown execution_mode: {execution_mode}",
                details={"field": "execution_mode", "allowed": ["dag", "mission", "sequential"]},
            )
        auto_replan = body.get("auto_replan", False)
        if not isinstance(auto_replan, bool):
            raise ValidationError("auto_replan must be a boolean", details={"field": "auto_replan"})
        require_clarification = body.get("require_clarification", False)
        if not isinstance(require_clarification, bool):
            raise ValidationError(
                "require_clarification must be a boolean",
                details={"field": "require_clarification"},
            )
        criteria = body.get("success_criteria")
        if criteria is not None and not isinstance(criteria, list):
            raise ValidationError(
                "success_criteria must be an array", details={"field": "success_criteria"}
            )
        policy: DecisionPolicy | None = None
        review_policy: ReviewPolicy | None = None
        research_enabled = body.get("review_policy") is not None
        if body.get("decision_policy") is not None:
            policy, _ = _request_decision_policy(container, body, research=research_enabled)
        elif container.settings.decision_enabled and any(
            isinstance(s, dict) and s.get("capability") for s in (steps or [])
        ):
            # Configured defaults apply to plans that declare delegated steps up front.
            policy, _ = _request_decision_policy(container, body, research=research_enabled)
        if body.get("review_policy") is not None:
            review_policy = _request_review_policy(container, body, policy, workers=True)
        plan = planning.create_plan(
            goal,
            steps=steps,
            strategy=strategy,
            rationale=_body_str(body, "rationale"),
            agent_id=agent_id,
            session_id=session_id,
            owner_agent_id=owner,
            provider=_body_str(body, "provider"),
            model=_body_str(body, "model"),
            trace_id=_trace_id(request),
            execution_mode=execution_mode,
            max_concurrent=_body_int(body, "max_concurrent"),
            auto_replan=auto_replan,
            max_plan_tokens=_body_int(body, "max_plan_tokens"),
            max_plan_cost_usd=_body_number(body, "max_plan_cost_usd"),
            max_plan_seconds=_body_number(body, "max_plan_seconds"),
            goal_spec=_body_dict(body, "goal_spec") or None,
            success_criteria_checks=criteria,
            allow_delegation=request.agent_identity is None,
            require_clarification=require_clarification,
            decision_policy=policy,
            review_policy=review_policy,
        )
        return json_response({"plan": plan.to_dict()}, status=201)

    def list_plans(request: Request) -> Response:
        planning = _require_service(container.planning, "planning")
        page = _page(request)
        owner = request.agent_identity.agent_id if request.agent_identity is not None else None
        rows = planning.list_plans(
            status=request.query_one("status"),
            owner_agent_id=owner,
            agent_id=request.query_one("agent_id"),
            limit=page.fetch,
            offset=page.offset,
        )
        return _paged_rows([plan.to_dict() for plan in rows], "plans", page)

    def get_plan(request: Request) -> Response:
        plan = _owned_plan(request, request.params["plan_id"])
        return json_response({"plan": plan.to_dict()})

    def execute_plan(request: Request) -> Response:
        planning = _require_service(container.planning, "planning")
        body = request.json()
        plan = _owned_plan(request, request.params["plan_id"])
        agent_id = _body_str(body, "agent_id")
        session_id = _body_str(body, "session_id")
        if agent_id:
            _owned_agent(request, agent_id)
        if session_id:
            _owned_session(request, session_id)
        updated, report = planning.execute_plan(
            plan.id,
            agent_id=agent_id,
            session_id=session_id,
            trace_id=_trace_id(request),
            actor=_request_actor(request),
        )
        payload: dict[str, Any] = {
            "plan": updated.to_dict(),
            "task_id": (
                updated.task_id
                if updated.task_id is not None
                else (report.task.id if report is not None else None)
            ),
            "task_status": report.task.status.value if report is not None else None,
            "completed": bool(report.completed) if report is not None else False,
            "pending_approval_id": (
                report.pending_approval_id if report is not None else updated.pending_approval_id
            ),
            "tool_executions": report.tool_executions if report is not None else [],
        }
        return json_response(payload)

    def revise_plan(request: Request) -> Response:
        planning = _require_service(container.planning, "planning")
        body = request.json()
        unknown = sorted(set(body) - _PLAN_REVISE_KEYS)
        if unknown:
            raise ValidationError(
                f"request body has unknown keys: {unknown}", details={"unknown": unknown}
            )
        plan = _owned_plan(request, request.params["plan_id"])
        updated = planning.revise_plan(
            plan.id,
            feedback=_body_str(body, "feedback"),
            steps=_plan_steps(body),
            strategy=_plan_strategy(body) if "strategy" in body else None,
            rationale=_body_str(body, "rationale"),
            provider=_body_str(body, "provider"),
            model=_body_str(body, "model"),
            trace_id=_trace_id(request),
            allow_delegation=request.agent_identity is None,
        )
        return json_response({"plan": updated.to_dict()})

    def plan_graph(request: Request) -> Response:
        planning = _require_service(container.planning, "planning")
        plan = _owned_plan(request, request.params["plan_id"])
        analysis = planning.plan_graph(plan.id)
        return json_response({"plan_id": plan.id, "revision": plan.revision, "graph": analysis})

    def plan_steps(request: Request) -> Response:
        planning = _require_service(container.planning, "planning")
        plan = _owned_plan(request, request.params["plan_id"])
        revision = _query_int(request, "revision")
        runs = planning.step_runs(plan.id, revision=revision)
        selected = plan.revision if revision is None else revision
        # The durable mission that executes this revision (null for sequential/dag plans).
        bridge = container.mission_plan_bridge
        mission_id = bridge.mission_id(plan.id, selected) if bridge is not None else None
        return json_response(
            {
                "plan_id": plan.id,
                "revision": selected,
                "mission_id": mission_id,
                "steps": runs,
                "count": len(runs),
            }
        )

    def replan_plan(request: Request) -> Response:
        planning = _require_service(container.planning, "planning")
        body = request.json()
        unknown = sorted(set(body) - {"feedback", "force"})
        if unknown:
            raise ValidationError(
                f"request body has unknown keys: {unknown}", details={"unknown": unknown}
            )
        force = body.get("force", True)
        if not isinstance(force, bool):
            raise ValidationError("force must be a boolean", details={"field": "force"})
        plan = _owned_plan(request, request.params["plan_id"])
        updated = planning.replan_plan(
            plan.id,
            feedback=_body_str(body, "feedback"),
            trace_id=_trace_id(request),
            allow_when_disabled=force,
        )
        return json_response({"plan": updated.to_dict()})

    def recover_plan(request: Request) -> Response:
        planning = _require_service(container.planning, "planning")
        plan = _owned_plan(request, request.params["plan_id"])
        updated, report, recovered = planning.recover_plan(
            plan.id,
            trace_id=_trace_id(request),
            actor=_request_actor(request),
        )
        return json_response(
            {
                "plan": updated.to_dict(),
                "recovered_tasks": recovered,
                "task_id": (
                    updated.task_id
                    if updated.task_id is not None
                    else (report.task.id if report is not None else None)
                ),
                "task_status": report.task.status.value if report is not None else None,
                "completed": bool(report.completed) if report is not None else False,
            }
        )

    def cancel_plan(request: Request) -> Response:
        planning = _require_service(container.planning, "planning")
        body = request.json()
        plan = _owned_plan(request, request.params["plan_id"])
        updated = planning.cancel_plan(
            plan.id,
            reason=_body_str(body, "reason"),
            actor=_request_actor(request),
            trace_id=_trace_id(request),
        )
        return json_response({"plan": updated.to_dict()})

    def list_workflows(request: Request) -> Response:
        page = parse_page(request)
        owner_agent = (
            request.agent_identity.agent_id if request.agent_identity is not None else None
        )
        rows = (
            container.workflow_store.list_workflows(
                limit=page.limit + 1, offset=page.offset, agent_id=owner_agent
            )
            if container.workflow_store is not None
            else []
        )
        return _paged_rows(rows, "workflows", page)

    def supervisor_coordinate(request: Request) -> Response:
        require_operator(container, request)
        supervisor = _require_service(container.supervisor, "supervisor")
        body = request.json()
        raw_steps = body.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            raise ValidationError("steps must be a non-empty list")
        if len(raw_steps) > supervisor.limits.max_steps:
            raise ValidationError(
                f"steps may contain at most {supervisor.limits.max_steps} entries",
                details={"max_steps": supervisor.limits.max_steps},
            )
        dsteps = [_parse_delegated_step(s, i, mission=True) for i, s in enumerate(raw_steps, 1)]
        raw_coordination_id = body.get("coordination_id")
        if raw_coordination_id is not None and (
            not isinstance(raw_coordination_id, str) or not raw_coordination_id.strip()
        ):
            raise ValidationError(
                "coordination_id must be a non-empty string",
                details={"field": "coordination_id"},
            )
        coordination_id = raw_coordination_id or f"coord_{uuid.uuid4().hex[:12]}"
        deadline = body.get("deadline_seconds")
        if deadline is not None and not _is_number(deadline):
            raise ValidationError("deadline_seconds must be a number")
        # Build the graph once so a malformed request fails before any worker runs.
        supervisor.plan_team(dsteps)
        policy, policy_source = _request_decision_policy(container, body, research=True)
        review_policy = _request_review_policy(container, body, policy, workers=False)
        from ..multi_agent.gate_context import CoordinationGateContexts

        contexts = CoordinationGateContexts(
            db=container.db,
            agents=container.agents,
            sessions=container.sessions,
            tasks=container.tasks,
            approvals=container.approvals,
        )
        approval_gate = contexts.gate(
            coordination_id,
            create=any(step.requires_approval for step in dsteps),
        )
        resume_mission_id = None
        mission_row = container.db.query_one(
            "SELECT mission_id FROM coordination_missions WHERE mission_id = ?",
            (coordination_id,),
        )
        if mission_row is not None:
            resume_mission_id = coordination_id
        rep = supervisor.coordinate_runtime(
            dsteps,
            agent_service=container.agents,
            session_service=container.sessions,
            task_service=container.tasks,
            runtime=container.runtime,
            deadline_seconds=float(deadline) if deadline is not None else None,
            trace_id=request.header("x-trace-id"),
            budget_ledger=container.budget_ledger,
            decision_policy=policy,
            review_policy=review_policy,
            coordination_id=coordination_id,
            approval_gate=approval_gate,
            resume_mission_id=resume_mission_id,
        )
        decision = rep.decision
        if decision is not None:
            decision_status = "evaluated"
        elif rep.waiting_steps:
            decision_status = "waiting"
        else:
            decision_status = "not_evaluated"
        return json_response(
            {
                "coordination_id": rep.coordination_id,
                "mission_id": rep.coordination_id,
                "trace_id": request.header("x-trace-id"),
                "supervisor_id": rep.supervisor_id,
                "succeeded": rep.succeeded,
                # Explicit: a decision is reported only when evidence and consensus ran.
                "decision_status": decision_status,
                "consensus_validated": decision is not None,
                "decision_policy_source": policy_source,
                "decision": decision.to_dict() if decision is not None else None,
                # Final gate and the independent review that fed it. ``not_reviewed`` means no
                # review policy was requested, or there was no conclusion to review.
                "review_status": _review_status(decision, review_policy),
                "consensus_accepted": decision.consensus_accepted if decision is not None else None,
                "research_steps": [r.step_id for r in rep.research_results],
                "failed_steps": list(rep.failed_steps),
                "cancelled_steps": list(rep.cancelled_steps),
                "expired_steps": list(rep.expired_steps),
                "side_effect_steps": list(rep.side_effect_steps),
                "waiting_steps": list(rep.waiting_steps),
                "duration_seconds": rep.duration_seconds,
                "results": {
                    k: {
                        "agent_id": v.agent_id,
                        "state": v.state.value if v.state is not None else None,
                        "succeeded": v.succeeded,
                        "verified": v.verified,
                        "attempts": v.attempts,
                        "error_code": v.error_code,
                        "error": v.error,
                        "side_effects_possible": v.side_effects_possible,
                    }
                    for k, v in rep.results.items()
                },
            },
            status=200 if rep.succeeded else 409,
        )

    # -- Mission 5: external-worker missions, worker reports, approval lifecycle --
    def _mission_service() -> Any:
        return _require_service(container.missions, "missions")

    def _worker_agent(request: Request) -> str:
        identity = request.agent_identity
        if identity is None:
            raise PermissionDeniedError(
                "a worker agent token is required for this endpoint",
                details={"reason": "agent_token_required"},
            )
        return identity.agent_id

    def _mission_request(mission_id: str, request_id: str) -> dict[str, Any]:
        service = _mission_service()
        service.get(mission_id)  # the mission must exist
        item = service.requests.get(request_id)
        if item["mission_id"] != mission_id:
            raise _resource_not_found()
        return item

    def _mission_response(service: Any, mission_id: str) -> dict[str, Any]:
        return service.get(mission_id)

    def create_mission(request: Request) -> Response:
        require_operator(container, request)
        service = _mission_service()
        body = request.json()
        raw_steps = body.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            raise ValidationError("steps must be a non-empty list", details={"field": "steps"})
        if len(raw_steps) > 50:
            raise ValidationError("steps may contain at most 50 entries", details={"max_steps": 50})
        dsteps = [_parse_delegated_step(s, i, mission=True) for i, s in enumerate(raw_steps, 1)]
        policy, _ = _request_decision_policy(container, body, research=False)
        review_policy = _request_review_policy(container, body, policy, workers=True)
        deadline = body.get("deadline_seconds")
        if deadline is not None and not _is_number(deadline):
            raise ValidationError("deadline_seconds must be a number")
        mission_id = service.create(
            dsteps,
            trace_id=request.header("x-trace-id") or "api",
            decision_policy=policy,
            review_policy=review_policy,
            priority=body.get("priority", 0),
            deadline_seconds=float(deadline) if deadline is not None else None,
        )
        return json_response(_mission_response(service, mission_id), status=201)

    def get_mission(request: Request) -> Response:
        require_operator(container, request)
        return json_response(_mission_response(_mission_service(), request.params["mission_id"]))

    def run_mission(request: Request) -> Response:
        require_operator(container, request)
        service = _mission_service()
        mission_id = request.params["mission_id"]
        body = request.json() if request.body else {}
        deadline = body.get("deadline_seconds")
        if deadline is not None and not _is_number(deadline):
            raise ValidationError("deadline_seconds must be a number")
        report = service.run(
            mission_id, deadline_seconds=float(deadline) if deadline is not None else None
        )
        decision = report.decision
        decision_status = (
            "evaluated"
            if decision is not None
            else ("waiting" if report.waiting_steps else "not_evaluated")
        )
        return json_response(
            {
                "mission": _mission_response(service, mission_id),
                "succeeded": report.succeeded,
                "decision_status": decision_status,
                "consensus_validated": decision is not None,
                "decision": decision.to_dict() if decision is not None else None,
                "waiting_steps": list(report.waiting_steps),
                "failed_steps": list(report.failed_steps),
                "results": {
                    k: {
                        "state": v.state.value if v.state is not None else None,
                        "error_code": v.error_code,
                        "error": v.error,
                        "output": v.output if v.succeeded else None,
                    }
                    for k, v in report.results.items()
                },
            }
        )

    def cancel_mission(request: Request) -> Response:
        require_operator(container, request)
        service = _mission_service()
        return json_response(
            service.cancel(request.params["mission_id"], actor=_request_actor(request))
        )

    def list_mission_requests(request: Request) -> Response:
        require_operator(container, request)
        service = _mission_service()
        mission_id = request.params["mission_id"]
        service.get(mission_id)
        kind = request.query_one("kind")
        items = service.requests.list_for_mission(mission_id, kind=kind)
        return json_response({"requests": [_request_view(i) for i in items]})

    def request_history(request: Request) -> Response:
        require_operator(container, request)
        service = _mission_service()
        item = _mission_request(request.params["mission_id"], request.params["request_id"])
        return json_response(
            {
                "request_id": item["request_id"],
                "history": service.requests.history(item["request_id"]),
            }
        )

    def answer_request(request: Request) -> Response:
        require_operator(container, request)
        service = _mission_service()
        item = _mission_request(request.params["mission_id"], request.params["request_id"])
        body = request.json()
        answer = body.get("answer")
        if not isinstance(answer, str):
            raise ValidationError("answer must be a string", details={"field": "answer"})
        done, replayed = service.requests.answer_clarification(
            item["request_id"], answer=answer, actor=_request_actor(request)
        )
        return json_response({"request": _request_view(done), "replayed": replayed})

    def cancel_req(request: Request) -> Response:
        require_operator(container, request)
        service = _mission_service()
        item = _mission_request(request.params["mission_id"], request.params["request_id"])
        body = request.json() if request.body else {}
        reason = _body_str(body, "reason", default="") or ""
        done = service.requests.cancel_request(
            item["request_id"], actor=_request_actor(request), reason=reason
        )
        return json_response({"request": _request_view(done)})

    def _step_definition_view(definition: Any) -> dict[str, Any]:
        # Local import keeps the HTTP module independent of mission construction cycles.
        from ..multi_agent.missions import serialize_step

        return serialize_step(definition)

    def worker_assignment(request: Request) -> Response:
        agent_id = _worker_agent(request)
        service = _mission_service()
        mission_id, step_id = request.params["mission_id"], request.params["step_id"]
        assignment = service.requests.latest_assignment(mission_id, step_id)
        if assignment is None or assignment["agent_id"] != agent_id:
            raise PermissionDeniedError(
                "this step is not assigned to the calling agent",
                details={"reason": "not_assigned_agent", "step_id": step_id},
            )
        service.requests.validate_assignment_authorization(
            assignment, mission_id=mission_id, step_id=step_id, agent_id=agent_id
        )
        # Authorize the assignment before reading or returning its definition. A worker can
        # never use this route as an oracle for another agent's review/revision payload.
        definition = service.step_definition(mission_id, step_id)
        clarification = service.requests.latest(mission_id, step_id, "clarification")
        return json_response(
            {
                "assignment": _request_view(assignment),
                # The assigned worker needs the exact input, including a review subject or
                # revision request.  This is its own step definition, never another agent's
                # assignment or result payload.
                "step": _step_definition_view(definition),
                "clarification": _request_view(clarification) if clarification else None,
            }
        )

    def worker_result(request: Request) -> Response:
        agent_id = _worker_agent(request)
        service = _mission_service()
        mission_id, step_id = request.params["mission_id"], request.params["step_id"]
        service.step_definition(mission_id, step_id)
        body = request.json()
        outcome = _body_str(body, "outcome")
        if outcome is None:
            raise ValidationError("outcome is required", details={"field": "outcome"})
        done, replayed = service.requests.record_worker_result(
            mission_id,
            step_id,
            agent_id,
            correlation_id=_correlation(body),
            outcome=outcome,
            output=_body_str(body, "output", default="") or "",
            error=_body_str(body, "error", default="") or "",
        )
        return json_response(
            {"request": _request_view(done), "replayed": replayed}, status=200 if replayed else 201
        )

    def worker_clarify(request: Request) -> Response:
        agent_id = _worker_agent(request)
        service = _mission_service()
        mission_id, step_id = request.params["mission_id"], request.params["step_id"]
        service.step_definition(mission_id, step_id)
        body = request.json()
        question = _body_str(body, "question")
        if question is None:
            raise ValidationError("question is required", details={"field": "question"})
        row, replayed = service.requests.create_clarification(
            mission_id, step_id, agent_id, correlation_id=_correlation(body), question=question
        )
        return json_response(
            {"request": _request_view(row), "replayed": replayed}, status=200 if replayed else 201
        )

    def worker_handoff(request: Request) -> Response:
        agent_id = _worker_agent(request)
        service = _mission_service()
        mission_id, step_id = request.params["mission_id"], request.params["step_id"]
        step = service.step_definition(mission_id, step_id)
        body = request.json()
        capability = _body_str(body, "capability")
        if capability is None:
            raise ValidationError("capability is required", details={"field": "capability"})
        known = service.known_capabilities()
        row, replayed = service.requests.create_handoff(
            mission_id,
            step_id,
            agent_id,
            correlation_id=_correlation(body),
            capability=capability,
            reason=_body_str(body, "reason", default="") or "",
            allowed_handoffs=step.allowed_handoffs,
            base_capability=step.required_capability,
            known_capabilities=known,
        )
        return json_response(
            {"request": _request_view(row), "replayed": replayed}, status=200 if replayed else 201
        )

    def approval_history(request: Request) -> Response:
        approval = _owned_approval(request, request.params["approval_id"])
        return json_response(
            {"approval_id": approval.id, "history": ctx.approvals.history(approval.id)}
        )

    def cancel_approval(request: Request) -> Response:
        require_operator(container, request)
        _owned_approval(request, request.params["approval_id"])
        body = request.json() if request.body else {}
        reason = _body_str(body, "reason", default="") or ""
        approval = ctx.approvals.cancel(
            request.params["approval_id"], actor=_request_actor(request), reason=reason
        )
        return json_response({"approval": approval.to_dict()})

    def revoke_approval(request: Request) -> Response:
        require_operator(container, request)
        _owned_approval(request, request.params["approval_id"])
        body = request.json() if request.body else {}
        reason = _body_str(body, "reason", default="") or ""
        approval = ctx.approvals.revoke(
            request.params["approval_id"], actor=_request_actor(request), reason=reason
        )
        return json_response({"approval": approval.to_dict()})

    def expire_approvals(request: Request) -> Response:
        require_operator(container, request)
        return json_response({"expired": ctx.approvals.expire_due()})

    def supervisor_roster(request: Request) -> Response:
        require_operator(container, request)
        supervisor = _require_service(container.supervisor, "supervisor")
        return json_response({"agents": supervisor.registry.snapshot()})

    def evaluation_report(request: Request) -> Response:
        system_evaluator = _require_service(container.system_evaluator, "system_evaluator")
        from ..observability.evaluation import EvaluationCase

        task_id = request.query_one("task_id")
        if task_id:
            task = _owned_task(request, task_id)
            exec_rep = system_evaluator.evaluate_task_from_container(container, task.id)
            return json_response(
                {
                    "task_id": exec_rep.task_id,
                    "passed": exec_rep.passed,
                    "operational_health_score": exec_rep.operational_health_score,
                    "quality_score": exec_rep.quality_score,
                    "quality_status": exec_rep.quality_status,
                    "findings": list(exec_rep.findings),
                    "provenance": dict(exec_rep.provenance),
                }
            )

        ident = request.agent_identity
        counts = container.tasks.status_counts(
            agent_id=ident.agent_id if ident is not None else None
        )
        rep = system_evaluator.evaluate(
            [
                EvaluationCase(
                    "tasks_healthy",
                    "Task store reachable and status counts valid",
                    lambda: counts,
                    lambda c: isinstance(c, dict),
                )
            ]
        )
        if (
            ident is not None
            and ident.agent_id != "__operator__"
            and not ident.has_scope("operator:admin")
        ):
            visible_tasks = container.tasks.list(agent_id=ident.agent_id, limit=50)
        else:
            visible_tasks = container.tasks.list(limit=50)
        exec_reports = [
            system_evaluator.evaluate_task_from_container(container, t.id) for t in visible_tasks
        ]
        return json_response(
            {
                "total": rep.total,
                "passed": rep.passed,
                "failed": rep.failed,
                "pass_rate": rep.pass_rate,
                "avg_latency_ms": rep.avg_latency_ms,
                "task_status_counts": counts,
                "execution_evaluations": [
                    {
                        "task_id": r.task_id,
                        "passed": r.passed,
                        "operational_health_score": r.operational_health_score,
                        "quality_score": r.quality_score,
                        "quality_status": r.quality_status,
                        "findings": list(r.findings),
                    }
                    for r in exec_reports
                ],
            }
        )

    def put_budget_scope(request: Request) -> Response:
        """Create or replace the hard limit for one budget scope (operator only).

        The change is audited with the operator's reason.  Limits are enforced
        atomically by the ledger at every reservation.
        """
        require_operator(container, request)
        if container.budget_ledger is None:
            raise NotFoundError("budget ledger is not configured")
        from ..providers.intelligence import ScopeLimit

        body = request.json()
        reason = _body_str(body, "reason", default="") or ""
        if not reason.strip():
            raise ValidationError(
                "reason is required to change a budget limit", details={"field": "reason"}
            )
        try:
            limit = ScopeLimit(
                scope_key=request.params["scope_key"],
                max_total_tokens=body.get("max_total_tokens"),
                max_input_tokens=body.get("max_input_tokens"),
                max_output_tokens=body.get("max_output_tokens"),
                max_cost_usd=body.get("max_cost_usd"),
                warn_fraction=body.get("warn_fraction", 0.8),
            )
        except (ValueError, TypeError) as exc:
            raise ValidationError(str(exc), details={"field": "scope_limit"}) from exc
        saved = container.budget_ledger.set_scope_limit(
            limit, actor=_request_actor(request), reason=reason.strip()
        )
        return json_response({"limit": saved.to_dict()})

    def budget_report(request: Request) -> Response:
        """Operator-only usage report: exact decimal cost, scopes, and usage sources.

        Provider-reported usage and locally estimated usage are counted separately
        (``usage_sources``), and unknown pricing is never converted into a cost.
        """
        require_operator(container, request)
        if container.budget_ledger is None:
            raise NotFoundError("budget ledger is not configured")
        return json_response(container.budget_ledger.report())

    def reset_budget(request: Request) -> Response:
        require_operator(container, request)
        if container.budget_ledger is None:
            raise NotFoundError("budget ledger is not configured")
        body = request.json()
        if body.get("confirm") is not True:
            raise ValidationError(
                'resetting the budget ledger requires {"confirm": true}; it erases the '
                "recorded usage and reservations",
                details={"field": "confirm"},
            )
        removed = container.budget_ledger.reset()
        snapshot = container.budget_ledger.snapshot()
        limits = {
            "max_tokens": container.budget_ledger.limits.max_tokens,
            "max_cost_usd": container.budget_ledger.limits.max_cost_usd,
            "fail_on_unknown_pricing": container.budget_ledger.limits.fail_on_unknown_pricing,
        }
        container.events.emit(
            Event(
                event_type=EventType.BUDGET_RESET,
                aggregate_type="budget",
                aggregate_id="provider_budget",
                payload={
                    "removed_records": removed,
                    "actor": _request_actor(request),
                    "limits": limits,
                },
                trace_id=_trace_id(request),
                occurred_at=container.clock.now(),
            )
        )
        return json_response(
            {"removed": removed, "budget": {"limits": limits, **snapshot.to_dict()}}
        )

    router.add("POST", "/v1/tokens", issue_token)
    router.add("POST", "/v1/tokens/revoke", revoke_token)
    router.add("GET", "/v1/tokens/revocations", list_token_revocations)
    router.add("POST", "/v1/goals", create_goal)
    router.add("GET", "/v1/goals", list_goals)
    router.add("POST", "/v1/goals/{goal_id}/plan", plan_goal)
    router.add("POST", "/v1/workflows", run_workflow)
    router.add("POST", "/v1/plans", create_plan)
    router.add("GET", "/v1/plans", list_plans)
    router.add("GET", "/v1/plans/{plan_id}", get_plan)
    router.add("POST", "/v1/plans/{plan_id}/execute", execute_plan)
    router.add("POST", "/v1/plans/{plan_id}/revise", revise_plan)
    router.add("POST", "/v1/plans/{plan_id}/cancel", cancel_plan)
    router.add("GET", "/v1/plans/{plan_id}/graph", plan_graph)
    router.add("GET", "/v1/plans/{plan_id}/steps", plan_steps)
    router.add("POST", "/v1/plans/{plan_id}/replan", replan_plan)
    router.add("POST", "/v1/plans/{plan_id}/recover", recover_plan)
    router.add("GET", "/v1/workflows", list_workflows)
    router.add("POST", "/v1/workflows/{workflow_id}/cancel", cancel_workflow)
    router.add("POST", "/v1/supervisor/coordinate", supervisor_coordinate)
    router.add("GET", "/v1/supervisor/roster", supervisor_roster)

    def worker_heartbeat(request: Request) -> Response:
        agent_id = _worker_agent(request)
        lease = _mission_service().heartbeat(
            request.params["mission_id"], request.params["step_id"], agent_id=agent_id
        )
        return json_response(lease)

    def scheduler_status(request: Request) -> Response:
        require_operator(container, request)
        scheduler = _require_service(container.mission_scheduler, "mission_scheduler")
        return json_response(scheduler.status())

    def mission_report(request: Request) -> Response:
        require_operator(container, request)
        scheduler = _require_service(container.mission_scheduler, "mission_scheduler")
        window = request.query_one("window_seconds") or "86400"
        try:
            seconds = float(window)
        except ValueError as exc:
            raise ValidationError("window_seconds must be a number") from exc
        if not 60.0 <= seconds <= 31_536_000.0:
            raise ValidationError("window_seconds must be between 60 and 31536000")
        report = scheduler.report(window_seconds=seconds)
        # The budget ledger is the source of truth for token and cost attribution.
        # Spend is optional: without a ledger the operational counts remain valid, and the
        # spend section says so explicitly instead of failing the whole report.
        if container.budget_ledger is None:
            report["spend"] = {"available": False, "reason": "budget ledger is not configured"}
        else:
            report["spend"] = {"available": True, **container.budget_ledger.report()}
        return json_response(report)

    # -- Peer collaboration: conversations, handoffs, artifact grants ----------
    # Agents collaborate only inside a persisted conversation. Participation, the open state,
    # deadlines, turn budgets, rate limits, and size limits are enforced by AgentMessageBus.
    # These handlers add authentication, scope, and the artifact lifecycle around it.
    def _bus() -> Any:
        return _require_service(container.agent_bus, "agent_bus")

    def _artifact_store() -> Any:
        return _require_service(container.artifacts, "artifacts")

    def _reader_id(request: Request) -> str:
        identity = request.agent_identity
        return identity.agent_id if identity is not None else _bus().supervisor_id

    def _caller_actor(request: Request) -> MemoryActor:
        identity = request.agent_identity
        if identity is None:
            return MemoryActor.operator()
        return MemoryActor.agent(identity.agent_id)

    def _conversation_view(conv: Any) -> dict[str, Any]:
        return {
            "conversation_id": conv.conversation_id,
            "created_by": conv.created_by,
            "participants": list(conv.participants),
            "status": conv.status,
            "max_turns": conv.max_turns,
            "turns_used": conv.turns_used,
            "turns_left": conv.turns_left,
            "deadline_at": conv.deadline_at,
            "close_reason": conv.close_reason,
            "mission_id": conv.mission_id,
            "created_at": conv.created_at,
        }

    def _message_view(msg: Any) -> dict[str, Any]:
        return {
            "message_id": msg.message_id,
            "conversation_id": msg.conversation_id,
            "sender_id": msg.sender_id,
            "recipient_id": msg.recipient_id,
            "message_type": msg.message_type.value,
            "correlation_id": msg.correlation_id,
            "payload": plain_payload(msg.payload),
            "deadline_at": msg.deadline_at,
            "created_at": msg.created_at,
        }

    def create_conversation_route(request: Request) -> Response:
        body = request.json()
        participants = _body_str_list(body, "participants")
        if len(participants) < 2:
            raise ValidationError(
                "participants must name at least two agents",
                details={"field": "participants"},
            )
        max_turns = body.get("max_turns")
        if max_turns is not None and (
            isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 1
        ):
            raise ValidationError("max_turns must be a positive integer")
        deadline = _body_str(body, "deadline_at")
        conv = _bus().create_conversation(
            created_by=_reader_id(request),
            participants=participants,
            max_turns=max_turns if max_turns is not None else DEFAULT_MAX_TURNS,
            deadline_at=deadline,
            mission_id=_body_str(body, "mission_id"),
            trace_id=_trace_id(request),
        )
        return json_response({"conversation": _conversation_view(conv)}, status=201)

    def get_conversation_route(request: Request) -> Response:
        conv = _bus().conversation_for(_reader_id(request), request.params["conversation_id"])
        return json_response({"conversation": _conversation_view(conv)})

    def close_conversation_route(request: Request) -> Response:
        conversation_id = request.params["conversation_id"]
        body = request.json()
        reason = _body_str(body, "reason", default="closed_by_supervisor") or "closed_by_supervisor"
        bus = _bus()
        closed = bus.close_conversation(conversation_id, actor=_reader_id(request), reason=reason)
        # Artifacts shared for this conversation's handoffs end with it.
        revoked = _artifact_store().revoke_scope(
            f"conversation:{conversation_id}",
            actor=MemoryActor.operator(),
            trace_id=_trace_id(request),
        )
        conv = bus.conversation_for(bus.supervisor_id, conversation_id)
        return json_response(
            {
                "conversation": _conversation_view(conv),
                "closed": closed,
                "artifact_grants_revoked": revoked,
            }
        )

    def send_message_route(request: Request) -> Response:
        sender = _worker_agent(request)
        conversation_id = request.params["conversation_id"]
        body = request.json()
        recipient = _body_str(body, "recipient_id")
        if not recipient:
            raise ValidationError("recipient_id is required", details={"field": "recipient_id"})
        raw_type = _body_str(body, "message_type")
        if raw_type not in _PEER_MESSAGE_TYPES:
            raise ValidationError(
                "message_type must be one of " + ", ".join(sorted(_PEER_MESSAGE_TYPES)),
                details={"field": "message_type"},
            )
        payload = body.get("payload", {})
        if not isinstance(payload, dict):
            raise ValidationError("payload must be a JSON object", details={"field": "payload"})
        message = AgentMessage(
            sender_id=sender,
            recipient_id=recipient,
            message_type=MessageType(raw_type),
            payload=payload,
            correlation_id=_correlation(body),
            message_id=_body_str(body, "message_id") or _new_message_id(),
            trace_id=_trace_id(request),
            conversation_id=conversation_id,
            deadline_at=_body_str(body, "deadline_at"),
        )
        bus = _bus()
        replayed = bus.status(message.message_id) is not None
        reply = bus.send(message)
        status = bus.status(message.message_id)
        return json_response(
            {
                "message": _message_view(message),
                "status": status.value if status is not None else None,
                "replayed": replayed,
                "reply": _message_view(reply) if reply is not None else None,
            },
            status=201,
        )

    def conversation_messages_route(request: Request) -> Response:
        rows = _bus().conversation_history(_reader_id(request), request.params["conversation_id"])
        return json_response(
            {
                "conversation_id": request.params["conversation_id"],
                "messages": [_message_view(m) for m in rows],
            }
        )

    def handoff_route(request: Request) -> Response:
        sender = _worker_agent(request)
        conversation_id = request.params["conversation_id"]
        body = request.json()
        recipient = _body_str(body, "recipient_id")
        if not recipient:
            raise ValidationError("recipient_id is required", details={"field": "recipient_id"})
        summary = _body_str(body, "summary")
        if summary is None:
            raise ValidationError("summary is required", details={"field": "summary"})
        artifact_ids = _body_str_list(body, "artifact_ids")
        memory_refs = body.get("memory_refs", [])
        if not isinstance(memory_refs, list) or not all(
            isinstance(ref, dict) for ref in memory_refs
        ):
            raise ValidationError("memory_refs must be a list of references")
        bus = _bus()
        conversation = bus.conversation_for(sender, conversation_id)
        if not conversation.includes(recipient):
            raise DelegationError("handoff recipient is not a participant of this conversation")
        # Read access for the recipient is granted only for what the sender can already read.
        store = _artifact_store()
        shared = _require_service(container.shared_memory, "shared_memory")
        now = container.clock.now()
        expires = format_iso(now + timedelta(seconds=HANDOFF_GRANT_TTL_SECONDS))
        if conversation.deadline_at is not None:
            expires = min(expires, conversation.deadline_at)
        scope = f"conversation:{conversation_id}"
        references: list[dict[str, Any]] = []
        granted: list[str] = []
        try:
            for artifact_id in artifact_ids:
                record = store.metadata(artifact_id, actor=MemoryActor.agent(sender))
                store.grant(
                    artifact_id,
                    agent_id=recipient,
                    actor=MemoryActor.operator(),
                    trace_id=_trace_id(request),
                    expires_at=expires,
                    scope_id=scope,
                )
                granted.append(artifact_id)
                references.append(artifact_reference(record))
            for ref in memory_refs:
                shared.read_reference(ref, reader_agent_id=sender)
            message = AgentMessage(
                sender_id=sender,
                recipient_id=recipient,
                message_type=MessageType.HANDOFF,
                payload={
                    "summary": summary,
                    "artifacts": references,
                    "memory_refs": memory_refs,
                },
                correlation_id=_correlation(body),
                message_id=_body_str(body, "message_id") or _new_message_id(),
                trace_id=_trace_id(request),
                conversation_id=conversation_id,
                deadline_at=_body_str(body, "deadline_at"),
            )
            reply = bus.send(message)
        except Exception:
            # The handoff did not reach the recipient, so it must not keep read access.
            for artifact_id in granted:
                store.revoke(
                    artifact_id,
                    agent_id=recipient,
                    actor=MemoryActor.operator(),
                    trace_id=_trace_id(request),
                )
            raise
        status = bus.status(message.message_id)
        return json_response(
            {
                "message": _message_view(message),
                "status": status.value if status is not None else None,
                "reply": _message_view(reply) if reply is not None else None,
                "artifact_grants": [
                    {"artifact_id": a, "agent_id": recipient, "expires_at": expires}
                    for a in granted
                ],
            },
            status=201,
        )

    def grant_artifact_route(request: Request) -> Response:
        actor = _caller_actor(request)
        artifact_id = request.params["artifact_id"]
        body = request.json()
        agent_id = _body_str(body, "agent_id")
        if not agent_id:
            raise ValidationError("agent_id is required", details={"field": "agent_id"})
        expires = _body_str(body, "expires_at")
        scope_id = _body_str(body, "scope_id")
        _artifact_store().grant(
            artifact_id,
            agent_id=agent_id,
            actor=actor,
            trace_id=_trace_id(request),
            expires_at=expires,
            scope_id=scope_id,
        )
        return json_response(
            {"artifact_id": artifact_id, "agent_id": agent_id, "expires_at": expires},
            status=201,
        )

    def revoke_artifact_route(request: Request) -> Response:
        removed = _artifact_store().revoke(
            request.params["artifact_id"],
            agent_id=request.params["agent_id"],
            actor=_caller_actor(request),
            trace_id=_trace_id(request),
        )
        return json_response({"revoked": removed})

    def artifact_metadata_route(request: Request) -> Response:
        record = _artifact_store().metadata(
            request.params["artifact_id"], actor=_caller_actor(request)
        )
        return json_response({"artifact": artifact_reference(record)})

    def artifact_content_route(request: Request) -> Response:
        artifact_id = request.params["artifact_id"]
        actor = _caller_actor(request)
        store = _artifact_store()
        record = store.metadata(artifact_id, actor=actor)
        data = store.read(artifact_id, actor=actor)
        return json_response(
            {
                "artifact": artifact_reference(record),
                "content_base64": base64.b64encode(data).decode("ascii"),
            }
        )

    router.add("POST", "/v1/missions", create_mission)
    # Literal before parameterised: the router is first-match in insertion order.
    router.add("GET", "/v1/missions/report", mission_report)
    router.add("GET", "/v1/missions/{mission_id}", get_mission)
    router.add("POST", "/v1/missions/{mission_id}/run", run_mission)
    router.add("POST", "/v1/missions/{mission_id}/cancel", cancel_mission)
    router.add("GET", "/v1/missions/{mission_id}/requests", list_mission_requests)
    router.add("GET", "/v1/missions/{mission_id}/requests/{request_id}/history", request_history)
    router.add("POST", "/v1/missions/{mission_id}/requests/{request_id}/answer", answer_request)
    router.add("POST", "/v1/missions/{mission_id}/requests/{request_id}/cancel", cancel_req)
    router.add("GET", "/v1/missions/{mission_id}/steps/{step_id}/assignment", worker_assignment)
    router.add("POST", "/v1/missions/{mission_id}/steps/{step_id}/result", worker_result)
    router.add("POST", "/v1/missions/{mission_id}/steps/{step_id}/clarifications", worker_clarify)
    router.add("POST", "/v1/missions/{mission_id}/steps/{step_id}/handoffs", worker_handoff)
    router.add("POST", "/v1/missions/{mission_id}/steps/{step_id}/heartbeat", worker_heartbeat)
    router.add("GET", "/v1/mission-scheduler", scheduler_status)
    router.add("GET", "/v1/approvals/{approval_id}/history", approval_history)
    router.add("POST", "/v1/approvals/{approval_id}/cancel", cancel_approval)
    router.add("POST", "/v1/approvals/{approval_id}/revoke", revoke_approval)
    router.add("POST", "/v1/approvals/expire", expire_approvals)
    router.add("POST", "/v1/conversations", create_conversation_route)
    router.add("GET", "/v1/conversations/{conversation_id}", get_conversation_route)
    router.add("POST", "/v1/conversations/{conversation_id}/close", close_conversation_route)
    router.add("POST", "/v1/conversations/{conversation_id}/messages", send_message_route)
    router.add("GET", "/v1/conversations/{conversation_id}/messages", conversation_messages_route)
    router.add("POST", "/v1/conversations/{conversation_id}/handoffs", handoff_route)
    router.add("POST", "/v1/artifacts/{artifact_id}/grants", grant_artifact_route)
    router.add("DELETE", "/v1/artifacts/{artifact_id}/grants/{agent_id}", revoke_artifact_route)
    router.add("GET", "/v1/artifacts/{artifact_id}", artifact_metadata_route)
    router.add("GET", "/v1/artifacts/{artifact_id}/content", artifact_content_route)
    router.add("GET", "/v1/evaluation/report", evaluation_report)
    router.add("GET", "/v1/budget/report", budget_report)
    router.add("PUT", "/v1/budget/scopes/{scope_key}", put_budget_scope)
    router.add("POST", "/v1/budget/reset", reset_budget)
    register_knowledge_routes(
        router,
        container,
        owned_agent=_owned_agent,
        require_service=_require_service,
        trace_id=_trace_id,
    )
    register_reasoning_routes(
        router,
        container,
        owned_agent=_owned_agent,
        require_service=_require_service,
        require_operator=require_operator,
        trace_id=_trace_id,
        paged=_paged,
    )
    register_node_routes(
        router,
        container,
        require_service=_require_service,
        require_operator=require_operator,
    )
    return router


def _request_review_policy(
    container: Container,
    body: dict[str, Any],
    policy: DecisionPolicy | None,
    *,
    workers: bool,
) -> ReviewPolicy | None:
    """Validate an independent-review request for the selected execution path.

    Review is a gate on a decision, so it needs a decision policy. Runtime coordination
    executes reviewers as tools; external workers and mission-backed plans instead select
    reviewers from registered worker capabilities. Both paths require their actual
    reviewer capability to exist in the roster rather than accepting an unusable policy.
    """
    raw = body.get("review_policy")
    if raw is None:
        return None
    review = ReviewPolicy.from_dict(raw)
    if policy is None:
        raise ValidationError(
            "review_policy requires a decision policy (decision_policy or configured defaults)",
            details={"field": "review_policy"},
        )
    if not workers and review.review_tool is None:
        raise ValidationError(
            "review_policy.review_tool is required on supervisor coordination",
            details={"field": "review_policy.review_tool"},
        )
    if workers and review.reviewer_capability:
        supervisor = _require_service(container.supervisor, "supervisor")
        # Agent registration and registry synchronisation are separate operations in
        # the container. Validate against the same live roster the mission will use.
        supervisor.sync_workers(container.agents)
        if not supervisor.registry.discover(required_capability=review.reviewer_capability):
            raise ValidationError(
                f"no registered worker provides review capability {review.reviewer_capability!r}",
                details={"field": "review_policy.reviewer_capability"},
            )
    return review


def _review_status(decision: DecisionRecord | None, review_policy: ReviewPolicy | None) -> str:
    if review_policy is None or decision is None or decision.review is None:
        return "not_reviewed"
    return str(decision.review.get("status", "not_reviewed"))


def _request_decision_policy(
    container: Container, body: dict[str, Any], *, research: bool
) -> tuple[DecisionPolicy | None, str]:
    """Pick the decision policy for one request and say where it came from.

    * ``decision_policy`` in the request: strictly validated, always evaluated.
    * otherwise, if ``AGENT_CORE_DECISION_ENABLED`` is set: the configured defaults.
    * otherwise: no policy, no decision, and the response says ``not_evaluated``.

    Research rounds require ``research=True``.  Supervisor coordination and
    review-enabled plans/missions may use them; decision-only plans refuse them.
    Configured defaults drop research on paths that cannot run it.
    """
    raw = body.get("decision_policy")
    if raw is not None:
        policy = DecisionPolicy.from_dict(raw)
        if policy.research_capability is not None and not research:
            raise ValidationError(
                "research rounds are supported on /v1/supervisor/coordinate only",
                details={"field": "decision_policy.research_capability"},
            )
        if policy.research_capability is not None and policy.research_tool is None:
            raise ValidationError(
                "research_tool is required when research_capability is set",
                details={"field": "decision_policy.research_tool"},
            )
        return policy, "request"
    if container.settings.decision_enabled:
        policy = container.settings.decision_policy_defaults()
        if policy.research_capability is not None and not research:
            policy = replace(policy, research_capability=None, research_tool=None)
        return policy, "configured"
    return None, "none"


def _has_operator_key(container: Container, request: Request) -> bool:
    """True when the request presents the configured operator key."""
    configured = container.settings.operator_key
    if not configured:
        return False
    supplied = request.header("x-operator-key") or ""
    return hmac.compare_digest(supplied.encode(), configured.encode())


def _refuse_agent_token(request: Request) -> None:
    """Refuse a scoped agent token. The static operator bearer is not affected."""
    if request.agent_identity is not None:
        raise PermissionDeniedError(
            "this operation is for the operator, not for an agent token",
            details={"reason": "agent_token_not_allowed"},
        )


def require_operator(container: Container, request: Request) -> None:
    """Enforce the operator key for permission changes and approval decisions."""
    configured = container.settings.operator_key
    if not configured:
        raise AuthenticationError(
            "operator key is not configured; this operation is disabled "
            "(set AGENT_CORE_OPERATOR_KEY)",
            details={"reason": "operator_key_not_configured"},
        )
    supplied = request.header("x-operator-key") or ""
    if not hmac.compare_digest(supplied.encode(), configured.encode()):
        raise AuthenticationError(
            "a valid X-Operator-Key header is required for this operation",
            details={"reason": "operator_key_required"},
        )


__all__ = ["CONTROL_PANEL_PATH", "PUBLIC_PATHS", "build_router", "require_operator"]
