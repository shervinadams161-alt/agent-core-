"""HTTP API tests for the multi-step planning engine (`/v1/plans`).

Covers the resource surface (create/list/get/execute/revise/cancel), the
typed failures (404/409/422), scope enforcement (`reasoning:read` vs
`reasoning:write`), owner scoping for agent-scoped tokens, the planning
audit category and the `aggregate_type=plan` event authorization branch.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.router import Request
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container, build_container
from agent_core.config import Settings

AUTH = {"authorization": "Bearer test-token"}
OPERATOR = {"authorization": "Bearer test-token", "x-operator-key": "test-operator-key"}


@pytest.fixture()
def server(container: Container):
    s = create_server(container)
    try:
        yield s
    finally:
        s.close()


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


def _agent_and_session(
    server: ApiServer, allowed: list[str], *, name: str = "plan-api"
) -> tuple[str, str]:
    _, body = _req(server, "POST", "/v1/agents", {"name": name, "allowed_tools": allowed}, AUTH)
    agent_id = body["agent"]["id"]
    _, body = _req(server, "POST", "/v1/sessions", {"agent_id": agent_id}, AUTH)
    session_id = body["session"]["id"]
    _req(server, "POST", f"/v1/sessions/{session_id}/activate", {}, AUTH)
    return agent_id, session_id


def _create_plan(
    server: ApiServer,
    *,
    goal: str = "do the work",
    steps: list[dict[str, Any]] | None = None,
    agent_id: str | None = None,
    session_id: str | None = None,
    strategy: str = "deterministic",
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    body: dict[str, Any] = {"goal": goal, "strategy": strategy}
    if steps is not None:
        body["steps"] = steps
    if agent_id is not None:
        body["agent_id"] = agent_id
    if session_id is not None:
        body["session_id"] = session_id
    return _req(server, "POST", "/v1/plans", body, headers or AUTH)


def _echo_step(message: str = "hello", **extra: Any) -> dict[str, Any]:
    step: dict[str, Any] = {"id": "say", "tool": "echo", "arguments": {"message": message}}
    step.update(extra)
    return step


class TestPlanApi:
    def test_create_returns_201_and_the_verified_plan(self, server: ApiServer) -> None:
        status, body = _create_plan(server, steps=[_echo_step()], goal="greet")
        assert status == 201
        plan = body["plan"]
        assert plan["id"].startswith("pln_")
        assert plan["status"] == "ready" and plan["revision"] == 1
        assert plan["strategy"] == "deterministic"
        assert plan["verification"] == {"ok": True, "issues": [], "normalized_order": False}
        assert plan["steps"][0] == {
            "id": "say",
            "tool": "echo",
            "arguments": {"message": "hello"},
            "depends_on": [],
            "expect": [],
        }
        assert plan["history"][0]["revision"] == 1
        assert plan["task_id"] is None

    def test_create_rejects_unknown_keys_and_bad_shapes(self, server: ApiServer) -> None:
        status, body = _req(server, "POST", "/v1/plans", {"goal": "x", "bogus": 1}, AUTH)
        assert status == 400 and body["error"]["details"]["unknown"] == ["bogus"]
        status, body = _req(server, "POST", "/v1/plans", {"goal": "  "}, AUTH)
        assert status == 400 and body["error"]["details"]["field"] == "goal"
        status, body = _create_plan(server, steps=[_echo_step()], strategy="bogus")
        assert status == 400
        status, body = _create_plan(server, agent_id="agt_missing", session_id="ses_missing")
        assert status == 404
        agent_id, _session_id = _agent_and_session(server, ["echo"], name="together-agent")
        status, body = _req(server, "POST", "/v1/plans", {"goal": "x", "agent_id": agent_id}, AUTH)
        assert status == 400 and "together" in body["error"]["message"]

    def test_create_unverifiable_steps_is_422_plan_invalid(self, server: ApiServer) -> None:
        status, body = _create_plan(server, steps=[{"id": "bad", "tool": "nope", "arguments": {}}])
        assert status == 422
        error = body["error"]
        assert error["code"] == "plan_invalid"
        assert error["details"]["issues"][0]["code"] == "unknown_tool"
        assert error["details"]["attempts"] == 1
        assert error["details"]["transcript"][0]["stage"] == "verify"

    def test_list_envelope_filters_and_paging(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(server, ["echo"], name="list-agent")
        first, body_a = _create_plan(
            server, goal="first", steps=[_echo_step("a")], agent_id=agent_id, session_id=session_id
        )
        second, body_b = _create_plan(server, goal="second", steps=[_echo_step("b")])
        assert first == second == 201
        status, body = _req(server, "GET", "/v1/plans?limit=1", headers=AUTH)
        assert status == 200
        assert body["count"] == 1 and body["limit"] == 1 and body["has_more"] is True
        assert len(body["plans"]) == 1
        status, body = _req(server, "GET", "/v1/plans?limit=10&status=ready", headers=AUTH)
        assert {p["id"] for p in body["plans"]} == {body_a["plan"]["id"], body_b["plan"]["id"]}
        status, body = _req(server, "GET", "/v1/plans?status=bogus", headers=AUTH)
        assert status == 400
        status, body = _req(server, "GET", f"/v1/plans?agent_id={agent_id}", headers=AUTH)
        assert [p["id"] for p in body["plans"]] == [body_a["plan"]["id"]]

    def test_get_and_missing_plan(self, server: ApiServer) -> None:
        _, created = _create_plan(server, steps=[_echo_step()])
        plan_id = created["plan"]["id"]
        status, body = _req(server, "GET", f"/v1/plans/{plan_id}", headers=AUTH)
        assert status == 200 and body["plan"]["id"] == plan_id
        status, body = _req(server, "GET", "/v1/plans/pln_missing", headers=AUTH)
        assert status == 404 and body["error"]["code"] == "not_found"

    def test_execute_runs_task_and_reports(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(
            server, ["echo", "math.evaluate"], name="execute-api"
        )
        _, created = _create_plan(
            server,
            goal="compute",
            steps=[
                {
                    "id": "calc",
                    "tool": "math.evaluate",
                    "arguments": {"expression": "6*7"},
                    "expect": {"path": "result", "equals": 42},
                }
            ],
            agent_id=agent_id,
            session_id=session_id,
        )
        plan_id = created["plan"]["id"]
        status, body = _req(server, "POST", f"/v1/plans/{plan_id}/execute", {}, AUTH)
        assert status == 200
        assert body["completed"] is True
        assert body["task_status"] == "succeeded"
        assert body["task_id"].startswith("tsk_")
        assert body["pending_approval_id"] is None
        assert body["plan"]["status"] == "completed"
        assert body["plan"]["result"] == {"steps_executed": 1, "outputs": [{"result": 42}]}
        assert body["tool_executions"]
        # Terminal plans refuse another execution with 409.
        status, body = _req(server, "POST", f"/v1/plans/{plan_id}/execute", {}, AUTH)
        assert status == 409

    def test_execute_gate_failure_is_a_typed_task_failure(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(server, ["math.evaluate"], name="gate-api")
        _, created = _create_plan(
            server,
            steps=[
                {
                    "id": "calc",
                    "tool": "math.evaluate",
                    "arguments": {"expression": "6*7"},
                    "expect": {"path": "result", "equals": 41},
                }
            ],
            agent_id=agent_id,
            session_id=session_id,
        )
        status, body = _req(server, "POST", f"/v1/plans/{created['plan']['id']}/execute", {}, AUTH)
        assert status == 200
        assert body["plan"]["status"] == "failed"
        assert body["task_status"] == "failed"
        assert body["plan"]["error"]["code"] == "expectation_failed"
        assert body["plan"]["error"]["details"]["expected"] == 41

    def test_execute_waits_for_approval_and_resumes(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(
            server, ["mock.publish_report"], name="approval-api"
        )
        _, created = _create_plan(
            server,
            steps=[
                {
                    "id": "publish",
                    "tool": "mock.publish_report",
                    "arguments": {"title": "T", "body": "B"},
                }
            ],
            agent_id=agent_id,
            session_id=session_id,
        )
        plan_id = created["plan"]["id"]
        status, body = _req(server, "POST", f"/v1/plans/{plan_id}/execute", {}, AUTH)
        assert status == 200
        assert body["plan"]["status"] == "waiting_approval"
        approval_id = body["pending_approval_id"]
        assert approval_id and approval_id == body["plan"]["pending_approval_id"]
        status, approval = _req(
            server,
            "POST",
            f"/v1/approvals/{approval_id}/decision",
            {"approve": True},
            OPERATOR,
        )
        assert status == 200, approval
        status, body = _req(server, "POST", f"/v1/plans/{plan_id}/execute", {}, AUTH)
        assert status == 200 and body["plan"]["status"] == "completed"

    def test_revise_increments_revision_and_bounds_it(self, server: ApiServer) -> None:
        _, created = _create_plan(server, steps=[_echo_step("one")])
        plan_id = created["plan"]["id"]
        status, body = _req(
            server,
            "POST",
            f"/v1/plans/{plan_id}/revise",
            {"steps": [_echo_step("two")], "feedback": "change the message"},
            AUTH,
        )
        assert status == 200
        assert body["plan"]["revision"] == 2
        assert body["plan"]["steps"][0]["arguments"] == {"message": "two"}
        assert body["plan"]["history"][1]["feedback"] == "change the message"
        status, _ = _req(
            server,
            "POST",
            f"/v1/plans/{plan_id}/revise",
            {"steps": [_echo_step("three")]},
            AUTH,
        )
        assert status == 200  # revision 3 (the second and last allowed revision)
        status, body = _req(
            server,
            "POST",
            f"/v1/plans/{plan_id}/revise",
            {"steps": [_echo_step("four")]},
            AUTH,
        )
        assert status == 409 and body["error"]["details"]["code"] == "revision_limit"
        status, body = _req(
            server,
            "POST",
            f"/v1/plans/{plan_id}/revise",
            {"bogus": True},
            AUTH,
        )
        assert status == 400 and body["error"]["details"]["unknown"] == ["bogus"]

    def test_cancel_transitions_and_terminal_conflicts(self, server: ApiServer) -> None:
        _, created = _create_plan(server, steps=[_echo_step()])
        plan_id = created["plan"]["id"]
        status, body = _req(
            server, "POST", f"/v1/plans/{plan_id}/cancel", {"reason": "not needed"}, AUTH
        )
        assert status == 200 and body["plan"]["status"] == "cancelled"
        status, body = _req(server, "POST", f"/v1/plans/{plan_id}/cancel", {}, AUTH)
        assert status == 409
        status, body = _req(server, "POST", f"/v1/plans/{plan_id}/execute", {}, AUTH)
        assert status == 409
        # A cancelled plan is a valid revision base (revive path).
        status, body = _req(
            server,
            "POST",
            f"/v1/plans/{plan_id}/revise",
            {"steps": [_echo_step("revived")]},
            AUTH,
        )
        assert status == 200 and body["plan"]["status"] == "ready"

    def test_dag_graph_steps_execute_and_recover_endpoints(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(server, ["echo"], name="dag-api")
        status, created = _req(
            server,
            "POST",
            "/v1/plans",
            {
                "goal": "dag api",
                "strategy": "deterministic",
                "steps": [
                    {
                        "id": "child",
                        "tool": "echo",
                        "arguments": {"message": {"$from": "parent", "path": "message"}},
                        "depends_on": ["parent"],
                    },
                    {
                        "id": "parent",
                        "tool": "echo",
                        "arguments": {"message": "parent-output"},
                    },
                ],
                "agent_id": agent_id,
                "session_id": session_id,
                "execution_mode": "dag",
                "max_concurrent": 2,
            },
            AUTH,
        )
        assert status == 201
        plan_id = created["plan"]["id"]
        status, graph = _req(server, "GET", f"/v1/plans/{plan_id}/graph", headers=AUTH)
        assert status == 200
        assert graph["graph"]["topological_order"] == ["parent", "child"]
        assert graph["graph"]["critical_path"]["path"] == ["parent", "child"]
        status, steps = _req(server, "GET", f"/v1/plans/{plan_id}/steps", headers=AUTH)
        assert status == 200 and steps["steps"] == [] and steps["count"] == 0

        status, executed = _req(server, "POST", f"/v1/plans/{plan_id}/execute", {}, AUTH)
        assert status == 200
        assert executed["plan"]["status"] == "completed"
        assert executed["task_id"].startswith("tsk_plan_")
        assert executed["task_status"] == "succeeded"
        assert executed["completed"] is True
        assert executed["plan"]["result"]["evaluation"]["passed"] is True
        status, steps = _req(server, "GET", f"/v1/plans/{plan_id}/steps", headers=AUTH)
        assert status == 200
        by_id = {step["step_id"]: step for step in steps["steps"]}
        assert set(by_id) == {"parent", "child"}
        assert all(step["status"] == "succeeded" for step in by_id.values())
        assert by_id["child"]["output"] == {"message": "parent-output"}

        status, recovered = _req(server, "POST", f"/v1/plans/{plan_id}/recover", {}, AUTH)
        assert status == 200
        assert recovered["recovered_tasks"] == 0
        assert recovered["plan"]["status"] == "completed"

    def test_cancel_propagates_to_linked_task(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(
            server, ["mock.publish_report"], name="cancel-task-api"
        )
        _, created = _create_plan(
            server,
            steps=[
                {
                    "id": "publish",
                    "tool": "mock.publish_report",
                    "arguments": {"title": "T", "body": "B"},
                }
            ],
            agent_id=agent_id,
            session_id=session_id,
        )
        plan_id = created["plan"]["id"]
        _, executed = _req(server, "POST", f"/v1/plans/{plan_id}/execute", {}, AUTH)
        assert executed["plan"]["status"] == "waiting_approval"
        _, cancelled = _req(server, "POST", f"/v1/plans/{plan_id}/cancel", {}, AUTH)
        assert cancelled["plan"]["status"] == "cancelled"
        status, task = _req(server, "GET", f"/v1/tasks/{executed['task_id']}", headers=AUTH)
        assert status == 200 and task["task"]["status"] == "cancelled"

    def test_planning_audit_category_and_events(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(server, ["echo"], name="audit-agent")
        _, created = _create_plan(
            server,
            steps=[_echo_step()],
            goal="audited",
            agent_id=agent_id,
            session_id=session_id,
        )
        plan_id = created["plan"]["id"]
        status, executed = _req(server, "POST", f"/v1/plans/{plan_id}/execute", {}, AUTH)
        assert status == 200 and executed["plan"]["status"] == "completed"
        status, body = _req(
            server,
            "GET",
            "/v1/audit?category=planning",
            headers=OPERATOR,
        )
        assert status == 200
        types = [event["type"] for event in body["events"]]
        assert types == ["plan.created", "plan.started", "plan.completed"]
        assert all(event["aggregate_id"] == plan_id for event in body["events"])
        status, body = _req(
            server,
            "GET",
            f"/v1/events?aggregate_type=plan&aggregate_id={plan_id}",
            headers=AUTH,
        )
        assert status == 200 and [e["type"] for e in body["events"]] == [
            "plan.created",
            "plan.started",
            "plan.completed",
        ]


class TestPlanScopes:
    def test_routes_require_reasoning_scopes(self) -> None:
        from agent_core.permissions.authorization import AuthorizationPolicy

        policy = AuthorizationPolicy()
        for method, template, scope in (
            ("GET", "/v1/plans", "reasoning:read"),
            ("GET", "/v1/plans/{plan_id}", "reasoning:read"),
            ("POST", "/v1/plans", "reasoning:write"),
            ("POST", "/v1/plans/{plan_id}/execute", "reasoning:write"),
            ("POST", "/v1/plans/{plan_id}/revise", "reasoning:write"),
            ("GET", "/v1/plans/{plan_id}/graph", "reasoning:read"),
            ("GET", "/v1/plans/{plan_id}/steps", "reasoning:read"),
            ("POST", "/v1/plans/{plan_id}/replan", "reasoning:write"),
            ("POST", "/v1/plans/{plan_id}/recover", "reasoning:write"),
            ("POST", "/v1/plans/{plan_id}/cancel", "reasoning:write"),
        ):
            assert policy.required_scope(method, template) == scope


class TestPlanOwnerScoping:
    @pytest.fixture()
    def scoped(self, tmp_path: Any):
        settings = Settings(
            db_path=tmp_path / "scoped-plans.db",
            api_token="operator-secret",
            operator_key="operator-secret",
            token_signing_secret="dedicated-signing-secret-xyz",
            log_level="ERROR",
        )
        container = build_container(settings, env={})
        server = create_server(container)
        try:
            agent = container.agents.register(
                RegisterAgentRequest(name="owner-agent", allowed_tools=("echo",))
            )
            other = container.agents.register(
                RegisterAgentRequest(name="other-agent", allowed_tools=("echo",))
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
                        + '", "scopes": ["reasoning:read", "reasoning:write", '
                        + '"sessions:read", "sessions:write", "tasks:read", '
                        + '"observability:read"], '
                        + '"ttl_seconds": 3600}'
                    ).encode(),
                )
            )
            assert token.status == 201, token.body
            yield server, container, agent, other, token.body["token"]
        finally:
            server.close()
            container.close()

    def _headers(self, token: str) -> dict[str, str]:
        return {"authorization": f"Bearer {token}"}

    def test_agent_token_cannot_create_for_another_agent(self, scoped: Any) -> None:
        server, _container, _agent, other, token = scoped
        status, body = _req(
            server,
            "POST",
            "/v1/plans",
            {"goal": "foreign", "agent_id": other.id},
            self._headers(token),
        )
        assert status == 403
        status, body = _req(
            server,
            "POST",
            "/v1/plans",
            {"goal": "missing session", "agent_id": _agent.id, "session_id": "ses_missing"},
            self._headers(token),
        )
        assert status == 404

    def test_agent_token_sees_only_owned_plans(self, scoped: Any) -> None:
        server, _container, agent, other, token = scoped
        auth = {"authorization": "Bearer operator-secret"}
        _, mine = _create_plan(
            server, goal="mine", steps=[_echo_step()], headers=self._headers(token)
        )
        _, theirs = _req(
            server,
            "POST",
            "/v1/plans",
            {
                "goal": "theirs",
                "steps": [_echo_step()],
                "agent_id": other.id,
                "session_id": _new_session(server, other.id, auth),
            },
            auth,
        )
        assert mine["plan"]["owner_agent_id"] == agent.id
        status, body = _req(server, "GET", "/v1/plans", headers=self._headers(token))
        assert status == 200 and [p["id"] for p in body["plans"]] == [mine["plan"]["id"]]
        status, _ = _req(
            server,
            "GET",
            f"/v1/plans/{theirs['plan']['id']}",
            headers=self._headers(token),
        )
        assert status == 403
        status, _ = _req(
            server,
            "POST",
            f"/v1/plans/{theirs['plan']['id']}/execute",
            {},
            self._headers(token),
        )
        assert status == 403
        for method, suffix in (
            ("POST", "cancel"),
            ("POST", "replan"),
            ("POST", "recover"),
            ("GET", "graph"),
            ("GET", "steps"),
        ):
            status, _ = _req(
                server,
                method,
                f"/v1/plans/{theirs['plan']['id']}/{suffix}",
                {} if method == "POST" else None,
                self._headers(token),
            )
            assert status == 403, suffix
        # Events for a foreign plan aggregate are refused by the same branch.
        status, _ = _req(
            server,
            "GET",
            f"/v1/events?aggregate_type=plan&aggregate_id={theirs['plan']['id']}",
            headers=self._headers(token),
        )
        assert status == 403
        status, body = _req(
            server,
            "GET",
            f"/v1/events?aggregate_type=plan&aggregate_id={mine['plan']['id']}",
            headers=self._headers(token),
        )
        assert status == 200 and body["events"][0]["type"] == "plan.created"

    def test_agent_token_needs_the_scope(self, scoped: Any, tmp_path: Any) -> None:
        server, _container, _agent, _other, _token = scoped
        run_only = server.handle(
            Request(
                method="POST",
                path="/v1/tokens",
                headers={
                    "authorization": "Bearer operator-secret",
                    "x-operator-key": "operator-secret",
                },
                body=(
                    '{"agent_id": "'
                    + _agent.id
                    + '", "scopes": ["reasoning:read"], "ttl_seconds": 3600}'
                ).encode(),
            )
        )
        assert run_only.status == 201
        headers = self._headers(run_only.body["token"])
        status, body = _req(server, "GET", "/v1/plans", headers=headers)
        assert status == 200
        status, body = _req(server, "POST", "/v1/plans", {"goal": "no"}, headers)
        assert status == 403 and body["error"]["details"]["required_scope"] == "reasoning:write"


def _new_session(server: ApiServer, agent_id: str, headers: dict[str, str]) -> str:
    _, body = _req(server, "POST", "/v1/sessions", {"agent_id": agent_id}, headers)
    session_id = body["session"]["id"]
    _req(server, "POST", f"/v1/sessions/{session_id}/activate", {}, headers)
    return session_id
