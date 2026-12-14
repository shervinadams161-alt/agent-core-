"""Authorization invariants of the HTTP surface.

The route table declares an ``auth`` level for every route.  These tests make
that declaration binding:

* a route marked ``operator`` calls ``require_operator`` and no other route
  does;
* the public routes are exactly ``PUBLIC_PATHS``;
* with a token configured, every non-public route answers ``401`` without a
  valid bearer token;
* every operator route answers ``401`` without the operator key, and ``401``
  when no operator key is configured at all.
"""

from __future__ import annotations

import ast
import inspect
import re
from typing import Any

import pytest

from agent_core.api import routes as routes_module
from agent_core.api.openapi import ROUTES
from agent_core.api.router import Request
from agent_core.api.routes import PUBLIC_PATHS
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container, build_container
from agent_core.config import Settings

AUTH = {"authorization": "Bearer test-token"}
OPERATOR_ROUTES = [(route.method, route.path) for route in ROUTES if route.auth == "operator"]
PRIVATE_ROUTES = [(route.method, route.path) for route in ROUTES if route.auth != "public"]
OPERATOR_IDS = [f"{method} {path}" for method, path in OPERATOR_ROUTES]
PRIVATE_IDS = [f"{method} {path}" for method, path in PRIVATE_ROUTES]


@pytest.fixture()
def server(container: Container):
    s = create_server(container)
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def server_without_operator_key(settings: Settings):
    container = build_container(settings.with_overrides(operator_key=None), env={})
    s = create_server(container)
    try:
        yield s
    finally:
        s.close()
        container.close()


def _call(server: ApiServer, method: str, path: str, headers: dict[str, str]) -> Any:
    concrete = re.sub(r"\{[^}]+\}", "x", path)
    return server.handle(Request(method=method, path=concrete, headers=dict(headers), body=b"{}"))


class TestRouteTable:
    def test_public_routes_are_exactly_the_public_paths(self) -> None:
        assert {route.path for route in ROUTES if route.auth == "public"} == set(PUBLIC_PATHS)

    def test_operator_metadata_matches_the_handlers(self) -> None:
        source = inspect.getsource(routes_module)
        tree = ast.parse(source)
        calls = {
            node.name: "require_operator(" in (ast.get_source_segment(source, node) or "")
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef)
        }
        mismatches = []
        for route in ROUTES:
            registered = re.search(
                rf'router\.add\("{route.method}",\s*"{re.escape(route.path)}",\s*(\w+)', source
            )
            assert registered, f"no handler registered for {route.method} {route.path}"
            handler = registered.group(1)
            if (route.auth == "operator") != calls.get(handler, False):
                mismatches.append(f"{route.method} {route.path} ({handler})")
        assert mismatches == []


class TestBearerToken:
    @pytest.mark.parametrize(("method", "path"), PRIVATE_ROUTES, ids=PRIVATE_IDS)
    def test_a_non_public_route_refuses_a_request_without_a_token(
        self, server: ApiServer, method: str, path: str
    ) -> None:
        response = _call(server, method, path, {})
        assert response.status == 401
        assert response.body["error"]["details"]["reason"] == "missing_token"

    @pytest.mark.parametrize(("method", "path"), PRIVATE_ROUTES, ids=PRIVATE_IDS)
    def test_a_non_public_route_refuses_an_invalid_token(
        self, server: ApiServer, method: str, path: str
    ) -> None:
        response = _call(server, method, path, {"authorization": "Bearer nope"})
        assert response.status == 401
        assert response.body["error"]["details"]["reason"] == "invalid_token"

    @pytest.mark.parametrize("path", sorted(PUBLIC_PATHS))
    def test_a_public_route_needs_no_token(self, server: ApiServer, path: str) -> None:
        assert _call(server, "GET", path, {}).status == 200

    def test_the_operator_key_alone_is_not_a_bearer_token(self, server: ApiServer) -> None:
        response = _call(server, "GET", "/v1/audit", {"x-operator-key": "test-operator-key"})
        assert response.status == 401
        assert response.body["error"]["details"]["reason"] == "missing_token"


class TestOperatorKey:
    @pytest.mark.parametrize(("method", "path"), OPERATOR_ROUTES, ids=OPERATOR_IDS)
    def test_an_operator_route_refuses_a_request_without_the_key(
        self, server: ApiServer, method: str, path: str
    ) -> None:
        response = _call(server, method, path, AUTH)
        assert response.status == 401
        assert response.body["error"]["details"]["reason"] == "operator_key_required"

    @pytest.mark.parametrize(("method", "path"), OPERATOR_ROUTES, ids=OPERATOR_IDS)
    def test_an_operator_route_refuses_an_invalid_key(
        self, server: ApiServer, method: str, path: str
    ) -> None:
        response = _call(server, method, path, {**AUTH, "x-operator-key": "wrong"})
        assert response.status == 401
        assert response.body["error"]["details"]["reason"] == "operator_key_required"

    @pytest.mark.parametrize(("method", "path"), OPERATOR_ROUTES, ids=OPERATOR_IDS)
    def test_an_operator_route_is_disabled_without_a_configured_key(
        self, server_without_operator_key: ApiServer, method: str, path: str
    ) -> None:
        response = _call(server_without_operator_key, method, path, AUTH)
        assert response.status == 401
        assert response.body["error"]["details"]["reason"] == "operator_key_not_configured"
