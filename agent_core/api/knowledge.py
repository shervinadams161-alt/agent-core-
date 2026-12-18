"""Agent-scoped HTTP handlers for the canonical knowledge service.

This module contains only request/response adaptation.  Ownership is enforced
by the callback supplied from ``routes.build_router`` before every operation;
the service repeats owner/project predicates in SQLite for library callers.
Scoped agent tokens are restricted to the default project because the HTTP
identity has no trusted project-membership claim; non-default projects require
the static operator bearer. Library hosts must authorize project membership.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from ..errors import NotFoundError, PermissionDeniedError, ValidationError
from ..knowledge import (
    DraftAnswer,
    KnowledgeScope,
    SearchQuery,
)
from .router import Request, Response, Router

if TYPE_CHECKING:  # pragma: no cover - imported only for static type checking
    from ..bootstrap import Container
    from ..knowledge.service import KnowledgeService


def _string(body: Mapping[str, Any], key: str, *, default: str | None = None) -> str | None:
    value = body.get(key, default)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{key} must be a string", details={"field": key})
    return value


def _required_string(body: Mapping[str, Any], key: str) -> str:
    value = _string(body, key)
    if not value:
        raise ValidationError(f"{key} is required", details={"field": key})
    return value


def _dict(body: Mapping[str, Any], key: str) -> dict[str, Any]:
    value = body.get(key, {})
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError(f"{key} must be an object", details={"field": key})
    return value


def _integer(body: Mapping[str, Any], key: str, *, default: int | None = None) -> int | None:
    value = body.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{key} must be an integer", details={"field": key})
    return value


def _string_list(body: Mapping[str, Any], key: str) -> tuple[str, ...] | None:
    if key not in body:
        return None
    value = body[key]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValidationError(f"{key} must be an array of strings", details={"field": key})
    return tuple(value)


def _query_string(request: Request, name: str, *, default: str | None = None) -> str | None:
    value = request.query_one(name)
    return default if value is None else value


def _query_integer(request: Request, name: str, *, default: int | None = None) -> int | None:
    raw = request.query_one(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValidationError(f"{name} must be an integer", details={"field": name}) from exc


def _unknown(body: Mapping[str, Any], allowed: set[str]) -> None:
    extra = set(body) - allowed
    if extra:
        raise ValidationError("unknown request fields", details={"fields": sorted(extra)})


def _as_validation(exc: ValueError) -> ValidationError:
    return ValidationError(str(exc) or "invalid knowledge request")


def register_knowledge_routes(
    router: Router,
    container: Container,
    *,
    owned_agent: Callable[[Request, str], Any],
    require_service: Callable[[KnowledgeService | None, str], KnowledgeService],
    trace_id: Callable[[Request], str | None],
) -> None:
    def service() -> Any:
        return require_service(container.knowledge, "knowledge")

    def scope(request: Request, project: str | None = None) -> KnowledgeScope:
        agent_id = request.params["agent_id"]
        owned_agent(request, agent_id)
        selected_project = "default" if project is None else project
        try:
            current_scope = KnowledgeScope(agent_id, selected_project)
        except ValueError as exc:
            raise _as_validation(exc) from exc
        # A project is a security boundary, not merely a SQL filter.  Scoped
        # agent tokens have no trusted project-membership claim, so they may
        # use only the default namespace.  The static operator bearer has
        # identity=None and remains the trusted control-plane caller.
        if current_scope.project != "default" and request.agent_identity is not None:
            raise PermissionDeniedError(
                "access to a non-default knowledge project requires the operator",
                details={"reason": "project_not_authorized"},
            )
        return current_scope

    def project_from_body(body: Mapping[str, Any]) -> str:
        return _required_string({"project": body.get("project", "default")}, "project")

    def ingest(request: Request) -> Response:
        body = request.json()
        _unknown(
            body,
            {
                "project",
                "source_id",
                "format",
                "content",
                "content_base64",
                "source_uri",
                "metadata",
            },
        )
        current_scope = scope(request, project_from_body(body))
        source_id = _required_string(body, "source_id")
        format_name = _required_string(body, "format")
        for content_key in ("content", "content_base64"):
            if content_key in body and body[content_key] is None:
                raise ValidationError(
                    f"{content_key} must be a string when supplied",
                    details={"field": content_key},
                )
        content = _string(body, "content")
        encoded = _string(body, "content_base64")
        if (content is None) == (encoded is None):
            raise ValidationError("supply exactly one of content or content_base64")
        try:
            data = (
                base64.b64decode(encoded, validate=True)
                if encoded is not None
                else content.encode("utf-8")  # type: ignore[union-attr]
            )
        except (ValueError, binascii.Error, UnicodeEncodeError) as exc:
            raise ValidationError("content_base64 must be valid base64") from exc
        document = service().ingest(
            current_scope,
            source_id,
            data,
            format_name,
            source_uri=_string(body, "source_uri", default="") or "",
            metadata=_dict(body, "metadata"),
            trace_id=trace_id(request),
        )
        return Response(status=201, body={"document": document.to_dict()})

    def get_document(request: Request) -> Response:
        current_scope = scope(request, _query_string(request, "project", default="default"))
        version = _query_integer(request, "version")
        try:
            document = service().get_document(current_scope, request.params["document_id"], version)
        except ValueError as exc:
            raise _as_validation(exc) from exc
        if document is None:
            raise NotFoundError("knowledge document not found")
        return Response(status=200, body={"document": document.to_dict()})

    def search(request: Request) -> Response:
        current_scope = scope(request, _query_string(request, "project", default="default"))
        text = _query_string(request, "q")
        if not text:
            raise ValidationError("q is required", details={"field": "q"})
        raw_metadata = request.query_one("metadata")
        metadata: dict[str, Any] = {}
        if raw_metadata is not None:
            try:
                parsed = json.loads(raw_metadata)
            except json.JSONDecodeError as exc:
                raise ValidationError("metadata must be a JSON object") from exc
            if not isinstance(parsed, dict):
                raise ValidationError("metadata must be a JSON object")
            metadata = parsed
        document_id = _query_string(request, "document_id")
        limit = _query_integer(request, "limit", default=10)
        candidate_limit = _query_integer(request, "candidate_limit", default=1000)
        if limit is None:
            limit = 10
        if candidate_limit is None:
            candidate_limit = 1000
        try:
            query = SearchQuery(
                text,
                mode=_query_string(request, "mode", default="hybrid") or "hybrid",
                metadata=metadata,
                source_id=_query_string(request, "source_id"),
                document_ids=(document_id,) if document_id else (),
                versions=_query_string(request, "versions", default="latest") or "latest",
                version=_query_integer(request, "version"),
                limit=limit,
                candidate_limit=candidate_limit,
            )
        except ValueError as exc:
            raise _as_validation(exc) from exc
        hits = service().search(current_scope, query)
        return Response(
            status=200, body={"hits": [hit.to_dict() for hit in hits], "count": len(hits)}
        )

    def create_research(request: Request) -> Response:
        body = request.json()
        _unknown(body, {"project", "objective", "questions"})
        current_scope = scope(request, project_from_body(body))
        objective = _required_string(body, "objective")
        questions = _string_list(body, "questions")
        plan_id = service().create_research(
            current_scope, objective, questions, trace_id=trace_id(request)
        )
        return Response(
            status=201,
            body={"research": service().get_research(current_scope, plan_id)},
        )

    def get_research(request: Request) -> Response:
        current_scope = scope(request, _query_string(request, "project", default="default"))
        return Response(
            status=200,
            body={"research": service().get_research(current_scope, request.params["plan_id"])},
        )

    def evidence_plan(request: Request) -> Response:
        current_scope = scope(request, _query_string(request, "project", default="default"))
        limit = _query_integer(request, "limit", default=5)
        if limit is None:
            limit = 5
        return Response(
            status=200,
            body={
                "evidence_plan": service().evidence_plan(
                    current_scope, request.params["plan_id"], limit=limit
                )
            },
        )

    def add_evidence(request: Request) -> Response:
        body = request.json()
        _unknown(body, {"project", "question_id", "chunk_id", "quote", "quality"})
        current_scope = scope(request, project_from_body(body))
        evidence_id = service().add_evidence(
            current_scope,
            request.params["plan_id"],
            _required_string(body, "question_id"),
            _required_string(body, "chunk_id"),
            _required_string(body, "quote"),
            quality=_dict(body, "quality"),
            trace_id=trace_id(request),
        )
        return Response(status=201, body={"evidence_id": evidence_id})

    def add_claim(request: Request) -> Response:
        body = request.json()
        _unknown(
            body,
            {
                "project",
                "question_id",
                "subject",
                "predicate",
                "value",
                "evidence_ids",
                "uncertainty",
            },
        )
        current_scope = scope(request, project_from_body(body))
        evidence_ids = _string_list(body, "evidence_ids")
        if evidence_ids is None:
            raise ValidationError("evidence_ids is required", details={"field": "evidence_ids"})
        claim_id = service().add_claim(
            current_scope,
            request.params["plan_id"],
            _required_string(body, "question_id"),
            subject=_required_string(body, "subject"),
            predicate=_required_string(body, "predicate"),
            value=_required_string(body, "value"),
            evidence_ids=evidence_ids,
            uncertainty=_string(body, "uncertainty", default="unassessed") or "unassessed",
            trace_id=trace_id(request),
        )
        return Response(status=201, body={"claim_id": claim_id})

    def set_question_status(request: Request) -> Response:
        body = request.json()
        _unknown(body, {"project", "status"})
        current_scope = scope(request, project_from_body(body))
        status = _required_string(body, "status")
        service().set_question_status(
            current_scope,
            request.params["plan_id"],
            request.params["question_id"],
            status,
            trace_id=trace_id(request),
        )
        return Response(
            status=200, body={"question_id": request.params["question_id"], "status": status}
        )

    def validate_answer(request: Request) -> Response:
        body = request.json()
        _unknown(body, {"project", "query", "mode", "max_context_chars", "answer"})
        current_scope = scope(request, project_from_body(body))
        question = _required_string(body, "query")
        max_chars = _integer(body, "max_context_chars", default=4000)
        if max_chars is None:
            max_chars = 4000
        try:
            query = SearchQuery(
                question,
                mode=_string(body, "mode", default="hybrid") or "hybrid",
                limit=10,
            )
            draft = DraftAnswer.from_dict(_dict(body, "answer"))
        except ValueError as exc:
            raise _as_validation(exc) from exc
        result = service().validate_answer(current_scope, query, draft, max_context_chars=max_chars)
        return Response(status=200, body={"result": result.to_dict()})

    # Keep this order identical to the declarative route table in openapi.py.
    router.add("POST", "/v1/agents/{agent_id}/knowledge/documents", ingest)
    router.add("GET", "/v1/agents/{agent_id}/knowledge/documents/{document_id}", get_document)
    router.add("GET", "/v1/agents/{agent_id}/knowledge/search", search)
    router.add("POST", "/v1/agents/{agent_id}/knowledge/research", create_research)
    router.add("GET", "/v1/agents/{agent_id}/knowledge/research/{plan_id}", get_research)
    router.add(
        "GET", "/v1/agents/{agent_id}/knowledge/research/{plan_id}/evidence-plan", evidence_plan
    )
    router.add("POST", "/v1/agents/{agent_id}/knowledge/research/{plan_id}/evidence", add_evidence)
    router.add("POST", "/v1/agents/{agent_id}/knowledge/research/{plan_id}/claims", add_claim)
    router.add(
        "POST",
        "/v1/agents/{agent_id}/knowledge/research/{plan_id}/questions/{question_id}/status",
        set_question_status,
    )
    router.add("POST", "/v1/agents/{agent_id}/knowledge/answer", validate_answer)


__all__ = ["register_knowledge_routes"]
