"""HTTP and authorization regressions for the canonical knowledge API."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from typing import Any

import pytest

from agent_core.api.router import Request
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container
from agent_core.knowledge import KnowledgeScope, SearchQuery

AUTH = {"authorization": "Bearer test-token"}


@pytest.fixture()
def server(container: Container) -> Iterator[ApiServer]:
    api = create_server(container)
    try:
        yield api
    finally:
        api.close()


def _req(
    server: ApiServer,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    response = server.handle(
        Request(
            method=method,
            path=path,
            headers={key.lower(): value for key, value in (headers or AUTH).items()},
            body=json.dumps(body).encode() if body is not None else b"",
        )
    )
    return response.status, response.body


def _agent(server: ApiServer, name: str) -> str:
    status, body = _req(server, "POST", "/v1/agents", {"name": name})
    assert status == 201
    return body["agent"]["id"]


def _ingest(server: ApiServer, agent_id: str, **overrides: Any) -> tuple[int, Any]:
    body = {
        "source_id": "source",
        "format": "text",
        "content": "Cats are agile and sleep often.",
        **overrides,
    }
    return _req(server, "POST", f"/v1/agents/{agent_id}/knowledge/documents", body)


def test_ingest_search_idempotency_base64_and_metadata_only_audit(
    server: ApiServer, container: Container
) -> None:
    agent_id = _agent(server, "knowledge-api")
    marker = "ALICE_PRIVATE_KNOWLEDGE_MARKER"
    status, body = _ingest(server, agent_id, content=marker)
    assert status == 201
    document = body["document"]
    assert document["version"] == 1
    status, repeated = _ingest(server, agent_id, content=marker)
    assert status == 201
    assert repeated["document"]["document_id"] == document["document_id"]
    assert repeated["document"]["version"] == 1

    status, fetched = _req(
        server,
        "GET",
        f"/v1/agents/{agent_id}/knowledge/documents/{document['document_id']}",
    )
    assert status == 200 and fetched["document"]["source_id"] == "source"
    status, found = _req(
        server,
        "GET",
        f"/v1/agents/{agent_id}/knowledge/search?q=ALICE_PRIVATE_KNOWLEDGE_MARKER&mode=lexical",
    )
    assert status == 200 and found["count"] == 1
    assert found["hits"][0]["chunk"]["text"] == marker

    encoded = base64.b64encode(b"Base64 knowledge document").decode("ascii")
    status, encoded_body = _ingest(
        server, agent_id, source_id="encoded", content=None, content_base64=encoded
    )
    # ``content=None`` is an explicit JSON null and must not count as content.
    assert status == 400
    status, encoded_body = _req(
        server,
        "POST",
        f"/v1/agents/{agent_id}/knowledge/documents",
        {"source_id": "encoded", "format": "text", "content_base64": encoded},
    )
    assert status == 201 and encoded_body["document"]["version"] == 1

    events = container.events.list(aggregate_type="knowledge")
    assert events
    serialized = json.dumps(events)
    assert marker not in serialized
    assert "Base64 knowledge document" not in serialized
    assert any(event["type"] == "knowledge.document_ingested" for event in events)


def test_malformed_ingest_is_a_400_and_does_not_create_a_version(
    server: ApiServer, container: Container
) -> None:
    agent_id = _agent(server, "knowledge-invalid")
    requests = [
        {"source_id": "bad-json", "format": "json", "content": "{broken"},
        {"source_id": "duplicate", "format": "json", "content": '{"a":1,"a":2}'},
        {"source_id": "unknown", "format": "text", "content": "ok", "unexpected": True},
        {"source_id": "both", "format": "text", "content": "ok", "content_base64": "b2s="},
        {"source_id": "base64", "format": "text", "content_base64": "not base64!"},
    ]
    for body in requests:
        status, _ = _req(server, "POST", f"/v1/agents/{agent_id}/knowledge/documents", body)
        assert status == 400, body
    scope = KnowledgeScope(agent_id, "default")
    assert container.knowledge is not None
    assert container.knowledge.index.candidates(scope, SearchQuery("a", versions="all")) == []


def test_scoped_token_requires_knowledge_scope_and_ownership(
    server: ApiServer, container: Container
) -> None:
    alice = _agent(server, "knowledge-alice")
    bob = _agent(server, "knowledge-bob")
    assert _ingest(server, alice, content="Alice only knowledge")[0] == 201
    assert container.token_authority is not None
    token = container.token_authority.issue(alice, scopes=("knowledge:read",))
    status, _ = _req(
        server,
        "GET",
        f"/v1/agents/{alice}/knowledge/search?q=alice&mode=lexical",
        headers={"authorization": f"Bearer {token}"},
    )
    assert status == 200
    status, denied = _req(
        server,
        "GET",
        f"/v1/agents/{bob}/knowledge/search?q=alice&mode=lexical",
        headers={"authorization": f"Bearer {token}"},
    )
    assert status == 403 and denied["error"]["code"] == "permission_denied"
    status, denied = _req(
        server,
        "POST",
        f"/v1/agents/{alice}/knowledge/documents",
        {"source_id": "new", "format": "text", "content": "not allowed"},
        headers={"authorization": f"Bearer {token}"},
    )
    assert status == 403 and denied["error"]["details"]["required_scope"] == "knowledge:write"
    other_token = container.token_authority.issue(alice, scopes=("agents:read",))
    status, denied = _req(
        server,
        "GET",
        f"/v1/agents/{alice}/knowledge/search?q=alice&mode=lexical",
        headers={"authorization": f"Bearer {other_token}"},
    )
    assert status == 403 and denied["error"]["details"]["required_scope"] == "knowledge:read"


def test_research_http_flow_and_citation_validation(server: ApiServer) -> None:
    agent_id = _agent(server, "knowledge-research")
    assert _ingest(server, agent_id, content="The reef temperature is 20 C.")[0] == 201
    status, found = _req(
        server, "GET", f"/v1/agents/{agent_id}/knowledge/search?q=reef&mode=lexical"
    )
    assert status == 200
    chunk = found["hits"][0]["chunk"]
    status, created = _req(
        server,
        "POST",
        f"/v1/agents/{agent_id}/knowledge/research",
        {"objective": "Reef", "questions": ["What is the reef temperature?"]},
    )
    assert status == 201
    research = created["research"]
    plan_id = research["plan"]["id"]
    question_id = research["questions"][0]["id"]
    status, evidence = _req(
        server,
        "POST",
        f"/v1/agents/{agent_id}/knowledge/research/{plan_id}/evidence",
        {
            "question_id": question_id,
            "chunk_id": chunk["chunk_id"],
            "quote": chunk["text"],
            "quality": {"reliability": "synthetic"},
        },
    )
    assert status == 201
    status, current = _req(server, "GET", f"/v1/agents/{agent_id}/knowledge/research/{plan_id}")
    assert status == 200
    evidence_id = current["research"]["evidence"][0]["id"]
    status, claim = _req(
        server,
        "POST",
        f"/v1/agents/{agent_id}/knowledge/research/{plan_id}/claims",
        {
            "question_id": question_id,
            "subject": "Reef",
            "predicate": "temperature",
            "value": "20 C",
            "evidence_ids": [evidence_id],
        },
    )
    assert status == 201 and claim["claim_id"]
    status, _ = _req(
        server,
        "POST",
        f"/v1/agents/{agent_id}/knowledge/research/{plan_id}/questions/{question_id}/status",
        {"status": "answered"},
    )
    assert status == 200
    status, progress = _req(
        server, "GET", f"/v1/agents/{agent_id}/knowledge/research/{plan_id}/evidence-plan"
    )
    assert status == 200 and progress["evidence_plan"] == []

    draft = {
        "claims": [
            {
                "text": "The reef temperature is 20 C.",
                "citations": [{"citation_id": "C1", "quote": "20 C"}],
            }
        ]
    }
    status, answer = _req(
        server,
        "POST",
        f"/v1/agents/{agent_id}/knowledge/answer",
        {"query": "reef", "mode": "lexical", "answer": draft},
    )
    assert status == 200 and answer["result"]["answer"] is not None
    assert answer["result"]["evaluation"]["citation_valid"] is True
    draft["claims"][0]["citations"][0]["citation_id"] = "C999"
    status, rejected = _req(
        server,
        "POST",
        f"/v1/agents/{agent_id}/knowledge/answer",
        {"query": "reef", "mode": "lexical", "answer": draft},
    )
    assert status == 200 and rejected["result"]["answer"] is None
    assert "claim_0:unknown_citation" in rejected["result"]["evaluation"]["issues"]


def test_project_scope_is_enforced_on_documents_and_research(server: ApiServer) -> None:
    agent_id = _agent(server, "knowledge-projects")
    assert (
        _ingest(server, agent_id, project="a", source_id="one", content="SHARED MARKER A")[0] == 201
    )
    status, other = _ingest(
        server, agent_id, project="b", source_id="one", content="PROJECT B SECRET"
    )
    assert status == 201
    document_id = other["document"]["document_id"]
    status, found = _req(
        server, "GET", f"/v1/agents/{agent_id}/knowledge/search?project=a&q=shared&mode=lexical"
    )
    assert status == 200 and found["count"] == 1
    assert "SECRET" not in json.dumps(found)
    status, _ = _req(
        server,
        "GET",
        f"/v1/agents/{agent_id}/knowledge/documents/{document_id}?project=a",
    )
    assert status == 404


def test_scoped_agent_token_cannot_access_non_default_project(
    server: ApiServer, container: Container
) -> None:
    agent_id = _agent(server, "knowledge-project-isolation")
    assert _ingest(server, agent_id, project="a", source_id="one", content="PROJECT A")[0] == 201
    status, other_project = _ingest(
        server, agent_id, project="b", source_id="two", content="PROJECT B SECRET"
    )
    assert status == 201
    other_document_id = other_project["document"]["document_id"]
    assert (
        _ingest(server, agent_id, project="default", source_id="default", content="default")[0]
        == 201
    )
    assert container.token_authority is not None
    token = container.token_authority.issue(agent_id, scopes=("knowledge:read", "knowledge:write"))
    scoped = {"authorization": f"Bearer {token}"}

    # A scoped identity has no trusted project-membership claim. It cannot
    # switch namespaces, including on reads whose owner_agent_id matches.
    for query in ("b", "a", "B"):
        status, denied = _req(
            server,
            "GET",
            f"/v1/agents/{agent_id}/knowledge/search?project={query}&q=secret&mode=lexical",
            headers=scoped,
        )
        assert status == 403, (query, status, denied)
        assert denied["error"]["details"]["reason"] == "project_not_authorized"

    # Default-project access remains available with the same scoped token.
    status, found = _req(
        server,
        "GET",
        f"/v1/agents/{agent_id}/knowledge/search?q=default&mode=lexical",
        headers=scoped,
    )
    assert status == 200 and found["count"] == 1
    assert (
        _req(
            server,
            "POST",
            f"/v1/agents/{agent_id}/knowledge/documents",
            {
                "project": "b",
                "source_id": "cross",
                "format": "text",
                "content": "must not be written",
            },
            headers=scoped,
        )[0]
        == 403
    )
    status, denied = _req(
        server,
        "GET",
        f"/v1/agents/{agent_id}/knowledge/documents/{other_document_id}?project=b",
        headers=scoped,
    )
    assert status == 403
    assert denied["error"]["details"]["reason"] == "project_not_authorized"

    # The trusted operator bearer can still administer its explicit projects.
    status, research = _req(
        server,
        "POST",
        f"/v1/agents/{agent_id}/knowledge/research",
        {"objective": "Reef", "project": "a"},
    )
    assert status == 201
    plan_id = research["research"]["plan"]["id"]
    status, denied = _req(
        server,
        "POST",
        f"/v1/agents/{agent_id}/knowledge/research",
        {"objective": "cross-project", "project": "a"},
        headers=scoped,
    )
    assert status == 403
    assert denied["error"]["details"]["reason"] == "project_not_authorized"
    status, denied = _req(
        server,
        "POST",
        f"/v1/agents/{agent_id}/knowledge/research/{plan_id}/evidence",
        {
            "project": "a",
            "question_id": "none",
            "chunk_id": "none",
            "quote": "none",
        },
        headers=scoped,
    )
    assert status == 403
    assert denied["error"]["details"]["reason"] == "project_not_authorized"

    for path, body in (
        (
            f"/v1/agents/{agent_id}/knowledge/research/{plan_id}/claims",
            {
                "project": "a",
                "question_id": "none",
                "subject": "subject",
                "predicate": "predicate",
                "value": "value",
                "evidence_ids": [],
            },
        ),
        (
            f"/v1/agents/{agent_id}/knowledge/research/{plan_id}/questions/none/status",
            {"project": "a", "status": "answered"},
        ),
        (
            f"/v1/agents/{agent_id}/knowledge/answer",
            {
                "project": "a",
                "query": "secret",
                "mode": "lexical",
                "answer": {"claims": []},
            },
        ),
    ):
        status, denied = _req(server, "POST", path, body, headers=scoped)
        assert status == 403, (path, status, denied)
        assert denied["error"]["details"]["reason"] == "project_not_authorized"

    for suffix in ("", "/evidence-plan"):
        status, denied = _req(
            server,
            "GET",
            f"/v1/agents/{agent_id}/knowledge/research/{plan_id}{suffix}?project=a",
            headers=scoped,
        )
        assert status == 403
        assert denied["error"]["details"]["reason"] == "project_not_authorized"

    # Cross-agent isolation is still enforced for default-project requests.
    other_id = _agent(server, "knowledge-project-other")
    status, denied = _req(
        server,
        "GET",
        f"/v1/agents/{other_id}/knowledge/search?q=default&mode=lexical",
        headers=scoped,
    )
    assert status == 403 and denied["error"]["code"] == "permission_denied"
