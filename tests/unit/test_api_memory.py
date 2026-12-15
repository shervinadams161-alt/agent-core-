"""HTTP API tests for memory: create, search, read, update, delete, permissions."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from agent_core.api.openapi import endpoint_inventory
from agent_core.api.router import Request
from agent_core.api.routes import build_router
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container
from agent_core.memory.permissions import MemoryActor

AUTH = {"authorization": "Bearer test-token"}
OPERATOR = {"authorization": "Bearer test-token", "x-operator-key": "test-operator-key"}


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
    request = Request(
        method=method,
        path=path,
        headers={k.lower(): v for k, v in (headers or {}).items()},
        body=json.dumps(body).encode() if body is not None else b"",
    )
    response = server.handle(request)
    return response.status, response.body


def _agent(server: ApiServer, name: str) -> str:
    status, body = _req(server, "POST", "/v1/agents", {"name": name}, AUTH)
    assert status == 201
    return body["agent"]["id"]


def _session(server: ApiServer, agent_id: str) -> str:
    status, body = _req(server, "POST", "/v1/sessions", {"agent_id": agent_id}, AUTH)
    assert status == 201
    session_id = body["session"]["id"]
    _req(server, "POST", f"/v1/sessions/{session_id}/activate", {}, AUTH)
    return session_id


def _create(server: ApiServer, agent_id: str, **fields: Any) -> tuple[int, Any]:
    body = {"agent_id": agent_id, "content": "The deploy window is Tuesday", **fields}
    return _req(server, "POST", "/v1/memories", body, AUTH)


class TestCreate:
    def test_create_returns_201_with_the_record(self, server: ApiServer) -> None:
        agent_id = _agent(server, "mem-api")
        status, body = _create(
            server,
            agent_id,
            key="deploy.window",
            kind="note",
            tags=["ops"],
            importance=0.8,
            data={"day": "tuesday"},
            ttl_seconds=3600,
        )
        assert status == 201
        assert body["created"] is True and body["superseded_id"] is None
        memory = body["memory"]
        assert memory["agent_id"] == agent_id
        assert memory["scope"] == "agent" and memory["kind"] == "note"
        assert memory["key"] == "deploy.window" and memory["tags"] == ["ops"]
        assert memory["importance"] == 0.8 and memory["confidence"] == 1.0
        assert memory["data"] == {"day": "tuesday"}
        assert memory["version"] == 1 and memory["status"] == "active"
        assert memory["expires_at"] is not None

    def test_session_scope(self, server: ApiServer) -> None:
        agent_id = _agent(server, "mem-api")
        session_id = _session(server, agent_id)
        status, body = _create(server, agent_id, scope="session", session_id=session_id)
        assert status == 201
        assert body["memory"]["scope"] == "session"
        assert body["memory"]["session_id"] == session_id

    def test_keyed_rewrite_supersedes_and_returns_200(self, server: ApiServer) -> None:
        agent_id = _agent(server, "mem-api")
        _, first = _create(server, agent_id, key="k")
        # supersede: a new record is created (201) and the old one is retired
        status, second = _create(server, agent_id, key="k", content="changed")
        assert status == 201
        assert second["created"] is True
        assert second["memory"]["id"] != first["memory"]["id"]
        assert second["superseded_id"] == first["memory"]["id"]
        assert second["memory"]["version"] == 2
        status, kept = _create(
            server, agent_id, key="k", content="ignored", on_conflict="keep_existing"
        )
        assert status == 200 and kept["created"] is False
        assert kept["memory"]["id"] == second["memory"]["id"]
        assert kept["memory"]["content"] == "changed"

    def test_validation_errors(self, server: ApiServer) -> None:
        agent_id = _agent(server, "mem-api")
        cases: list[tuple[dict[str, Any], int, str, str]] = [
            ({"content": "x"}, 400, "validation_error", "agent_id"),
            ({"agent_id": agent_id, "content": ""}, 400, "validation_error", "content"),
            (
                {"agent_id": agent_id, "content": "x", "scope": "global"},
                400,
                "validation_error",
                "scope",
            ),
            (
                {"agent_id": agent_id, "content": "x", "importance": 7},
                400,
                "validation_error",
                "importance",
            ),
            (
                {"agent_id": agent_id, "content": "x", "tags": "ops"},
                400,
                "validation_error",
                "tags",
            ),
            ({"agent_id": agent_id, "content": "x", "data": [1]}, 400, "validation_error", "data"),
            (
                {"agent_id": agent_id, "content": "x", "scope": "session"},
                400,
                "validation_error",
                "session_id",
            ),
            (
                {"agent_id": agent_id, "content": "x", "expires_at": "not-a-date"},
                400,
                "validation_error",
                "expires_at",
            ),
            (
                {"agent_id": agent_id, "content": "x", "ttl_seconds": 0},
                400,
                "validation_error",
                "ttl_seconds",
            ),
            ({"agent_id": "agt_missing", "content": "x"}, 404, "not_found", "agent_id"),
        ]
        for body, status_code, code, field in cases:
            status, payload = _req(server, "POST", "/v1/memories", body, AUTH)
            assert (status, payload["error"]["code"]) == (status_code, code), body
            details = payload["error"]["details"]
            assert details.get("field") == field or field in details, body

    def test_session_must_belong_to_the_agent(self, server: ApiServer) -> None:
        owner = _agent(server, "owner")
        other = _agent(server, "other")
        session_id = _session(server, other)
        status, body = _create(server, owner, session_id=session_id)
        assert status == 400
        assert body["error"]["details"]["field"] == "session_id"

    def test_shared_scope_needs_the_operator_key(self, server: ApiServer) -> None:
        agent_id = _agent(server, "mem-api")
        status, body = _create(server, agent_id, scope="shared")
        assert status == 403
        assert body["error"]["code"] == "permission_denied"
        assert body["error"]["details"]["reason"] == "shared_requires_operator"
        status, body = _req(
            server,
            "POST",
            "/v1/memories",
            {"agent_id": agent_id, "content": "company holiday", "scope": "shared"},
            OPERATOR,
        )
        assert status == 201 and body["memory"]["scope"] == "shared"

    def test_authentication_is_required(self, server: ApiServer) -> None:
        agent_id = _agent(server, "mem-api")
        status, _ = _req(server, "POST", "/v1/memories", {"agent_id": agent_id, "content": "x"}, {})
        assert status == 401


class TestSearch:
    def _seed(self, server: ApiServer) -> tuple[str, str, str, dict[str, str]]:
        owner = _agent(server, "owner")
        other = _agent(server, "other")
        session_id = _session(server, owner)
        ids: dict[str, str] = {}
        _, body = _create(server, owner, key="deploy", kind="note", tags=["ops"])
        ids["own"] = body["memory"]["id"]
        _, body = _create(
            server, owner, scope="session", session_id=session_id, content="deploy session"
        )
        ids["session"] = body["memory"]["id"]
        _, body = _req(
            server,
            "POST",
            "/v1/memories",
            {"agent_id": other, "content": "deploy shared", "scope": "shared"},
            OPERATOR,
        )
        ids["shared"] = body["memory"]["id"]
        _, body = _create(server, other, content="deploy private")
        ids["foreign"] = body["memory"]["id"]
        return owner, other, session_id, ids

    def test_agent_sees_own_records_and_shared_only(self, server: ApiServer) -> None:
        owner, _, session_id, ids = self._seed(server)
        status, body = _req(
            server,
            "GET",
            f"/v1/memories?agent_id={owner}&session_id={session_id}&q=deploy",
            None,
            AUTH,
        )
        assert status == 200 and body["count"] == 3
        assert {m["id"] for m in body["memories"]} == {ids["own"], ids["session"], ids["shared"]}
        assert all("score" in m and "score_components" in m for m in body["memories"])

    def test_session_records_are_hidden_outside_their_session(self, server: ApiServer) -> None:
        owner, _, session_id, ids = self._seed(server)
        _, body = _req(server, "GET", f"/v1/memories?agent_id={owner}&q=deploy", None, AUTH)
        assert ids["session"] not in {m["id"] for m in body["memories"]}

    def test_filters(self, server: ApiServer) -> None:
        owner, _, session_id, ids = self._seed(server)
        base = f"/v1/memories?agent_id={owner}&session_id={session_id}&q=deploy"
        _, body = _req(server, "GET", f"{base}&kind=note", None, AUTH)
        assert [m["id"] for m in body["memories"]] == [ids["own"]]
        _, body = _req(server, "GET", f"{base}&tags=ops", None, AUTH)
        assert [m["id"] for m in body["memories"]] == [ids["own"]]
        _, body = _req(server, "GET", f"{base}&scope=shared", None, AUTH)
        assert [m["id"] for m in body["memories"]] == [ids["shared"]]
        _, body = _req(server, "GET", f"{base}&scope=session,agent", None, AUTH)
        assert {m["id"] for m in body["memories"]} == {ids["own"], ids["session"]}
        _, body = _req(server, "GET", f"{base}&limit=1", None, AUTH)
        assert body["count"] == 1
        _, body = _req(server, "GET", f"{base}&owner_agent_id={owner}", None, AUTH)
        assert {m["id"] for m in body["memories"]} == {ids["own"], ids["session"], ids["shared"]}

    def test_include_superseded_returns_history(self, server: ApiServer) -> None:
        agent_id = _agent(server, "mem-api")
        _, first = _create(server, agent_id, key="k")
        _, second = _create(server, agent_id, key="k", content="second deploy version")
        _, body = _req(server, "GET", f"/v1/memories?agent_id={agent_id}&q=deploy", None, AUTH)
        assert [m["id"] for m in body["memories"]] == [second["memory"]["id"]]
        _, body = _req(
            server,
            "GET",
            f"/v1/memories?agent_id={agent_id}&q=deploy&include_superseded=true",
            None,
            AUTH,
        )
        assert {m["id"] for m in body["memories"]} == {
            first["memory"]["id"],
            second["memory"]["id"],
        }

    def test_identity_is_required(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/memories?q=deploy", None, AUTH)
        assert status == 400 and body["error"]["details"]["field"] == "agent_id"

    def test_operator_searches_every_record(self, server: ApiServer) -> None:
        _, _, _, ids = self._seed(server)
        status, body = _req(server, "GET", "/v1/memories?q=deploy", None, OPERATOR)
        assert status == 200
        assert {m["id"] for m in body["memories"]} == set(ids.values())

    def test_agent_route_lists_own_and_shared(self, server: ApiServer) -> None:
        owner, other, session_id, ids = self._seed(server)
        status, body = _req(server, "GET", f"/v1/agents/{owner}/memories?q=deploy", None, AUTH)
        assert status == 200
        assert {m["id"] for m in body["memories"]} == {ids["own"], ids["shared"]}
        status, body = _req(server, "GET", f"/v1/agents/{other}/memories?q=deploy", None, AUTH)
        assert {m["id"] for m in body["memories"]} == {ids["foreign"], ids["shared"]}
        status, body = _req(
            server,
            "GET",
            f"/v1/agents/{owner}/memories?q=deploy&session_id={session_id}",
            None,
            AUTH,
        )
        assert ids["session"] in {m["id"] for m in body["memories"]}
        status, _ = _req(server, "GET", "/v1/agents/agt_missing/memories", None, AUTH)
        assert status == 404


class TestReadUpdateDelete:
    def test_get_patch_delete_cycle(self, server: ApiServer) -> None:
        agent_id = _agent(server, "mem-api")
        _, created = _create(server, agent_id, tags=["ops"], importance=0.4)
        memory_id = created["memory"]["id"]

        status, body = _req(
            server, "GET", f"/v1/memories/{memory_id}?agent_id={agent_id}", None, AUTH
        )
        assert status == 200 and body["memory"]["content"] == "The deploy window is Tuesday"

        status, body = _req(
            server,
            "PATCH",
            f"/v1/memories/{memory_id}",
            {
                "agent_id": agent_id,
                "expected_version": 1,
                "content": "The deploy window is Wednesday",
                "tags": ["release"],
                "importance": 0.9,
                "data": {"day": "wednesday"},
            },
            AUTH,
        )
        assert status == 200
        assert body["memory"]["version"] == 2
        assert body["memory"]["content"] == "The deploy window is Wednesday"
        assert body["memory"]["tags"] == ["release"] and body["memory"]["importance"] == 0.9

        status, body = _req(
            server, "DELETE", f"/v1/memories/{memory_id}?agent_id={agent_id}", None, AUTH
        )
        assert status == 200 and body == {"deleted": True, "memory_id": memory_id}
        status, _ = _req(server, "GET", f"/v1/memories/{memory_id}?agent_id={agent_id}", None, AUTH)
        assert status == 404

    def test_patch_requires_expected_version_and_rejects_a_stale_one(
        self, server: ApiServer
    ) -> None:
        agent_id = _agent(server, "mem-api")
        _, created = _create(server, agent_id)
        memory_id = created["memory"]["id"]
        status, body = _req(
            server,
            "PATCH",
            f"/v1/memories/{memory_id}",
            {"agent_id": agent_id, "content": "x"},
            AUTH,
        )
        assert status == 400 and body["error"]["details"]["field"] == "expected_version"
        status, body = _req(
            server,
            "PATCH",
            f"/v1/memories/{memory_id}",
            {"agent_id": agent_id, "expected_version": 1, "content": "x"},
            AUTH,
        )
        assert status == 200
        status, body = _req(
            server,
            "PATCH",
            f"/v1/memories/{memory_id}",
            {"agent_id": agent_id, "expected_version": 1, "content": "y"},
            AUTH,
        )
        assert status == 409
        assert body["error"]["details"]["current_version"] == 2
        status, body = _req(
            server,
            "PATCH",
            f"/v1/memories/{memory_id}",
            {"agent_id": agent_id, "expected_version": 2},
            AUTH,
        )
        assert status == 400  # nothing to change

    def test_foreign_records_are_forbidden(self, server: ApiServer) -> None:
        owner = _agent(server, "owner")
        other = _agent(server, "other")
        _, created = _create(server, owner, content="private")
        memory_id = created["memory"]["id"]
        status, body = _req(server, "GET", f"/v1/memories/{memory_id}?agent_id={other}", None, AUTH)
        assert status == 403 and body["error"]["details"]["reason"] == "not_owner"
        status, body = _req(
            server,
            "PATCH",
            f"/v1/memories/{memory_id}",
            {"agent_id": other, "expected_version": 1, "content": "hacked"},
            AUTH,
        )
        assert status == 403
        status, _ = _req(server, "DELETE", f"/v1/memories/{memory_id}?agent_id={other}", None, AUTH)
        assert status == 403
        _, body = _req(server, "GET", f"/v1/memories/{memory_id}?agent_id={owner}", None, AUTH)
        assert body["memory"]["content"] == "private"

    def test_shared_records_are_read_only_for_agents(self, server: ApiServer) -> None:
        agent_id = _agent(server, "mem-api")
        _, created = _req(
            server,
            "POST",
            "/v1/memories",
            {"agent_id": agent_id, "content": "company holiday", "scope": "shared"},
            OPERATOR,
        )
        memory_id = created["memory"]["id"]
        status, _ = _req(server, "GET", f"/v1/memories/{memory_id}?agent_id={agent_id}", None, AUTH)
        assert status == 200
        status, body = _req(
            server, "DELETE", f"/v1/memories/{memory_id}?agent_id={agent_id}", None, AUTH
        )
        assert status == 403 and body["error"]["details"]["reason"] == "shared_requires_operator"
        status, _ = _req(server, "DELETE", f"/v1/memories/{memory_id}", None, OPERATOR)
        assert status == 200

    def test_identity_is_required(self, server: ApiServer) -> None:
        agent_id = _agent(server, "mem-api")
        _, created = _create(server, agent_id)
        memory_id = created["memory"]["id"]
        for method, path, body in (
            ("GET", f"/v1/memories/{memory_id}", None),
            ("DELETE", f"/v1/memories/{memory_id}", None),
            ("PATCH", f"/v1/memories/{memory_id}", {"expected_version": 1, "content": "x"}),
        ):
            status, payload = _req(server, method, path, body, AUTH)
            assert status == 400 and payload["error"]["details"]["field"] == "agent_id"


class TestInventory:
    def test_endpoint_inventory_matches_the_router(self, container: Container) -> None:
        # the landing page and the inventory page itself are not inventoried
        registered = {
            (method, path)
            for method, path in build_router(container).routes()
            if path not in ("/", "/v1/docs")
        }
        inventory = endpoint_inventory()
        documented = {(method, path) for method, path, _ in inventory}
        assert registered == documented
        assert all(description for _, _, description in inventory)
        assert len(documented) == len(inventory)

    def test_writes_are_persisted_with_their_source(
        self, server: ApiServer, container: Container
    ) -> None:
        agent_id = _agent(server, "mem-api")
        _, created = _create(server, agent_id)
        record = container.memories.get(created["memory"]["id"], actor=MemoryActor.operator())
        assert record.source == "api"
