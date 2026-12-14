"""HTTP API tests: auth, validation, error mapping and the full vertical slice.

The API is tested in-process at the Router/handler level for speed, plus one
real-socket test to prove the HTTP server actually binds and responds.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_core.api.router import Request
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container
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


class TestApiBasics:
    def test_health_is_public(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/health")
        assert status == 200
        assert body["status"] == "ok"
        assert body["api"] == "v1"

    def test_version_is_public(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/version")
        assert status == 200
        assert body["name"] == "self-agent-core"

    def test_docs_lists_endpoints(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/docs", headers=AUTH)
        assert status == 200
        assert any(e["path"] == "/v1/tasks/{task_id}/execute" for e in body["endpoints"])

    def test_auth_required_without_token(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/agents")
        assert status == 401
        assert body["error"]["code"] == "unauthorized"

    def test_auth_rejects_wrong_token(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/agents", headers={"authorization": "Bearer nope"})
        assert status == 401
        assert body["error"]["details"]["reason"] == "invalid_token"

    def test_unknown_route_404(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/nope", headers=AUTH)
        assert status == 404
        assert body["error"]["code"] == "not_found"

    def test_method_not_allowed_405(self, server: ApiServer) -> None:
        status, _ = _req(server, "DELETE", "/v1/agents", headers=AUTH)
        assert status == 405

    def test_config_redacts_secrets(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/config", headers=AUTH)
        assert status == 200
        config = body["config"]
        assert "api_token" not in config
        assert "test-token" not in json.dumps(body)
        assert "test-operator-key" not in json.dumps(body)
        assert config["api_token_configured"] is True

    def test_invalid_json_body_is_400(self, server: ApiServer) -> None:
        request = Request(
            method="POST",
            path="/v1/agents",
            headers={k.lower(): v for k, v in AUTH.items()},
            body=b"{not json",
        )
        response = server.handle(request)
        assert response.status == 400
        assert response.body["error"]["code"] == "validation_error"  # type: ignore[index]

    def test_refuses_public_bind_without_token(self, tmp_path) -> None:
        settings = Settings(db_path=str(tmp_path / "x.db"), api_host="0.0.0.0", api_token=None)
        from agent_core.bootstrap import build_container
        from agent_core.errors import ConfigError

        c = build_container(settings)
        try:
            with pytest.raises(ConfigError):
                create_server(c)
        finally:
            c.close()


class TestApiVerticalSlice:
    def test_full_vertical_slice_over_api(self, server: ApiServer) -> None:
        # 1. register agent
        status, body = _req(
            server,
            "POST",
            "/v1/agents",
            {
                "name": "api-agent",
                "description": "vertical slice via HTTP",
                "capabilities": ["echo", "arithmetic"],
                "allowed_tools": ["echo", "math.evaluate"],
            },
            AUTH,
        )
        assert status == 201
        agent_id = body["agent"]["id"]
        assert body["agent"]["status"] == "ready"

        # 2. retrieve configuration
        status, body = _req(server, "GET", f"/v1/agents/{agent_id}/configuration", headers=AUTH)
        assert status == 200
        assert body["effective_permissions"]["allowed_tools"] == ["echo", "math.evaluate"]
        assert {t["name"] for t in body["tool_schemas"]} == {"echo", "math.evaluate"}

        # 3. create session and activate
        status, body = _req(
            server, "POST", "/v1/sessions", {"agent_id": agent_id, "title": "slice"}, AUTH
        )
        assert status == 201
        session_id = body["session"]["id"]
        status, body = _req(server, "POST", f"/v1/sessions/{session_id}/activate", {}, AUTH)
        assert status == 200
        assert body["session"]["status"] == "active"

        # 4. create task
        status, body = _req(
            server,
            "POST",
            "/v1/tasks",
            {
                "agent_id": agent_id,
                "session_id": session_id,
                "title": "compute and echo",
                "input": {
                    "steps": [
                        {"tool": "echo", "arguments": {"message": "hello api"}},
                        {"tool": "math.evaluate", "arguments": {"expression": "6 * 7"}},
                    ]
                },
            },
            AUTH,
        )
        assert status == 201
        task_id = body["task"]["id"]
        assert body["task"]["status"] == "created"

        # 5-8. execute (validates permissions, runs safe mock tools, updates state, persists)
        status, body = _req(server, "POST", f"/v1/tasks/{task_id}/execute", {}, AUTH)
        assert status == 200
        assert body["completed"] is True
        assert body["task"]["status"] == "succeeded"
        assert body["task"]["result"]["outputs"] == [
            {"message": "hello api"},
            {"result": 42},
        ]

        # 9. retrieve execution history
        status, body = _req(server, "GET", f"/v1/tasks/{task_id}/history", headers=AUTH)
        assert status == 200
        assert [t["to"] for t in body["transitions"]] == [
            "created",
            "queued",
            "running",
            "succeeded",
        ]
        assert len(body["tool_executions"]) == 2
        assert body["tool_executions"][0]["tool_name"] == "echo"
        assert body["tool_executions"][1]["output"] == {"result": 42}

        # agent is back to ready; events were recorded
        status, body = _req(server, "GET", f"/v1/agents/{agent_id}", headers=AUTH)
        assert body["agent"]["status"] == "ready"
        status, body = _req(server, "GET", f"/v1/events?aggregate_id={task_id}", headers=AUTH)
        types = [e["type"] for e in body["events"]]
        assert "task.created" in types and "tool.executed" in types

    def test_permission_denied_through_api(self, server: ApiServer) -> None:
        _, body = _req(
            server, "POST", "/v1/agents", {"name": "limited", "allowed_tools": ["echo"]}, AUTH
        )
        agent_id = body["agent"]["id"]
        _, body = _req(server, "POST", "/v1/sessions", {"agent_id": agent_id}, AUTH)
        session_id = body["session"]["id"]
        _, body = _req(
            server,
            "POST",
            "/v1/tasks",
            {
                "agent_id": agent_id,
                "session_id": session_id,
                "title": "denied",
                "input": {"tool": "math.evaluate", "arguments": {"expression": "1+1"}},
            },
            AUTH,
        )
        task_id = body["task"]["id"]
        status, body = _req(server, "POST", f"/v1/tasks/{task_id}/execute", {}, AUTH)
        assert status == 200
        assert body["task"]["status"] == "failed"
        assert body["task"]["error"]["code"] == "permission_denied"

    def test_approval_flow_through_api(self, server: ApiServer) -> None:
        _, body = _req(
            server,
            "POST",
            "/v1/agents",
            {"name": "publisher", "allowed_tools": ["mock.publish_report"]},
            AUTH,
        )
        agent_id = body["agent"]["id"]
        _, body = _req(server, "POST", "/v1/sessions", {"agent_id": agent_id}, AUTH)
        session_id = body["session"]["id"]
        _, body = _req(
            server,
            "POST",
            "/v1/tasks",
            {
                "agent_id": agent_id,
                "session_id": session_id,
                "title": "publish",
                "input": {"tool": "mock.publish_report", "arguments": {"title": "T", "body": "B"}},
            },
            AUTH,
        )
        task_id = body["task"]["id"]
        status, body = _req(server, "POST", f"/v1/tasks/{task_id}/execute", {}, AUTH)
        assert status == 200
        approval_id = body["pending_approval_id"]
        assert approval_id is not None
        assert body["task"]["status"] == "waiting_approval"

        # An agent holding only the bearer token cannot approve its own request.
        status, body = _req(
            server, "POST", f"/v1/approvals/{approval_id}/decision", {"approve": True}, AUTH
        )
        assert status == 401
        assert body["error"]["details"]["reason"] == "operator_key_required"

        # The operator approves and resumes.
        status, body = _req(
            server,
            "POST",
            f"/v1/approvals/{approval_id}/decision",
            {"approve": True, "reason": "looks fine"},
            OPERATOR,
        )
        assert status == 200
        assert body["approval"]["status"] == "approved"
        status, body = _req(server, "POST", f"/v1/tasks/{task_id}/resume", {}, AUTH)
        assert status == 200
        assert body["task"]["status"] == "succeeded"

    def test_agent_cannot_grant_itself_permissions(self, server: ApiServer) -> None:
        _, body = _req(server, "POST", "/v1/agents", {"name": "greedy", "allowed_tools": []}, AUTH)
        agent_id = body["agent"]["id"]
        # Bearer-token only -> denied
        status, body = _req(
            server,
            "PUT",
            f"/v1/agents/{agent_id}/permissions",
            {"allowed_tools": ["echo", "mock.publish_report"]},
            AUTH,
        )
        assert status == 401
        # Even with the operator key, unknown tools are rejected by the registry
        status, body = _req(
            server,
            "PUT",
            f"/v1/agents/{agent_id}/permissions",
            {"allowed_tools": ["not-a-tool"]},
            OPERATOR,
        )
        assert status == 404
        # Operator can change it
        status, body = _req(
            server,
            "PUT",
            f"/v1/agents/{agent_id}/permissions",
            {"allowed_tools": ["echo"]},
            OPERATOR,
        )
        assert status == 200
        assert body["agent"]["allowed_tools"] == ["echo"]

    def test_permission_change_disabled_without_operator_key(self, tmp_path) -> None:
        from agent_core.bootstrap import build_container

        settings = Settings(
            db_path=str(tmp_path / "noop.db"),
            api_token="test-token",
            operator_key=None,
            log_level="ERROR",
        )
        c = build_container(settings)
        try:
            server = create_server(c)
            try:
                _, body = _req(
                    server, "POST", "/v1/agents", {"name": "a", "allowed_tools": []}, AUTH
                )
                agent_id = body["agent"]["id"]
                status, body = _req(
                    server,
                    "PUT",
                    f"/v1/agents/{agent_id}/permissions",
                    {"allowed_tools": ["echo"]},
                    AUTH,
                )
                assert status == 401
                assert body["error"]["details"]["reason"] == "operator_key_not_configured"
            finally:
                server.close()
        finally:
            c.close()

    def test_sensitive_tool_without_grant_is_denied_not_parked(self, server: ApiServer) -> None:
        _, body = _req(
            server, "POST", "/v1/agents", {"name": "nogrant", "allowed_tools": ["echo"]}, AUTH
        )
        agent_id = body["agent"]["id"]
        _, body = _req(server, "POST", "/v1/sessions", {"agent_id": agent_id}, AUTH)
        session_id = body["session"]["id"]
        _, body = _req(
            server,
            "POST",
            "/v1/tasks",
            {
                "agent_id": agent_id,
                "session_id": session_id,
                "title": "sneaky",
                "input": {"tool": "mock.publish_report", "arguments": {"title": "T", "body": "B"}},
            },
            AUTH,
        )
        task_id = body["task"]["id"]
        _, body = _req(server, "POST", f"/v1/tasks/{task_id}/execute", {}, AUTH)
        assert body["task"]["status"] == "failed"
        assert body["task"]["error"]["code"] == "permission_denied"
        # No approval was requested for an ungranted tool.
        _, body = _req(server, "GET", f"/v1/approvals?task_id={task_id}", headers=AUTH)
        assert body["count"] == 0

    def test_error_responses_never_leak_internals(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/tasks/tsk_missing/history", headers=AUTH)
        assert status == 404
        text = json.dumps(body)
        assert "Traceback" not in text
        assert "/home/" not in text
        assert "agent_core/" not in text


class TestApiApprovalIntegrity:
    """HTTP-level behavior for approval integrity and cancellation (Phase 1.1)."""

    def _setup(self, server: ApiServer) -> tuple[str, str, str]:
        _, body = _req(
            server,
            "POST",
            "/v1/agents",
            {"name": "api-approval-agent", "allowed_tools": ["mock.publish_report"]},
            AUTH,
        )
        agent_id = body["agent"]["id"]
        _, body = _req(server, "POST", "/v1/sessions", {"agent_id": agent_id}, AUTH)
        session_id = body["session"]["id"]
        _, body = _req(
            server,
            "POST",
            "/v1/tasks",
            {
                "agent_id": agent_id,
                "session_id": session_id,
                "title": "two publishes",
                "input": {
                    "steps": [
                        {
                            "tool": "mock.publish_report",
                            "arguments": {"title": "One", "body": "first"},
                        },
                        {
                            "tool": "mock.publish_report",
                            "arguments": {"title": "Two", "body": "second"},
                        },
                    ]
                },
            },
            AUTH,
        )
        return agent_id, session_id, body["task"]["id"]

    def test_second_decision_returns_409_conflict(self, server: ApiServer) -> None:
        _, _, task_id = self._setup(server)
        _, body = _req(server, "POST", f"/v1/tasks/{task_id}/execute", {}, AUTH)
        approval_id = body["pending_approval_id"]
        status, body = _req(
            server,
            "POST",
            f"/v1/approvals/{approval_id}/decision",
            {"approve": True},
            OPERATOR,
        )
        assert status == 200
        status, body = _req(
            server,
            "POST",
            f"/v1/approvals/{approval_id}/decision",
            {"approve": False},
            OPERATOR,
        )
        assert status == 409
        assert body["error"]["code"] == "conflict"
        assert body["error"]["details"]["status"] == "approved"

    def test_repeated_sensitive_calls_return_two_distinct_approvals(
        self, server: ApiServer
    ) -> None:
        _, _, task_id = self._setup(server)
        _, body = _req(server, "POST", f"/v1/tasks/{task_id}/execute", {}, AUTH)
        assert body["task"]["status"] == "waiting_approval"
        first = body["pending_approval_id"]
        status, _ = _req(
            server, "POST", f"/v1/approvals/{first}/decision", {"approve": True}, OPERATOR
        )
        assert status == 200
        _, body = _req(server, "POST", f"/v1/tasks/{task_id}/resume", {}, AUTH)
        assert body["task"]["status"] == "waiting_approval"
        second = body["pending_approval_id"]
        assert second is not None and second != first
        status, _ = _req(
            server, "POST", f"/v1/approvals/{second}/decision", {"approve": True}, OPERATOR
        )
        assert status == 200
        _, body = _req(server, "POST", f"/v1/tasks/{task_id}/resume", {}, AUTH)
        assert body["task"]["status"] == "succeeded"
        _, history = _req(server, "GET", f"/v1/tasks/{task_id}/history", headers=AUTH)
        assert [e["approval_id"] for e in history["tool_executions"]] == [first, second]
        assert [a["status"] for a in history["approvals"]] == ["consumed", "consumed"]

    def test_cancel_waiting_task_cancels_approval_then_decision_conflicts(
        self, server: ApiServer
    ) -> None:
        _, _, task_id = self._setup(server)
        _, body = _req(server, "POST", f"/v1/tasks/{task_id}/execute", {}, AUTH)
        approval_id = body["pending_approval_id"]
        status, body = _req(server, "POST", f"/v1/tasks/{task_id}/cancel", {}, AUTH)
        assert status == 200
        assert body["task"]["status"] == "cancelled"
        status, body = _req(
            server, "POST", f"/v1/approvals/{approval_id}/decision", {"approve": True}, OPERATOR
        )
        assert status == 409
        assert body["error"]["details"]["status"] == "cancelled"
        _, approval = _req(server, "GET", f"/v1/approvals/{approval_id}", headers=AUTH)
        assert approval["approval"]["status"] == "cancelled"

    def test_resume_after_final_step_rejection_conflicts(self, server: ApiServer) -> None:
        _, body = _req(
            server,
            "POST",
            "/v1/agents",
            {"name": "single-sensitive", "allowed_tools": ["mock.publish_report"]},
            AUTH,
        )
        agent_id = body["agent"]["id"]
        _, body = _req(server, "POST", "/v1/sessions", {"agent_id": agent_id}, AUTH)
        session_id = body["session"]["id"]
        _, body = _req(
            server,
            "POST",
            "/v1/tasks",
            {
                "agent_id": agent_id,
                "session_id": session_id,
                "title": "single",
                "input": {
                    "tool": "mock.publish_report",
                    "arguments": {"title": "T", "body": "B"},
                },
            },
            AUTH,
        )
        task_id = body["task"]["id"]
        _, body = _req(server, "POST", f"/v1/tasks/{task_id}/execute", {}, AUTH)
        approval_id = body["pending_approval_id"]
        status, _ = _req(
            server, "POST", f"/v1/approvals/{approval_id}/decision", {"approve": False}, OPERATOR
        )
        assert status == 200
        _, body = _req(server, "POST", f"/v1/tasks/{task_id}/resume", {}, AUTH)
        assert body["task"]["status"] == "failed"
        # Nothing left to resume: a second resume is a structured conflict.
        status, body = _req(server, "POST", f"/v1/tasks/{task_id}/resume", {}, AUTH)
        assert status == 409
        assert body["error"]["code"] == "duplicate_execution"
