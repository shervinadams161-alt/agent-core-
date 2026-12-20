"""REST API routes for the canonical ReasoningLifecycleService."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..errors import NotFoundError, PermissionDeniedError, ValidationError
from .pagination import parse_page
from .router import Request, Response, Router


def json_response(body: dict[str, Any], *, status: int = 200) -> Response:
    return Response(status=status, body=body)


if TYPE_CHECKING:
    from ..bootstrap import Container
    from ..reasoning.lifecycle_models import ReasoningSession
    from ..reasoning.service import ReasoningLifecycleService


def _enforce_session_owner(
    request: Request,
    agent_id: str,
    *,
    session_id: str,
) -> None:
    ident = request.agent_identity
    if ident is not None and ident.agent_id != agent_id:
        raise PermissionDeniedError(
            "agent token does not own this reasoning session",
            details={"session_id": session_id, "agent_id": agent_id},
        )


def _body_str(body: dict[str, Any], key: str) -> str | None:
    val = body.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValidationError(f"{key} must be a string", details={"field": key})
    return val


def _body_int(body: dict[str, Any], key: str) -> int | None:
    val = body.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise ValidationError(f"{key} must be a positive integer", details={"field": key})
    return val


def register_reasoning_routes(
    router: Router,
    container: Container,
    *,
    owned_agent: Callable[[Request, str], Any],
    require_service: Callable[[Any, str], Any],
    require_operator: Callable[[Container, Request], None],
    trace_id: Callable[[Request], str | None],
    paged: Callable[[list[dict[str, Any]], str, Any], Response],
) -> None:
    """Register all ``/v1/reasoning/sessions`` routes backed by ReasoningLifecycleService."""

    def _service() -> ReasoningLifecycleService:
        return require_service(container.reasoning_service, "reasoning_service")

    def _owned_session(
        request: Request, session_id: str
    ) -> tuple[ReasoningLifecycleService, ReasoningSession]:
        svc = _service()
        try:
            session = svc.get_session(session_id)
        except NotFoundError:
            raise NotFoundError(
                f"reasoning session not found: {session_id}",
                details={"session_id": session_id},
            ) from None
        _enforce_session_owner(request, session.agent_id, session_id=session_id)
        return svc, session

    # ---- Session APIs ----
    def create_session(request: Request) -> Response:
        svc = _service()
        body = request.json()
        req_text = _body_str(body, "request")
        if not req_text or not req_text.strip():
            raise ValidationError("request is required", details={"field": "request"})
        requested_agent = _body_str(body, "agent_id")
        if request.agent_identity is not None:
            agent_id = requested_agent or request.agent_identity.agent_id
            _enforce_session_owner(request, agent_id, session_id="new")
        else:
            if not requested_agent:
                raise ValidationError("agent_id is required", details={"field": "agent_id"})
            agent_id = requested_agent
        owned_agent(request, agent_id)

        constraints_raw = body.get("constraints", ())
        if not isinstance(constraints_raw, list | tuple):
            raise ValidationError("constraints must be a list of strings")
        constraints = tuple(str(c) for c in constraints_raw if str(c).strip())
        context = body.get("context") or {}
        if not isinstance(context, dict):
            raise ValidationError("context must be an object")
        metadata = body.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise ValidationError("metadata must be an object")
        deadline_seconds = body.get("deadline_seconds")
        if deadline_seconds is not None and (
            isinstance(deadline_seconds, bool)
            or not isinstance(deadline_seconds, int | float)
            or float(deadline_seconds) <= 0
        ):
            raise ValidationError("deadline_seconds must be a positive number")

        session = svc.create_session(
            request=req_text,
            agent_id=agent_id,
            task_id=_body_str(body, "task_id"),
            session_id=_body_str(body, "session_id"),
            conversation_session_id=_body_str(body, "conversation_session_id"),
            objective=_body_str(body, "objective"),
            constraints=constraints,
            context=context,
            max_iterations=_body_int(body, "max_iterations"),
            max_tool_calls=_body_int(body, "max_tool_calls"),
            deadline_seconds=float(deadline_seconds) if deadline_seconds is not None else None,
            metadata=metadata,
            auto_start=bool(body.get("auto_start", False)),
        )
        return json_response({"session": session.to_snapshot()}, status=201)

    def list_sessions(request: Request) -> Response:
        svc = _service()
        page = parse_page(request)
        q_agent = request.query_one("agent_id")
        if request.agent_identity is not None:
            if q_agent and q_agent != request.agent_identity.agent_id:
                raise PermissionDeniedError("cannot list sessions for another agent")
            agent_id = request.agent_identity.agent_id
        else:
            agent_id = q_agent
        sessions = svc.list_sessions(
            agent_id=agent_id,
            task_id=request.query_one("task_id"),
            state=request.query_one("state"),
            limit=500,
        )
        return paged([s.to_snapshot() for s in sessions], "sessions", page)

    def get_session(request: Request) -> Response:
        _svc, session = _owned_session(request, request.params["session_id"])
        return json_response({"session": session.to_snapshot()})

    # ---- Execution APIs ----
    def continue_session(request: Request) -> Response:
        svc, session = _owned_session(request, request.params["session_id"])
        updated = svc.continue_session(session.session_id)
        return json_response({"session": updated.to_snapshot()})

    def clarify_session(request: Request) -> Response:
        svc, session = _owned_session(request, request.params["session_id"])
        body = request.json()
        answer = _body_str(body, "answer")
        if not answer or not answer.strip():
            raise ValidationError("answer is required", details={"field": "answer"})
        updated = svc.submit_clarification(session.session_id, answer=answer)
        return json_response({"session": updated.to_snapshot()})

    def approve_session(request: Request) -> Response:
        require_operator(container, request)
        svc, session = _owned_session(request, request.params["session_id"])
        body = request.json()
        approval_id = _body_str(body, "approval_id")
        if not approval_id:
            raise ValidationError("approval_id is required", details={"field": "approval_id"})
        approve = body.get("approve")
        if not isinstance(approve, bool):
            raise ValidationError("approve must be a boolean", details={"field": "approve"})
        actor = _body_str(body, "actor") or "operator"
        result = svc.submit_approval_decision(
            session.session_id,
            approval_id=approval_id,
            approve=approve,
            actor=actor,
            reason=_body_str(body, "reason"),
            trace_id=trace_id(request),
            resume=bool(body.get("resume", False)),
        )
        return json_response(result)

    def cancel_session(request: Request) -> Response:
        svc, session = _owned_session(request, request.params["session_id"])
        body = request.json() if request.body else {}
        reason = _body_str(body, "reason") or "cancelled via api"
        updated = svc.cancel_session(session.session_id, reason=reason)
        return json_response({"session": updated.to_snapshot()})

    def recover_session(request: Request) -> Response:
        svc, session = _owned_session(request, request.params["session_id"])
        updated = svc.recover_session(session.session_id)
        return json_response({"session": updated.to_snapshot()})

    # ---- Monitoring APIs ----
    def tool_history(request: Request) -> Response:
        svc, session = _owned_session(request, request.params["session_id"])
        page = parse_page(request)
        return paged(svc.get_tool_history(session.session_id), "tool_results", page)

    def iteration_history(request: Request) -> Response:
        svc, session = _owned_session(request, request.params["session_id"])
        page = parse_page(request)
        return paged(svc.get_iteration_history(session.session_id), "iterations", page)

    def session_events(request: Request) -> Response:
        svc, session = _owned_session(request, request.params["session_id"])
        page = parse_page(request)
        items = svc.get_events(session.session_id, limit=500, offset=0)
        return paged(items, "events", page)

    def session_budget(request: Request) -> Response:
        svc, session = _owned_session(request, request.params["session_id"])
        return json_response(svc.get_budget_status(session.session_id))

    def session_progress(request: Request) -> Response:
        svc, session = _owned_session(request, request.params["session_id"])
        return json_response(svc.get_progress(session.session_id))

    router.add("POST", "/v1/reasoning/sessions", create_session)
    router.add("GET", "/v1/reasoning/sessions", list_sessions)
    router.add("GET", "/v1/reasoning/sessions/{session_id}", get_session)
    router.add("POST", "/v1/reasoning/sessions/{session_id}/continue", continue_session)
    router.add("POST", "/v1/reasoning/sessions/{session_id}/clarify", clarify_session)
    router.add("POST", "/v1/reasoning/sessions/{session_id}/approve", approve_session)
    router.add("POST", "/v1/reasoning/sessions/{session_id}/cancel", cancel_session)
    router.add("POST", "/v1/reasoning/sessions/{session_id}/recover", recover_session)
    router.add("GET", "/v1/reasoning/sessions/{session_id}/tools", tool_history)
    router.add("GET", "/v1/reasoning/sessions/{session_id}/iterations", iteration_history)
    router.add("GET", "/v1/reasoning/sessions/{session_id}/events", session_events)
    router.add("GET", "/v1/reasoning/sessions/{session_id}/budget", session_budget)
    router.add("GET", "/v1/reasoning/sessions/{session_id}/progress", session_progress)


__all__ = ["register_reasoning_routes"]
