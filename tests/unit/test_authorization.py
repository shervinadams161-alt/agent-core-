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

from agent_core.api import knowledge as knowledge_module
from agent_core.api import nodes as nodes_module
from agent_core.api import reasoning as reasoning_module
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
        # Knowledge handlers live in their own route module; inspect each module
        # rather than assuming every route is registered in routes.py.
        sections = [
            inspect.getsource(routes_module),
            inspect.getsource(knowledge_module),
            inspect.getsource(nodes_module),
            inspect.getsource(reasoning_module),
        ]
        handler_calls = []
        for source in sections:
            tree = ast.parse(source)
            handler_calls.append(
                {
                    node.name: "require_operator(" in (ast.get_source_segment(source, node) or "")
                    for node in ast.walk(tree)
                    if isinstance(node, ast.FunctionDef)
                }
            )
        mismatches = []
        for route in ROUTES:
            for source, calls in zip(sections, handler_calls, strict=True):
                registered = re.search(
                    rf'router\.add\(\s*"{route.method}",\s*"{re.escape(route.path)}",\s*(\w+)',
                    source,
                )
                if registered is None:
                    continue
                handler = registered.group(1)
                if (route.auth == "operator") != calls.get(handler, False):
                    mismatches.append(f"{route.method} {route.path} ({handler})")
                break
            else:
                raise AssertionError(f"no handler registered for {route.method} {route.path}")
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


class TestScopeTable:
    """The scope table describes exactly the live surface: no phantom keys."""

    def test_every_scope_entry_is_a_live_route(self) -> None:
        from agent_core.permissions.authorization import AuthorizationPolicy

        live = {(route.method, route.path) for route in ROUTES}
        stale = sorted(set(AuthorizationPolicy._EXACT) - live)
        assert stale == []

    def test_every_non_public_route_has_an_explicit_scope(self) -> None:
        from agent_core.permissions.authorization import AuthorizationPolicy

        missing = sorted(
            (route.method, route.path)
            for route in ROUTES
            if route.auth != "public"
            and (route.method, route.path) not in AuthorizationPolicy._EXACT
        )
        assert missing == []

    def test_admin_only_scopes_are_not_granted_to_bearer_routes(self) -> None:
        from agent_core.permissions.authorization import AuthorizationPolicy

        admin_routes = sorted(
            (route.method, route.path)
            for route in ROUTES
            if route.auth == "bearer"
            and AuthorizationPolicy.required_scope(route.method, route.path) == "operator:admin"
        )
        assert admin_routes == [
            ("GET", "/v1/config"),
            ("GET", "/v1/diagnostics"),
            ("GET", "/v1/docs"),
            ("GET", "/v1/metrics"),
            ("GET", "/v1/metrics/prometheus"),
            ("GET", "/v1/models"),
            ("GET", "/v1/openapi.json"),
            ("GET", "/v1/queue"),
            ("GET", "/v1/traces"),
            ("GET", "/v1/worker"),
            ("POST", "/v1/models/route"),
        ]


class TestScopedTokenOnBearerRoutes:
    """A scoped agent token cannot read operator-grade bearer endpoints."""

    @pytest.fixture()
    def scoped_server(self, tmp_path):
        settings = Settings(
            db_path=tmp_path / "scoped.db",
            api_token="operator-secret",
            operator_key="operator-secret",
            token_signing_secret="dedicated-signing-secret-xyz",
            log_level="ERROR",
        )
        container = build_container(settings, env={})
        server = create_server(container)
        try:
            from agent_core.agents.service import RegisterAgentRequest

            agent = container.agents.register(
                RegisterAgentRequest(name="scoped-agent", allowed_tools=("echo",))
            )
            token = server.handle(
                Request(
                    method="POST",
                    path="/v1/tokens",
                    headers={
                        "authorization": "Bearer operator-secret",
                        "x-operator-key": "operator-secret",
                    },
                    body=(
                        '{"agent_id": "'
                        + agent.id
                        + '", "scopes": ["agent:run", "memory:read", '
                        + '"observability:read", "tasks:read", "sessions:read", '
                        + '"agents:read", "reasoning:read", "workflow:read", '
                        + '"operator:admin"], "ttl_seconds": 3600}'
                    ).encode(),
                )
            )
            assert token.status == 201
            yield server, agent, token.body["token"]
        finally:
            server.close()
            container.close()

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/v1/config"),
            ("GET", "/v1/diagnostics"),
            ("GET", "/v1/docs"),
            ("GET", "/v1/metrics"),
            ("GET", "/v1/metrics/prometheus"),
            ("GET", "/v1/models"),
            ("GET", "/v1/openapi.json"),
            ("GET", "/v1/queue"),
            ("GET", "/v1/traces"),
            ("GET", "/v1/worker"),
            ("POST", "/v1/models/route"),
        ],
        ids=lambda value: value if isinstance(value, str) else None,
    )
    def test_admin_scoped_bearer_routes_reject_a_scoped_token(
        self, scoped_server, method: str, path: str
    ) -> None:
        server, agent, _token = scoped_server
        # A token minted without operator:admin cannot reach these routes even
        # though they are bearer-only at the route-table level.
        run_only = server.handle(
            Request(
                method="POST",
                path="/v1/tokens",
                headers={
                    "authorization": "Bearer operator-secret",
                    "x-operator-key": "operator-secret",
                },
                body=(
                    '{"agent_id": "' + agent.id + '", "scopes": ["agent:run"], "ttl_seconds": 3600}'
                ).encode(),
            )
        )
        assert run_only.status == 201
        response = server.handle(
            Request(
                method=method,
                path=path,
                headers={"authorization": f"Bearer {run_only.body['token']}"},
                body=b"{}" if method == "POST" else b"",
            )
        )
        assert response.status == 403
        assert response.body["error"]["details"]["required_scope"] == "operator:admin"

    def test_operator_admin_scope_is_required_not_the_operator_key(self, scoped_server) -> None:
        server, _agent, token = scoped_server
        # A scoped token cannot satisfy the operator-key check: require_operator
        # rejects it before any scope logic (both a bearer and operator route).
        response = server.handle(
            Request(
                method="POST",
                path="/v1/budget/reset",
                headers={"authorization": f"Bearer {token}"},
                body=b'{"confirm": true}',
            )
        )
        assert response.status == 403

    def test_observability_read_scope_reaches_the_evaluation_report(self, scoped_server) -> None:
        server, _agent, token = scoped_server
        response = server.handle(
            Request(
                method="GET",
                path="/v1/evaluation/report",
                headers={"authorization": f"Bearer {token}"},
            )
        )
        assert response.status == 200

    def test_read_scope_reaches_its_own_bearer_route(self, scoped_server) -> None:
        server, _agent, token = scoped_server
        response = server.handle(
            Request(
                method="GET",
                path="/v1/workflows",
                headers={"authorization": f"Bearer {token}"},
            )
        )
        assert response.status == 200

    def test_missing_scope_is_reported_with_the_required_scope(
        self, scoped_server, tmp_path
    ) -> None:
        server, agent, _token = scoped_server
        run_only = server.handle(
            Request(
                method="POST",
                path="/v1/tokens",
                headers={
                    "authorization": "Bearer operator-secret",
                    "x-operator-key": "operator-secret",
                },
                body=(
                    '{"agent_id": "' + agent.id + '", "scopes": ["agent:run"], "ttl_seconds": 3600}'
                ).encode(),
            )
        )
        assert run_only.status == 201
        response = server.handle(
            Request(
                method="GET",
                path="/v1/workflows",
                headers={"authorization": f"Bearer {run_only.body['token']}"},
            )
        )
        assert response.status == 403
        assert response.body["error"]["details"]["required_scope"] == "workflow:read"
