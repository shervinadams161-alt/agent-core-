"""The declarative route table and the OpenAPI document generated from it.

The router and :data:`agent_core.api.openapi.ROUTES` must describe exactly the
same surface: a route without a specification would be undocumented, and a
specification without a route would be a lie.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_core import __version__
from agent_core.api.openapi import (
    OPENAPI_VERSION,
    ROUTES,
    build_openapi_document,
    endpoint_inventory,
    route_keys,
    spec_for,
)
from agent_core.api.router import Request
from agent_core.api.routes import PUBLIC_PATHS, build_router
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container

AUTH = {"authorization": "Bearer test-token"}


@pytest.fixture()
def server(container: Container):
    s = create_server(container)
    try:
        yield s
    finally:
        s.close()


def _req(server: ApiServer, path: str) -> tuple[int, Any]:
    response = server.handle(
        Request(method="GET", path=path, headers={k.lower(): v for k, v in AUTH.items()})
    )
    return response.status, response.body


class TestRouteTable:
    def test_router_and_table_are_identical(self, container: Container) -> None:
        registered = build_router(container).routes()
        assert registered == route_keys()

    def test_no_duplicate_method_path_pairs(self) -> None:
        keys = route_keys()
        assert len(keys) == len(set(keys))

    def test_every_route_has_a_summary_and_a_tag(self) -> None:
        for spec in ROUTES:
            assert spec.summary, spec.path
            assert spec.tag, spec.path
            assert spec.auth in ("public", "bearer", "operator"), spec.path

    def test_auth_levels_match_the_public_paths(self) -> None:
        public = {spec.path for spec in ROUTES if spec.auth == "public"}
        assert public == set(PUBLIC_PATHS)

    def test_operator_routes_are_the_privileged_ones(self) -> None:
        operator = {(spec.method, spec.path) for spec in ROUTES if spec.auth == "operator"}
        assert operator == {
            ("GET", "/v1/mission-scheduler"),
            ("GET", "/v1/missions/report"),
            ("PUT", "/v1/agents/{agent_id}/permissions"),
            ("PUT", "/v1/agents/{agent_id}/model-config"),
            ("POST", "/v1/agents/{agent_id}/shutdown"),
            ("POST", "/v1/tasks/recover"),
            ("POST", "/v1/sessions/expire"),
            ("POST", "/v1/worker/start"),
            ("POST", "/v1/worker/stop"),
            ("POST", "/v1/approvals/{approval_id}/decision"),
            ("PATCH", "/v1/tools/{name}"),
            ("GET", "/v1/audit"),
            ("POST", "/v1/tokens"),
            ("POST", "/v1/tokens/revoke"),

            ("POST", "/v1/reasoning/sessions/{session_id}/approve"),
            ("POST", "/v1/nodes/register"),
            ("POST", "/v1/nodes/capacity"),
            ("GET", "/v1/nodes/health"),

            ("GET", "/v1/tokens/revocations"),
            ("POST", "/v1/missions"),
            ("GET", "/v1/missions/{mission_id}"),
            ("POST", "/v1/missions/{mission_id}/run"),
            ("POST", "/v1/missions/{mission_id}/cancel"),
            ("GET", "/v1/missions/{mission_id}/requests"),
            ("GET", "/v1/missions/{mission_id}/requests/{request_id}/history"),
            ("POST", "/v1/missions/{mission_id}/requests/{request_id}/answer"),
            ("POST", "/v1/missions/{mission_id}/requests/{request_id}/cancel"),
            ("POST", "/v1/approvals/{approval_id}/cancel"),
            ("POST", "/v1/approvals/{approval_id}/revoke"),
            ("POST", "/v1/approvals/expire"),
            ("POST", "/v1/supervisor/coordinate"),
            ("GET", "/v1/supervisor/roster"),
            ("GET", "/v1/budget/report"),
            ("PUT", "/v1/budget/scopes/{scope_key}"),
            ("POST", "/v1/budget/reset"),
        }

    def test_every_list_route_declares_limit_and_offset(self) -> None:
        for spec in ROUTES:
            if spec.list_key is None:
                continue
            names = {param.name for param in spec.query}
            assert {"limit", "offset"} <= names, (spec.method, spec.path)
            assert spec.success == (200,)

    def test_spec_for_lookup(self) -> None:
        assert spec_for("get", "/v1/health") is not None
        assert spec_for("GET", "/v1/health").auth == "public"  # type: ignore[union-attr]
        assert spec_for("POST", "/v1/health") is None
        assert spec_for("GET", "/v1/nope") is None

    def test_inventory_excludes_only_the_landing_page_and_itself(self) -> None:
        inventory = endpoint_inventory()
        paths = {path for _, path, _ in inventory}
        assert "/" not in paths
        assert "/v1/docs" not in paths
        assert "/v1/openapi.json" in paths
        assert len(inventory) == len(ROUTES) - 2
        assert all(description for _, _, description in inventory)


class TestDocument:
    @pytest.fixture()
    def document(self) -> dict[str, Any]:
        return build_openapi_document(version=__version__)

    def test_header(self, document: dict[str, Any]) -> None:
        assert document["openapi"] == OPENAPI_VERSION
        assert document["info"]["version"] == __version__
        assert document["servers"] == [{"url": "/"}]

    def test_every_route_is_present_once(self, document: dict[str, Any]) -> None:
        for spec in ROUTES:
            operation = document["paths"][spec.path][spec.method.lower()]
            assert operation["summary"] == spec.summary
            assert operation["tags"] == [spec.tag]
            assert operation["x-agent-core-auth"] == spec.auth

    def test_path_parameters_are_declared(self, document: dict[str, Any]) -> None:
        operation = document["paths"]["/v1/agents/{agent_id}/health"]["get"]
        assert [p["name"] for p in operation["parameters"] if p["in"] == "path"] == ["agent_id"]
        assert all(p["required"] for p in operation["parameters"] if p["in"] == "path")

    def test_security_per_auth_level(self, document: dict[str, Any]) -> None:
        assert document["paths"]["/v1/health"]["get"]["security"] == []
        assert document["paths"]["/v1/agents"]["get"]["security"] == [{"bearerAuth": []}]
        assert document["paths"]["/v1/audit"]["get"]["security"] == [
            {"bearerAuth": [], "operatorKey": []}
        ]

    def test_public_routes_do_not_advertise_401(self, document: dict[str, Any]) -> None:
        assert "401" not in document["paths"]["/v1/version"]["get"]["responses"]
        assert "401" in document["paths"]["/v1/agents"]["get"]["responses"]

    def test_list_envelope_is_documented(self, document: dict[str, Any]) -> None:
        schema = document["paths"]["/v1/tasks"]["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        assert schema["required"] == ["tasks", "count", "limit", "offset", "has_more"]

    def test_request_bodies(self, document: dict[str, Any]) -> None:
        body = document["paths"]["/v1/agents"]["post"]["requestBody"]
        assert body["required"] is True
        schema = body["content"]["application/json"]["schema"]
        assert schema["required"] == ["name"]
        assert schema["properties"]["allowed_tools"]["type"] == "array"

        workflow_body = document["paths"]["/v1/workflows"]["post"]["requestBody"]
        workflow_schema = workflow_body["content"]["application/json"]["schema"]
        assert workflow_schema["required"] == [
            "workflow_id",
            "agent_id",
            "session_id",
            "steps",
        ]
        assert workflow_schema["properties"]["deadline_s"] == {
            "type": "number",
            "description": "workflow-wide deadline in seconds",
        }
        workflow_responses = document["paths"]["/v1/workflows"]["post"]["responses"]
        assert "201" in workflow_responses
        assert "200" not in workflow_responses
        assert "202" in document["paths"]["/v1/workflows/{workflow_id}/cancel"]["post"]["responses"]

    def test_prometheus_route_declares_text(self, document: dict[str, Any]) -> None:
        responses = document["paths"]["/v1/metrics/prometheus"]["get"]["responses"]["200"]
        assert "text/plain; version=0.0.4; charset=utf-8" in responses["content"]

    def test_error_components(self, document: dict[str, Any]) -> None:
        components = document["components"]
        assert components["schemas"]["Error"]["required"] == ["error"]
        assert set(components["responses"]) == {
            "BadRequest",
            "Unauthorized",
            "NotFound",
            "Conflict",
            "RateLimited",
            "InternalError",
        }
        assert components["securitySchemes"]["operatorKey"]["name"] == "X-Operator-Key"

    def test_document_is_json_serialisable(self, document: dict[str, Any]) -> None:
        assert json.loads(json.dumps(document)) == document


class TestEndpoints:
    def test_openapi_endpoint_serves_the_document(self, server: ApiServer) -> None:
        status, body = _req(server, "/v1/openapi.json")
        assert status == 200
        assert body == build_openapi_document(version=__version__)

    def test_openapi_requires_the_bearer_token(self, server: ApiServer) -> None:
        response = server.handle(Request(method="GET", path="/v1/openapi.json"))
        assert response.status == 401

    def test_docs_inventory_is_generated_from_the_table(self, server: ApiServer) -> None:
        status, body = _req(server, "/v1/docs")
        assert status == 200
        assert body["openapi"] == "/v1/openapi.json"
        assert [(e["method"], e["path"], e["description"]) for e in body["endpoints"]] == (
            endpoint_inventory()
        )
