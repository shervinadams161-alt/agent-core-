"""HTTP API tests for Phase 2 endpoints: providers, models, routing, transcripts."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_core.api.router import Request
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container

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


def _agent(server: ApiServer, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": "api-model-agent",
        "allowed_tools": ["echo"],
    }
    payload.update(overrides)
    status, body = _req(server, "POST", "/v1/agents", payload, headers=OPERATOR)
    assert status == 201, body
    return body["agent"]


def _session(server: ApiServer, agent_id: str) -> dict[str, Any]:
    status, body = _req(server, "POST", "/v1/sessions", {"agent_id": agent_id}, headers=AUTH)
    assert status == 201, body
    status, activated = _req(
        server, "POST", f"/v1/sessions/{body['session']['id']}/activate", headers=AUTH
    )
    assert status == 200, activated
    return activated["session"]


class TestProviderAndModelEndpoints:
    def test_providers_require_auth(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/providers")
        assert status == 401

    def test_list_providers_returns_public_config_and_health(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/providers", headers=AUTH)
        assert status == 200
        assert body["count"] == 1
        provider = body["providers"][0]
        assert provider["name"] == "mock"
        assert provider["config"]["kind"] == "mock"
        assert provider["config"]["api_key_configured"] is False
        assert "api_key" not in provider["config"]
        assert provider["health"]["status"] == "unknown"
        assert provider["health"]["available"] is True
        assert [m["name"] for m in provider["models"]] == [
            "mock-basic",
            "mock-fast",
            "mock-large",
        ]

    def test_provider_listing_never_exposes_credentials(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/providers", headers=AUTH)
        assert status == 200
        dumped = json.dumps(body)
        assert "test-token" not in dumped
        assert "test-operator-key" not in dumped
        assert '"api_key"' not in dumped
        assert "api_key_configured" in dumped

    def test_list_models(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/models", headers=AUTH)
        assert status == 200
        assert body["count"] == 3
        fast = next(m for m in body["models"] if m["model"] == "mock-fast")
        assert fast["provider"] == "mock"
        assert fast["provider_available"] is True
        assert fast["capabilities"]["streaming"] is True
        assert fast["capabilities"]["tool_calls"] is True

    def test_route_dry_run_explains_decision(self, server: ApiServer) -> None:
        status, body = _req(
            server,
            "POST",
            "/v1/models/route",
            {"model": "mock-fast", "streaming": True},
            headers=AUTH,
        )
        assert status == 200
        routing = body["routing"]
        assert routing["provider"] == "mock"
        assert routing["model"] == "mock-fast"
        assert routing["explanation"]
        assert routing["candidates"][0]["compatible"] is True

    def test_route_reports_unsupported_capability(self, server: ApiServer) -> None:
        status, body = _req(
            server,
            "POST",
            "/v1/models/route",
            {"provider": "mock", "model": "mock-basic", "streaming": True},
            headers=AUTH,
        )
        assert status == 409
        assert body["error"]["code"] == "unsupported_capability"
        candidates = body["error"]["details"]["candidates"]
        assert "missing_capability:streaming" in candidates[0]["reasons"]

    def test_route_reports_no_compatible_provider(self, server: ApiServer) -> None:
        status, body = _req(
            server,
            "POST",
            "/v1/models/route",
            {"model": "missing-model"},
            headers=AUTH,
        )
        assert status == 409
        assert body["error"]["code"] == "no_compatible_provider"

    def test_route_validates_boolean_fields(self, server: ApiServer) -> None:
        status, body = _req(
            server,
            "POST",
            "/v1/models/route",
            {"model": "mock-fast", "streaming": "yes"},
            headers=AUTH,
        )
        assert status == 400
        assert body["error"]["code"] == "validation_error"

    def test_health_reports_model_providers(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/health")
        assert status == 200
        checks = {c["name"]: c for c in body["checks"]}
        assert "model_providers" in checks
        assert checks["model_providers"]["status"] == "ok"
        assert "1/1" in checks["model_providers"]["detail"]

    def test_config_public_snapshot_includes_model_config_without_secrets(
        self, server: ApiServer
    ) -> None:
        status, body = _req(server, "GET", "/v1/config", headers=OPERATOR)
        assert status == 200
        config = body["config"]
        assert config["model"]["default_provider"] == "mock"
        assert config["model"]["default_model"] == "mock-fast"
        assert config["context"]["max_tokens"] == 8000
        dumped = json.dumps(body)
        assert "test-operator-key" not in dumped

    def test_docs_lists_model_endpoints(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/docs", headers=AUTH)
        assert status == 200
        paths = {e["path"] for e in body["endpoints"]}
        assert "/v1/providers" in paths
        assert "/v1/models" in paths
        assert "/v1/models/route" in paths
        assert "/v1/sessions/{session_id}/messages" in paths
        assert "/v1/agents/{agent_id}/model-config" in paths


class TestAgentModelConfigEndpoint:
    def test_register_agent_accepts_model_fields(self, server: ApiServer) -> None:
        agent = _agent(
            server,
            system_prompt="You are steady.",
            preferred_provider="mock",
            preferred_model="mock-large",
        )
        assert agent["system_prompt"] == "You are steady."
        assert agent["preferred_provider"] == "mock"
        assert agent["preferred_model"] == "mock-large"

    def test_model_config_requires_operator(self, server: ApiServer) -> None:
        agent = _agent(server)
        status, body = _req(
            server,
            "PUT",
            f"/v1/agents/{agent['id']}/model-config",
            {"preferred_model": "mock-large"},
            headers=AUTH,
        )
        assert status == 401 or status == 403
        assert body["error"]["code"] in {"unauthorized", "forbidden"}

    def test_update_model_config(self, server: ApiServer) -> None:
        agent = _agent(server)
        status, body = _req(
            server,
            "PUT",
            f"/v1/agents/{agent['id']}/model-config",
            {"system_prompt": "New instructions", "preferred_model": "mock-large"},
            headers=OPERATOR,
        )
        assert status == 200
        assert body["agent"]["system_prompt"] == "New instructions"
        assert body["agent"]["preferred_model"] == "mock-large"

    def test_model_config_validation(self, server: ApiServer) -> None:
        agent = _agent(server)
        status, body = _req(
            server,
            "PUT",
            f"/v1/agents/{agent['id']}/model-config",
            {},
            headers=OPERATOR,
        )
        assert status == 400

    def test_agent_configuration_exposes_model_summary(self, server: ApiServer) -> None:
        agent = _agent(server, system_prompt="Prompt text")
        status, body = _req(server, "GET", f"/v1/agents/{agent['id']}/configuration", headers=AUTH)
        assert status == 200
        config = body
        assert config["model_configuration"]["system_prompt_configured"] is True
        assert config["model_configuration"]["preferred_provider"] is None
        assert config["effective_permissions"]["default_policy"] == "deny"


class TestModelTaskHttpFlow:
    def test_prompt_task_runs_to_completion_via_api(self, server: ApiServer) -> None:
        agent = _agent(server)
        session = _session(server, agent["id"])
        status, body = _req(
            server,
            "POST",
            "/v1/tasks",
            {
                "agent_id": agent["id"],
                "session_id": session["id"],
                "title": "ask model",
                "input": {"prompt": "Say hi"},
            },
            headers=AUTH,
        )
        assert status == 201, body
        task_id = body["task"]["id"]
        status, executed = _req(server, "POST", f"/v1/tasks/{task_id}/execute", headers=AUTH)
        assert status == 200, executed
        assert executed["task"]["status"] == "succeeded"
        assert executed["task"]["result"]["text"] == "[mock:mock-fast] Say hi"

        status, history = _req(server, "GET", f"/v1/tasks/{task_id}/history", headers=AUTH)
        assert status == 200
        assert len(history["model_invocations"]) == 1
        assert history["model_invocations"][0]["provider"] == "mock"
        assert history["model_invocations"][0]["routing"]["model"] == "mock-fast"
        assert history["proposals"] == []

        status, messages = _req(
            server, "GET", f"/v1/sessions/{session['id']}/messages", headers=AUTH
        )
        assert status == 200
        assert messages["count"] == 2
        assert messages["messages"][0]["role"] == "user"
        assert messages["messages"][1]["role"] == "assistant"
        assert messages["messages"][1]["content"] == "[mock:mock-fast] Say hi"

    def test_invalid_model_task_input_rejected_at_creation(self, server: ApiServer) -> None:
        agent = _agent(server)
        session = _session(server, agent["id"])
        for bad_input in (
            {"prompt": ""},
            {"prompt": "ok", "max_output_tokens": 0},
            {"prompt": "ok", "provider": 5},
            {},
        ):
            status, body = _req(
                server,
                "POST",
                "/v1/tasks",
                {
                    "agent_id": agent["id"],
                    "session_id": session["id"],
                    "title": "bad",
                    "input": bad_input,
                },
                headers=AUTH,
            )
            assert status == 400, bad_input

    def test_model_proposal_for_sensitive_tool_waits_for_approval_via_api(
        self, server: ApiServer
    ) -> None:
        agent = _agent(server, allowed_tools=["mock.publish_report"])
        session = _session(server, agent["id"])
        prompt = (
            'TOOL_CALLS: [{"tool": "mock.publish_report", '
            '"arguments": {"title": "Report", "body": "Body"}}]'
        )
        status, body = _req(
            server,
            "POST",
            "/v1/tasks",
            {
                "agent_id": agent["id"],
                "session_id": session["id"],
                "title": "model sensitive",
                "input": {"prompt": prompt},
            },
            headers=AUTH,
        )
        assert status == 201, body
        task_id = body["task"]["id"]
        status, executed = _req(server, "POST", f"/v1/tasks/{task_id}/execute", headers=AUTH)
        assert status == 200, executed
        assert executed["task"]["status"] == "waiting_approval"
        approval_id = executed["pending_approval_id"]
        assert approval_id is not None

        status, history = _req(server, "GET", f"/v1/tasks/{task_id}/history", headers=AUTH)
        assert history["tool_executions"] == []
        assert history["proposals"][0]["status"] == "awaiting_approval"
        assert history["proposals"][0]["approval_id"] == approval_id

        status, decided = _req(
            server,
            "POST",
            f"/v1/approvals/{approval_id}/decision",
            {"approve": True, "reason": "looks fine"},
            headers=OPERATOR,
        )
        assert status == 200, decided
        status, resumed = _req(server, "POST", f"/v1/tasks/{task_id}/resume", headers=AUTH)
        assert status == 200, resumed
        assert resumed["task"]["status"] == "succeeded"
        status, history = _req(server, "GET", f"/v1/tasks/{task_id}/history", headers=AUTH)
        assert len(history["tool_executions"]) == 1
        assert history["tool_executions"][0]["approval_id"] == approval_id
        assert history["proposals"][0]["status"] == "executed"

    def test_session_messages_unknown_session_404(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/sessions/ses_missing/messages", headers=AUTH)
        assert status == 404

    def test_session_messages_require_auth(self, server: ApiServer) -> None:
        status, _ = _req(server, "GET", "/v1/sessions/ses_x/messages")
        assert status == 401
