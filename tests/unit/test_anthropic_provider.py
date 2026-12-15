"""Anthropic provider tests with mocked HTTP responses (no network, no credentials).

A deterministic fake transport stands in for the real HTTP layer so request
shape, response normalization, streaming SSE parsing and error mapping are all
verified offline.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest

from agent_core.errors import (
    ProviderAuthenticationError,
    ProviderError,
    ProviderInvalidRequestError,
    ProviderInvalidResponseError,
    ProviderRateLimitError,
    ProviderStreamError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from agent_core.providers.anthropic import (
    ANTHROPIC_VERSION,
    DEFAULT_ANTHROPIC_MODELS,
    AnthropicProvider,
)
from agent_core.providers.base import (
    ModelMessage,
    ModelProvider,
    ModelRequest,
    ModelRequirements,
    ToolCallProposal,
    ToolDefinition,
)
from agent_core.providers.http import HttpResponse


@dataclass
class FakeTransport:
    """Deterministic HttpTransport double; records every request."""

    responses: list[HttpResponse] = field(default_factory=list)
    sse_lines: list[str] = field(default_factory=list)
    stream_status: int = 200
    stream_error_body: bytes = b""
    raise_on_request: BaseException | None = None
    raise_on_stream: BaseException | None = None
    requests: list[dict[str, Any]] = field(default_factory=list)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout_seconds: float = 30.0,
    ) -> HttpResponse:
        self.requests.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": json.loads(body.decode()) if body else None,
                "timeout": timeout_seconds,
            }
        )
        if self.raise_on_request is not None:
            raise self.raise_on_request
        if not self.responses:
            raise AssertionError("no scripted response for request")
        return self.responses.pop(0)

    def stream_lines(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout_seconds: float = 30.0,
    ) -> Any:
        self.requests.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": json.loads(body.decode()) if body else None,
                "timeout": timeout_seconds,
                "stream": True,
            }
        )
        if self.raise_on_stream is not None:
            raise self.raise_on_stream
        return _FakeStream(
            lines=list(self.sse_lines),
            status=self.stream_status,
            error_body=self.stream_error_body,
        )


class _FakeStream:
    def __init__(self, *, lines: list[str], status: int, error_body: bytes) -> None:
        self._lines = lines
        self._status = status
        self._error_body = error_body

    def __enter__(self) -> _FakeStream:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def close(self) -> None:
        return None

    def status(self) -> int:
        return self._status

    def body(self) -> bytes:
        return self._error_body

    def __iter__(self) -> Iterator[str]:
        return iter(self._lines)


def _ok_response(
    *,
    content: list[dict[str, Any]] | None = None,
    stop_reason: str = "end_turn",
    usage: dict[str, Any] | None = None,
    request_id: str = "msg_01",
) -> HttpResponse:
    payload = {
        "id": request_id,
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": content if content is not None else [{"type": "text", "text": "Hello!"}],
        "stop_reason": stop_reason,
        "usage": usage or {"input_tokens": 12, "output_tokens": 5},
    }
    return HttpResponse(status=200, body=json.dumps(payload).encode())


def _error_response(status: int, error_type: str, message: str, headers: dict | None = None):
    payload = {"type": "error", "error": {"type": error_type, "message": message}}
    return HttpResponse(status=status, headers=headers or {}, body=json.dumps(payload).encode())


def _request(**overrides: Any) -> ModelRequest:
    values: dict[str, Any] = {
        "request_id": "req_1",
        "messages": (ModelMessage(role="user", content="Hi"),),
        "model": "claude-sonnet-5-5",
    }
    values.update(overrides)
    return ModelRequest(**values)


def _provider(transport: FakeTransport, **overrides: Any) -> AnthropicProvider:
    values: dict[str, Any] = {
        "api_key": "test-key-not-real",
        "transport": transport,
    }
    values.update(overrides)
    return AnthropicProvider(**values)


class TestAnthropicProviderContract:
    def test_satisfies_model_provider_protocol(self) -> None:
        provider = _provider(FakeTransport())
        assert isinstance(provider, ModelProvider)
        assert provider.name == "anthropic"
        assert [m.name for m in provider.models()] == [m.name for m in DEFAULT_ANTHROPIC_MODELS]
        assert provider.capabilities("claude-sonnet-5-5") is not None
        assert provider.capabilities("unknown") is None

    def test_request_shape_and_headers(self) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        provider = _provider(transport)
        response = provider.generate(
            _request(
                system="Be concise.",
                temperature=0.2,
                max_output_tokens=256,
                tools=(
                    ToolDefinition(
                        name="echo",
                        description="Echo",
                        input_schema={"type": "object", "properties": {}},
                    ),
                ),
            )
        )
        sent = transport.requests[0]
        assert sent["url"] == "https://api.anthropic.com/v1/messages"
        assert sent["headers"]["x-api-key"] == "test-key-not-real"
        assert sent["headers"]["anthropic-version"] == ANTHROPIC_VERSION
        assert sent["body"]["model"] == "claude-sonnet-5-5"
        assert sent["body"]["max_tokens"] == 256
        assert sent["body"]["system"] == "Be concise."
        assert sent["body"]["temperature"] == 0.2
        assert sent["body"]["tools"][0]["name"] == "echo"
        assert sent["body"]["messages"][0]["role"] == "user"
        assert sent["body"]["stream"] is False
        assert response.content == "Hello!"
        assert response.provider_request_id == "msg_01"

    def test_response_normalization_text_usage_and_stop_reason(self) -> None:
        transport = FakeTransport(
            responses=[
                _ok_response(
                    content=[
                        {"type": "text", "text": "Part one. "},
                        {"type": "text", "text": "Part two."},
                    ],
                    usage={"input_tokens": 20, "output_tokens": 8},
                    stop_reason="max_tokens",
                )
            ]
        )
        response = _provider(transport).generate(_request())
        assert response.content == "Part one. Part two."
        assert response.usage.input_tokens == 20
        assert response.usage.output_tokens == 8
        assert response.finish_reason == "length"
        assert response.request_id == "req_1"
        assert response.provider == "anthropic"
        assert response.model == "claude-sonnet-5-5"

    def test_tool_use_blocks_become_structured_proposals(self) -> None:
        transport = FakeTransport(
            responses=[
                _ok_response(
                    content=[
                        {"type": "text", "text": "Let me check."},
                        {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "echo",
                            "input": {"message": "hi"},
                        },
                    ],
                    stop_reason="tool_use",
                )
            ]
        )
        response = _provider(transport).generate(_request())
        assert response.finish_reason == "tool_calls"
        assert response.content == "Let me check."
        assert response.tool_call_proposals == (
            ToolCallProposal(id="toolu_1", tool_name="echo", arguments={"message": "hi"}),
        )

    def test_multi_turn_messages_and_tool_calls_round_trip(self) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        provider = _provider(transport)
        provider.generate(
            ModelRequest(
                request_id="r",
                messages=(
                    ModelMessage(role="user", content="first"),
                    ModelMessage(
                        role="assistant",
                        content="calling",
                        tool_calls=(
                            ToolCallProposal(id="t1", tool_name="echo", arguments={"a": 1}),
                        ),
                    ),
                    ModelMessage(role="tool", content='{"ok":true}', tool_call_id="t1"),
                ),
                model="claude-sonnet-5-5",
            )
        )
        messages = transport.requests[0]["body"]["messages"]
        assert messages[0]["role"] == "user"
        assert messages[1]["role"] == "assistant"
        block_types = [b["type"] for b in messages[1]["content"]]
        assert block_types == ["text", "tool_use"]
        assert messages[2]["role"] == "user"
        assert messages[2]["content"][0]["type"] == "tool_result"
        assert messages[2]["content"][0]["tool_use_id"] == "t1"

    def test_default_model_used_when_request_omits_model(self) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        _provider(transport).generate(
            ModelRequest(
                request_id="r",
                messages=(ModelMessage(role="user", content="hi"),),
                model=None,
            )
        )
        assert transport.requests[0]["body"]["model"] == "claude-sonnet-5-5"

    def test_request_timeout_override_is_used(self) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        _provider(transport, timeout_seconds=10.0).generate(_request(timeout_seconds=3.5))
        assert transport.requests[0]["timeout"] == 3.5

    def test_streaming_request_sets_stream_true(self) -> None:
        transport = FakeTransport(sse_lines=[])
        provider = _provider(transport)
        list(provider.stream(_request()))
        assert transport.requests[0]["body"]["stream"] is True
        assert transport.requests[0]["headers"]["accept"] == "text/event-stream"


class TestAnthropicErrorNormalization:
    def test_missing_api_key_raises_authentication_error(self) -> None:
        provider = AnthropicProvider(api_key=None, transport=FakeTransport())
        with pytest.raises(ProviderAuthenticationError) as info:
            provider.generate(_request())
        assert info.value.details["classification"] == "authentication"

    @pytest.mark.parametrize(
        ("status", "error_type", "expected", "classification"),
        [
            (401, "authentication_error", ProviderAuthenticationError, "authentication"),
            (403, "permission_error", ProviderAuthenticationError, "authentication"),
            (429, "rate_limit_error", ProviderRateLimitError, "rate_limit"),
            (500, "api_error", ProviderUnavailableError, "unavailable"),
            (529, "overloaded_error", ProviderUnavailableError, "unavailable"),
            (408, "timeout_error", ProviderTimeoutError, "timeout"),
            (400, "invalid_request_error", ProviderInvalidRequestError, "invalid_request"),
            (404, "not_found_error", ProviderInvalidRequestError, "invalid_request"),
        ],
    )
    def test_http_status_maps_to_normalized_error(
        self, status: int, error_type: str, expected: type, classification: str
    ) -> None:
        transport = FakeTransport(
            responses=[_error_response(status, error_type, "upstream explanation")]
        )
        with pytest.raises(expected) as info:
            _provider(transport).generate(_request())
        normalized = info.value
        assert isinstance(normalized, ProviderError)
        assert normalized.details["classification"] == classification
        assert normalized.details["upstream_status"] == status
        assert normalized.details["upstream_code"] == error_type
        assert "upstream explanation" in normalized.details["cause"]
        assert "test-key-not-real" not in json.dumps(normalized.to_dict())

    def test_rate_limit_propagates_retry_after(self) -> None:
        transport = FakeTransport(
            responses=[
                _error_response(
                    429, "rate_limit_error", "slow down", headers={"retry-after": "2.5"}
                )
            ]
        )
        with pytest.raises(ProviderRateLimitError) as info:
            _provider(transport).generate(_request())
        assert info.value.retry_after_seconds == 2.5
        assert info.value.retryable is True

    def test_invalid_json_response_is_invalid_response_error(self) -> None:
        transport = FakeTransport(responses=[HttpResponse(status=200, body=b"not json")])
        with pytest.raises(ProviderInvalidResponseError):
            _provider(transport).generate(_request())

    def test_response_missing_content_array_is_invalid_response_error(self) -> None:
        transport = FakeTransport(
            responses=[HttpResponse(status=200, body=json.dumps({"id": "x"}).encode())]
        )
        with pytest.raises(ProviderInvalidResponseError):
            _provider(transport).generate(_request())

    def test_transport_timeout_is_normalized_and_keeps_provider(self) -> None:
        transport = FakeTransport(raise_on_request=ProviderTimeoutError("timed out"))
        with pytest.raises(ProviderTimeoutError) as info:
            _provider(transport).generate(_request())
        assert info.value.details["provider"] == "anthropic"

    def test_transport_unavailable_is_normalized(self) -> None:
        transport = FakeTransport(raise_on_request=ProviderUnavailableError("unreachable"))
        with pytest.raises(ProviderUnavailableError) as info:
            _provider(transport).generate(_request())
        assert info.value.details["provider"] == "anthropic"

    def test_error_body_not_json_still_normalizes(self) -> None:
        transport = FakeTransport(
            responses=[HttpResponse(status=502, body=b"<html>bad gateway</html>")]
        )
        with pytest.raises(ProviderUnavailableError) as info:
            _provider(transport).generate(_request())
        assert info.value.details["upstream_status"] == 502

    def test_api_key_never_appears_in_error_payload(self) -> None:
        transport = FakeTransport(
            responses=[_error_response(401, "authentication_error", "invalid x-api-key")]
        )
        with pytest.raises(ProviderAuthenticationError) as info:
            _provider(transport).generate(_request())
        serialized = json.dumps(info.value.to_dict())
        assert "test-key-not-real" not in serialized


class TestAnthropicStreaming:
    def _sse(self, events: list[dict[str, Any]]) -> list[str]:
        return [f"data: {json.dumps(event)}\n" for event in events] + ["data: [DONE]\n"]

    def test_stream_assembles_text_deltas_and_final_response(self) -> None:
        events = [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_stream_1",
                    "usage": {"input_tokens": 15, "output_tokens": 1},
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Hel"},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "lo"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 7},
            },
            {"type": "message_stop"},
        ]
        transport = FakeTransport(sse_lines=self._sse(events))
        provider = _provider(transport)
        chunks = list(provider.stream(_request()))
        deltas = "".join(c.delta for c in chunks if not c.done)
        assert deltas == "Hello"
        final = chunks[-1].response
        assert final is not None
        assert final.content == "Hello"
        assert final.streamed is True
        assert final.usage.input_tokens == 15
        assert final.usage.output_tokens == 7
        assert final.provider_request_id == "msg_stream_1"
        assert final.finish_reason == "stop"

    def test_stream_assembles_tool_use_input_json(self) -> None:
        events = [
            {"type": "message_start", "message": {"id": "msg_t", "usage": {"input_tokens": 5}}},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": "call_a", "name": "echo", "input": {}},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": '{"message":'},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": ' "hi"}'},
            },
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 3},
            },
            {"type": "message_stop"},
        ]
        transport = FakeTransport(sse_lines=self._sse(events))
        final = list(_provider(transport).stream(_request()))[-1].response
        assert final is not None
        assert final.finish_reason == "tool_calls"
        assert final.tool_call_proposals == (
            ToolCallProposal(id="call_a", tool_name="echo", arguments={"message": "hi"}),
        )

    def test_stream_http_error_before_output_raises_normalized_error(self) -> None:
        transport = FakeTransport(
            stream_status=401,
            stream_error_body=json.dumps(
                {"type": "error", "error": {"type": "authentication_error", "message": "bad key"}}
            ).encode(),
        )
        with pytest.raises(ProviderAuthenticationError):
            list(_provider(transport).stream(_request()))

    def test_stream_error_event_before_output_is_stream_error(self) -> None:
        events = [
            {"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 1}}},
            {"type": "error", "error": {"type": "overloaded_error", "message": "overloaded"}},
        ]
        transport = FakeTransport(sse_lines=self._sse(events))
        with pytest.raises((ProviderUnavailableError, ProviderStreamError)):
            list(_provider(transport).stream(_request()))

    def test_partial_stream_then_error_does_not_hide_partial_output(self) -> None:
        events = [
            {"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 1}}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Hi"},
            },
            {"type": "error", "error": {"type": "api_error", "message": "boom"}},
        ]
        transport = FakeTransport(sse_lines=self._sse(events))
        provider = _provider(transport)
        yielded: list[str] = []
        with pytest.raises((ProviderUnavailableError, ProviderStreamError)):
            for chunk in provider.stream(_request()):
                if not chunk.done:
                    yielded.append(chunk.delta)
        assert "".join(yielded) == "Hi"

    def test_invalid_tool_json_in_stream_is_invalid_response(self) -> None:
        events = [
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": "c", "name": "echo", "input": {}},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": "{not json"},
            },
        ]
        transport = FakeTransport(sse_lines=self._sse(events))
        with pytest.raises(ProviderInvalidResponseError):
            list(_provider(transport).stream(_request()))

    def test_streaming_capability_advertised(self) -> None:
        caps = _provider(FakeTransport()).capabilities("claude-sonnet-5-5")
        assert caps is not None
        assert caps.supports(ModelRequirements(streaming=True, tool_calls=True)) is True
