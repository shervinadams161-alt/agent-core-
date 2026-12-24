"""HTTP API tests for ``POST /v1/chat`` (Control Panel live chat).

The endpoint is one synchronous, bearer-authenticated turn through the model
router. These tests pin: 401 without a valid bearer (and a scoped-token
``chat:write`` scope requirement), 400 validation with no provider call,
200 mocked replies with usage/latency reporting, the persona chat-policy
default model, redacted 429/503 mappings, and the 400
``provider_not_configured`` mapping when the server has no provider
credentials (the missing-``GEMINI_API_KEY`` case) — with no secret or
upstream text ever echoed.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from agent_core.api.openapi import spec_for
from agent_core.api.router import Request
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container, build_container
from agent_core.config import Settings
from agent_core.errors import (
    ProviderAuthenticationError,
    ProviderRateLimitError,
    ProviderUnavailableError,
)
from agent_core.permissions.authorization import AuthorizationPolicy
from agent_core.providers.base import ModelProvider
from agent_core.providers.config import ProviderConfig
from agent_core.providers.gemini import DEFAULT_GEMINI_MODELS
from agent_core.providers.mock import MockProvider
from agent_core.providers.registry import ProviderRegistry
from agent_core.providers.router import ModelRouter

AUTH = {"authorization": "Bearer test-token"}
OPERATOR = {"authorization": "Bearer test-token", "x-operator-key": "test-operator-key"}


def _req(
    server: ApiServer,
    method: str,
    path: str,
    body: dict[str, Any] | bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    if isinstance(body, bytes):
        raw = body
    elif body is not None:
        raw = json.dumps(body).encode()
    else:
        raw = b""
    request = Request(
        method=method,
        path=path,
        headers={k.lower(): v for k, v in (headers or {}).items()},
        body=raw,
    )
    response = server.handle(request)
    return response.status, response.body


def _no_sleep(_: float) -> None:
    return None


@pytest.fixture()
def server(container: Container) -> Iterator[ApiServer]:
    api_server = create_server(container)
    try:
        yield api_server
    finally:
        api_server.close()


def _custom_server(
    tmp_path: Path,
    provider: ModelProvider,
    config: ProviderConfig,
    *,
    default_provider: str,
    default_model: str,
) -> tuple[Container, ApiServer]:
    settings = Settings(
        db_path=str(tmp_path / "chat.db"),
        api_host="127.0.0.1",
        api_port=0,
        api_token="test-token",
        operator_key="test-operator-key",
        log_level="ERROR",
        model_provider=default_provider,
        model=default_model,
    )
    registry = ProviderRegistry()
    registry.register(provider, config)
    router = ModelRouter(
        registry,
        default_provider=default_provider,
        default_model=default_model,
        sleep=_no_sleep,
    )
    container = build_container(settings, env={}, provider_registry=registry, router=router)
    return container, create_server(container)


class TestChatSpec:
    def test_route_is_bearer_scoped_with_declared_body(self) -> None:
        spec = spec_for("POST", "/v1/chat")
        assert spec is not None
        assert spec.auth == "bearer"
        fields = {field.name: field for field in spec.body}
        assert set(fields) == {"message", "model", "conversation_id", "system_hint"}
        assert fields["message"].required is True
        assert AuthorizationPolicy.required_scope("POST", "/v1/chat") == "chat:write"


class TestChatAuthAndValidation:
    def test_requires_bearer_token(self, server: ApiServer) -> None:
        status, _body = _req(server, "POST", "/v1/chat", {"message": "سلام"})
        assert status == 401
        status, body = _req(
            server,
            "POST",
            "/v1/chat",
            {"message": "سلام"},
            headers={"authorization": "Bearer wrong-token"},
        )
        assert status == 401
        assert body["error"]["code"] == "unauthorized"

    def test_get_is_method_not_allowed(self, server: ApiServer) -> None:
        status, _body = _req(server, "GET", "/v1/chat", headers=AUTH)
        assert status == 405

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"message": ""},
            {"message": "   "},
            {"message": 42},
            {"message": "x" * 8001},
            {"message": "hi", "unknown_field": 1},
            {"message": "hi", "model": ""},
            {"message": "hi", "model": 7},
            {"message": "hi", "conversation_id": "bad id!"},
            {"message": "hi", "system_hint": "y" * 1001},
            {"message": "hi", "system_hint": 3},
        ],
    )
    def test_invalid_body_is_400(self, server: ApiServer, payload: dict[str, Any]) -> None:
        status, body = _req(server, "POST", "/v1/chat", payload, headers=AUTH)
        assert status == 400
        assert body["error"]["code"] == "validation_error"

    def test_invalid_json_is_400(self, server: ApiServer) -> None:
        status, body = _req(server, "POST", "/v1/chat", b"{not json", headers=AUTH)
        assert status == 400
        assert body["error"]["code"] == "validation_error"

    def test_unknown_model_is_409(self, server: ApiServer) -> None:
        status, body = _req(
            server, "POST", "/v1/chat", {"message": "hi", "model": "no-such-model"}, headers=AUTH
        )
        assert status == 409
        assert body["error"]["code"] == "no_compatible_provider"
        assert "test-token" not in json.dumps(body)


class TestChatSuccess:
    def test_mock_reply_with_usage_and_latency(self, server: ApiServer) -> None:
        status, body = _req(server, "POST", "/v1/chat", {"message": "سلام"}, headers=AUTH)
        assert status == 200
        assert "سلام" in body["reply"]
        assert body["model"] == "mock-fast"
        assert body["provider"] == "mock"
        assert body["conversation_id"].startswith("chat_")
        assert body["latency_ms"] >= 0
        tokens = body["tokens"]
        assert tokens["total_tokens"] == tokens["input_tokens"] + tokens["output_tokens"]
        assert tokens["input_tokens"] > 0

    def test_explicit_model_and_conversation_id(self, server: ApiServer) -> None:
        status, body = _req(
            server,
            "POST",
            "/v1/chat",
            {"message": "hello", "model": "mock-fast", "conversation_id": "panel-1"},
            headers=AUTH,
        )
        assert status == 200
        assert body["conversation_id"] == "panel-1"
        assert body["model"] == "mock-fast"

    def test_system_hint_is_accepted(self, server: ApiServer) -> None:
        status, _body = _req(
            server,
            "POST",
            "/v1/chat",
            {"message": "hi", "system_hint": "answer briefly"},
            headers=AUTH,
        )
        assert status == 200

    def test_response_contains_no_secrets(self, server: ApiServer) -> None:
        status, body = _req(server, "POST", "/v1/chat", {"message": "hi"}, headers=AUTH)
        assert status == 200
        dumped = json.dumps(body)
        assert "test-token" not in dumped
        assert "test-operator-key" not in dumped

    def test_success_event_recorded_without_message_content(self, server: ApiServer) -> None:
        status, _body = _req(
            server,
            "POST",
            "/v1/chat",
            {"message": "سلام", "conversation_id": "panel-events"},
            headers=AUTH,
        )
        assert status == 200
        status, body = _req(server, "GET", "/v1/events?aggregate_type=chat&limit=10", headers=AUTH)
        assert status == 200
        events = body["events"]
        assert events, "expected a chat event in the ops log"
        assert events[-1]["type"] == "model.response_received"
        assert "سلام" not in json.dumps(events)


class TestChatScopedTokens:
    def _agent_token(self, server: ApiServer, scopes: tuple[str, ...]) -> str:
        status, body = _req(server, "POST", "/v1/agents", {"name": "chat-agent"}, headers=OPERATOR)
        assert status == 201, body
        agent_id = body["agent"]["id"]
        status, body = _req(
            server,
            "POST",
            "/v1/tokens",
            {"agent_id": agent_id, "scopes": list(scopes), "ttl_seconds": 600},
            headers=OPERATOR,
        )
        assert status == 201, body
        return str(body["token"])

    def test_scoped_token_without_chat_scope_is_403(self, server: ApiServer) -> None:
        token = self._agent_token(server, ("agents:read",))
        status, body = _req(
            server,
            "POST",
            "/v1/chat",
            {"message": "hi"},
            headers={"authorization": f"Bearer {token}"},
        )
        assert status == 403
        assert body["error"]["details"]["required_scope"] == "chat:write"

    def test_scoped_token_with_chat_scope_succeeds(self, server: ApiServer) -> None:
        token = self._agent_token(server, ("chat:write",))
        status, _body = _req(
            server,
            "POST",
            "/v1/chat",
            {"message": "hi"},
            headers={"authorization": f"Bearer {token}"},
        )
        assert status == 200


class TestChatProviderErrors:
    def test_rate_limit_maps_to_429_redacted(self, tmp_path: Path) -> None:
        provider = MockProvider(
            script=[
                ProviderRateLimitError(
                    "slow down SECRET-DETAIL", provider="mock", retry_after_seconds=7
                )
            ]
            * 10
        )
        container, api_server = _custom_server(
            tmp_path,
            provider,
            ProviderConfig(name="mock", kind="mock", default_model="mock-fast"),
            default_provider="mock",
            default_model="mock-fast",
        )
        try:
            status, body = _req(api_server, "POST", "/v1/chat", {"message": "سلام"}, headers=AUTH)
            assert status == 429
            assert body["error"]["code"] == "provider_rate_limited"
            assert body["error"]["details"]["retry_after_seconds"] == 7
            assert "SECRET-DETAIL" not in json.dumps(body)
        finally:
            api_server.close()
            container.close()

    def test_unavailable_maps_to_503_redacted(self, tmp_path: Path) -> None:
        provider = MockProvider(
            script=[ProviderUnavailableError("down SECRET-DETAIL", provider="mock")] * 10
        )
        container, api_server = _custom_server(
            tmp_path,
            provider,
            ProviderConfig(name="mock", kind="mock", default_model="mock-fast"),
            default_provider="mock",
            default_model="mock-fast",
        )
        try:
            status, body = _req(api_server, "POST", "/v1/chat", {"message": "hi"}, headers=AUTH)
            assert status == 503
            assert body["error"]["code"] == "provider_unavailable"
            assert "SECRET-DETAIL" not in json.dumps(body)
        finally:
            api_server.close()
            container.close()

    def test_missing_credentials_from_provider_maps_to_400(self, tmp_path: Path) -> None:
        provider = MockProvider(
            script=[
                ProviderAuthenticationError(
                    "no key configured", provider="mock", cause="missing_credentials"
                )
            ]
            * 3
        )
        container, api_server = _custom_server(
            tmp_path,
            provider,
            ProviderConfig(name="mock", kind="mock", default_model="mock-fast"),
            default_provider="mock",
            default_model="mock-fast",
        )
        try:
            status, body = _req(api_server, "POST", "/v1/chat", {"message": "hi"}, headers=AUTH)
            assert status == 400
            assert body["error"]["code"] == "provider_not_configured"
        finally:
            api_server.close()
            container.close()

    def test_gemini_without_server_key_is_400_and_never_called(self, tmp_path: Path) -> None:
        provider = MockProvider(name="gemini", models=DEFAULT_GEMINI_MODELS)
        config = ProviderConfig(
            name="gemini",
            kind="gemini",
            base_url="https://generativelanguage.googleapis.com",
            default_model="gemini-3.5-flash-lite",
        )
        container, api_server = _custom_server(
            tmp_path,
            provider,
            config,
            default_provider="gemini",
            default_model="gemini-3.5-flash-lite",
        )
        try:
            for payload in (
                {"message": "سلام"},
                {"message": "سلام", "model": "gemini-3.5-flash-lite"},
            ):
                status, body = _req(api_server, "POST", "/v1/chat", payload, headers=AUTH)
                assert status == 400
                assert body["error"]["code"] == "provider_not_configured"
                assert body["error"]["details"]["reason"] == "provider_credentials_missing"
            assert provider.calls == []
        finally:
            api_server.close()
            container.close()

    def test_gemini_default_model_is_persona_chat_policy(self, tmp_path: Path) -> None:
        secret = "dummy-server-key-for-test"
        provider = MockProvider(name="gemini", models=DEFAULT_GEMINI_MODELS)
        config = ProviderConfig(
            name="gemini",
            kind="gemini",
            base_url="https://generativelanguage.googleapis.com",
            default_model="gemini-4-hydrogen",
            api_key=secret,
            skip_key_validation=True,
        )
        container, api_server = _custom_server(
            tmp_path,
            provider,
            config,
            default_provider="gemini",
            default_model="gemini-4-hydrogen",
        )
        try:
            status, body = _req(api_server, "POST", "/v1/chat", {"message": "سلام"}, headers=AUTH)
            assert status == 200
            assert body["model"] == "gemini-3.5-flash-lite"
            assert body["provider"] == "gemini"
            assert secret not in json.dumps(body)
        finally:
            api_server.close()
            container.close()
