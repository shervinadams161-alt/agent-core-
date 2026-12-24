"""Gemini provider tests with mocked HTTP responses (no network, no credentials).

A deterministic fake transport stands in for the real HTTP layer so request
shape, response normalization, streaming SSE parsing, error mapping and model
discovery are all verified offline.  This is Group 1 (standard CI) coverage;
the opt-in real-API suite lives in ``tests/integration/real_gemini``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest

from agent_core.errors import (
    ConfigError,
    ProviderAuthenticationError,
    ProviderError,
    ProviderInvalidRequestError,
    ProviderInvalidResponseError,
    ProviderRateLimitError,
    ProviderStreamError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from agent_core.observability.logging import JsonLogger, LogLevel
from agent_core.providers.base import (
    ModelMessage,
    ModelProvider,
    ModelRequest,
    ModelRequirements,
    ToolCallProposal,
    ToolDefinition,
)
from agent_core.providers.gemini import (
    API_VERSION,
    DEFAULT_BASE_URL,
    DEFAULT_GEMINI_MODELS,
    GeminiProvider,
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
    parts: list[dict[str, Any]] | None = None,
    finish_reason: str | None = "STOP",
    usage: dict[str, Any] | None = None,
    response_id: str = "resp_01",
    model_version: str = "gemini-4-hydrogen",
) -> HttpResponse:
    candidate: dict[str, Any] = {
        "index": 0,
        "content": {
            "role": "model",
            "parts": parts if parts is not None else [{"text": "Hello!"}],
        },
    }
    if finish_reason is not None:
        candidate["finishReason"] = finish_reason
    payload: dict[str, Any] = {
        "candidates": [candidate],
        "usageMetadata": usage
        or {
            "promptTokenCount": 12,
            "candidatesTokenCount": 5,
            "totalTokenCount": 17,
        },
        "modelVersion": model_version,
        "responseId": response_id,
    }
    return HttpResponse(status=200, body=json.dumps(payload).encode())


def _error_response(
    status: int,
    status_code: str,
    message: str,
    headers: dict[str, str] | None = None,
) -> HttpResponse:
    payload = {"error": {"code": status, "message": message, "status": status_code}}
    return HttpResponse(status=status, headers=headers or {}, body=json.dumps(payload).encode())


def _request(**overrides: Any) -> ModelRequest:
    values: dict[str, Any] = {
        "request_id": "req_1",
        "messages": (ModelMessage(role="user", content="Hi"),),
        "model": "gemini-4-hydrogen",
    }
    values.update(overrides)
    return ModelRequest(**values)


def _provider(transport: FakeTransport, **overrides: Any) -> GeminiProvider:
    values: dict[str, Any] = {
        "api_key": "test-key-not-real",
        "transport": transport,
    }
    values.update(overrides)
    return GeminiProvider(**values)


class TestGeminiProviderContract:
    def test_satisfies_model_provider_protocol(self) -> None:
        provider = _provider(FakeTransport())
        assert isinstance(provider, ModelProvider)
        assert provider.name == "gemini"
        assert [m.name for m in provider.models()] == [m.name for m in DEFAULT_GEMINI_MODELS]
        assert provider.capabilities("gemini-4-hydrogen") is not None
        assert provider.capabilities("gemini-helium") is not None
        assert provider.capabilities("unknown") is None

    def test_default_catalogue_is_configurable(self) -> None:
        from agent_core.providers.base import ModelCapabilities, ModelSpec

        custom = (
            ModelSpec(
                name="configured-model",
                description="configured",
                capabilities=ModelCapabilities(
                    max_context_tokens=8000, max_output_tokens=1024, streaming=True
                ),
            ),
        )
        provider = GeminiProvider(api_key="k", transport=FakeTransport(), models=custom)
        assert [m.name for m in provider.models()] == ["configured-model"]
        assert provider.capabilities("gemini-4-hydrogen") is None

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
                        input_schema={
                            "type": "object",
                            "properties": {"message": {"type": "string"}},
                            "required": ["message"],
                            "additionalProperties": False,
                        },
                    ),
                ),
            )
        )
        sent = transport.requests[0]
        assert sent["method"] == "POST"
        assert sent["url"] == (
            f"{DEFAULT_BASE_URL}/{API_VERSION}/models/gemini-4-hydrogen:generateContent"
        )
        assert "?key=" not in sent["url"]
        assert sent["headers"]["x-goog-api-key"] == "test-key-not-real"
        assert sent["headers"]["content-type"] == "application/json"
        body = sent["body"]
        assert body["contents"] == [{"role": "user", "parts": [{"text": "Hi"}]}]
        assert body["systemInstruction"] == {"parts": [{"text": "Be concise."}]}
        assert body["generationConfig"]["maxOutputTokens"] == 256
        assert body["generationConfig"]["temperature"] == 0.2
        declaration = body["tools"][0]["functionDeclarations"][0]
        assert declaration["name"] == "echo"
        assert declaration["description"] == "Echo"
        # parametersJsonSchema accepts standard JSON Schema, so
        # additionalProperties survives untouched instead of 400-ing.
        assert declaration["parametersJsonSchema"]["additionalProperties"] is False
        assert declaration["parametersJsonSchema"]["required"] == ["message"]
        assert response.content == "Hello!"
        assert response.provider_request_id == "resp_01"

    def test_response_normalization_text_usage_and_finish_reason(self) -> None:
        transport = FakeTransport(
            responses=[
                _ok_response(
                    parts=[{"text": "Part one. "}, {"text": "Part two."}],
                    usage={
                        "promptTokenCount": 20,
                        "candidatesTokenCount": 8,
                        "thoughtsTokenCount": 4,
                        "totalTokenCount": 32,
                    },
                    finish_reason="MAX_TOKENS",
                )
            ]
        )
        response = _provider(transport).generate(_request())
        assert response.content == "Part one. Part two."
        assert response.usage.input_tokens == 20
        # thoughts tokens are billed as output and folded into output_tokens
        assert response.usage.output_tokens == 12
        assert response.usage.total_tokens == 32
        assert response.usage.estimated_cost_usd is None
        assert response.finish_reason == "length"
        assert response.request_id == "req_1"
        assert response.provider == "gemini"
        assert response.model == "gemini-4-hydrogen"
        assert response.metadata["model_version"] == "gemini-4-hydrogen"

    @pytest.mark.parametrize(
        ("reason", "expected"),
        [
            ("STOP", "stop"),
            ("MAX_TOKENS", "length"),
            ("SAFETY", "content_filter"),
            ("RECITATION", "content_filter"),
            ("PROHIBITED_CONTENT", "content_filter"),
            ("OTHER", "stop"),
        ],
    )
    def test_finish_reason_mapping(self, reason: str, expected: str) -> None:
        transport = FakeTransport(responses=[_ok_response(finish_reason=reason)])
        assert _provider(transport).generate(_request()).finish_reason == expected

    def test_thought_parts_are_not_visible_content(self) -> None:
        transport = FakeTransport(
            responses=[
                _ok_response(
                    parts=[
                        {"text": "thinking...", "thought": True},
                        {"text": "Answer"},
                    ]
                )
            ]
        )
        assert _provider(transport).generate(_request()).content == "Answer"

    def test_function_call_parts_become_structured_proposals(self) -> None:
        transport = FakeTransport(
            responses=[
                _ok_response(
                    parts=[
                        {"text": "Let me check."},
                        {
                            "functionCall": {
                                "name": "echo",
                                "args": {"message": "hi"},
                            }
                        },
                    ],
                    finish_reason="STOP",
                )
            ]
        )
        response = _provider(transport).generate(_request())
        assert response.finish_reason == "tool_calls"
        assert response.content == "Let me check."
        assert response.tool_call_proposals == (
            ToolCallProposal(id="call_0", tool_name="echo", arguments={"message": "hi"}),
        )

    def test_function_call_id_is_preserved(self) -> None:
        transport = FakeTransport(
            responses=[
                _ok_response(
                    parts=[{"functionCall": {"id": "fc_1", "name": "echo", "args": {}}}],
                )
            ]
        )
        response = _provider(transport).generate(_request())
        assert response.tool_call_proposals[0].id == "fc_1"

    def test_multi_turn_messages_and_tool_calls_round_trip(self) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        _provider(transport).generate(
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
                    ModelMessage(role="tool", content='{"ok":true,"output":{"m":"hi"}}'),
                    ModelMessage(role="user", content="thanks"),
                ),
                model="gemini-4-hydrogen",
            )
        )
        contents = transport.requests[0]["body"]["contents"]
        assert contents[0] == {"role": "user", "parts": [{"text": "first"}]}
        assert contents[1]["role"] == "model"
        assert contents[1]["parts"] == [
            {"text": "calling"},
            {"functionCall": {"name": "echo", "args": {"a": 1}}},
        ]
        assert contents[2]["role"] == "user"
        response_part = contents[2]["parts"][0]["functionResponse"]
        assert response_part["name"] == "echo"
        assert response_part["response"] == {"ok": True, "output": {"m": "hi"}}
        assert contents[3] == {"role": "user", "parts": [{"text": "thanks"}]}

    def test_parallel_tool_responses_merge_into_one_user_turn(self) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        _provider(transport).generate(
            ModelRequest(
                request_id="r",
                messages=(
                    ModelMessage(role="user", content="go"),
                    ModelMessage(
                        role="assistant",
                        content="",
                        tool_calls=(
                            ToolCallProposal(id="a", tool_name="echo", arguments={"n": 1}),
                            ToolCallProposal(id="b", tool_name="time.now", arguments={}),
                        ),
                    ),
                    ModelMessage(role="tool", content='{"ok":true}', tool_call_id="a"),
                    ModelMessage(role="tool", content='{"ok":true}', tool_call_id="b"),
                ),
                model="gemini-4-hydrogen",
            )
        )
        contents = transport.requests[0]["body"]["contents"]
        assert len(contents) == 3
        assert contents[2]["role"] == "user"
        names = [p["functionResponse"]["name"] for p in contents[2]["parts"]]
        assert names == ["echo", "time.now"]

    def test_tool_message_with_non_json_content_is_wrapped(self) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        _provider(transport).generate(
            ModelRequest(
                request_id="r",
                messages=(
                    ModelMessage(role="user", content="go"),
                    ModelMessage(role="tool", content="plain text result"),
                ),
                model="gemini-4-hydrogen",
            )
        )
        response_part = transport.requests[0]["body"]["contents"][1]["parts"][0]
        assert response_part["functionResponse"]["response"] == {"output": "plain text result"}

    def test_default_model_used_when_request_omits_model(self) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        _provider(transport).generate(
            ModelRequest(
                request_id="r",
                messages=(ModelMessage(role="user", content="hi"),),
                model=None,
            )
        )
        assert ":generateContent" in transport.requests[0]["url"]
        assert DEFAULT_GEMINI_MODELS[0].name in transport.requests[0]["url"]

    def test_models_resource_prefix_is_stripped(self) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        _provider(transport).generate(_request(model="models/gemini-4-carbon"))
        assert (
            f"{DEFAULT_BASE_URL}/{API_VERSION}/models/gemini-4-carbon:generateContent"
            == transport.requests[0]["url"]
        )

    @pytest.mark.parametrize("bad_model", ["bad/model", "../etc", "gemini model", "a?b", "x" * 200])
    def test_invalid_model_identifier_is_rejected_without_a_request(self, bad_model: str) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        with pytest.raises(ProviderInvalidRequestError) as info:
            _provider(transport).generate(_request(model=bad_model))
        assert info.value.details["cause"] == "invalid_model_name"
        assert transport.requests == []

    def test_empty_model_string_falls_back_to_default_like_anthropic(self) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        _provider(transport).generate(_request(model=""))
        assert "/models/gemini-4-hydrogen:generateContent" in transport.requests[0]["url"]

    def test_default_model_can_come_from_configured_catalogue(self) -> None:
        from agent_core.providers.base import ModelCapabilities, ModelSpec

        custom = (
            ModelSpec(
                name="custom-gemini",
                description="configured",
                capabilities=ModelCapabilities(max_context_tokens=8000, max_output_tokens=1024),
            ),
        )
        transport = FakeTransport(responses=[_ok_response()])
        GeminiProvider(api_key="k", transport=transport, models=custom).generate(
            ModelRequest(
                request_id="r",
                messages=(ModelMessage(role="user", content="hi"),),
                model=None,
            )
        )
        assert "/models/custom-gemini:generateContent" in transport.requests[0]["url"]

    def test_no_default_model_and_no_request_model_is_invalid_request(self) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        provider = GeminiProvider(api_key="k", transport=transport, models=())
        with pytest.raises(ProviderInvalidRequestError) as info:
            provider.generate(
                ModelRequest(
                    request_id="r",
                    messages=(ModelMessage(role="user", content="hi"),),
                    model=None,
                )
            )
        assert info.value.details["cause"] == "missing_model"
        assert transport.requests == []

    def test_structured_output_uses_response_json_schema(self) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        schema = {
            "type": "object",
            "properties": {"answer": {"type": "string"}},
            "required": ["answer"],
        }
        _provider(transport).generate(_request(response_format={"json_schema": schema}))
        generation = transport.requests[0]["body"]["generationConfig"]
        assert generation["responseMimeType"] == "application/json"
        assert generation["responseJsonSchema"] == schema

    def test_thinking_level_is_sent_when_configured(self) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        _provider(transport, thinking_level="LOW").generate(_request())
        generation = transport.requests[0]["body"]["generationConfig"]
        assert generation["thinkingConfig"] == {"thinkingLevel": "low"}

    def test_invalid_thinking_level_is_rejected(self) -> None:
        with pytest.raises(ConfigError):
            GeminiProvider(api_key="k", transport=FakeTransport(), thinking_level="extreme")

    def test_request_timeout_override_is_used(self) -> None:
        transport = FakeTransport(responses=[_ok_response()])
        _provider(transport, timeout_seconds=10.0).generate(_request(timeout_seconds=3.5))
        assert transport.requests[0]["timeout"] == 3.5

    def test_streaming_request_uses_sse_endpoint(self) -> None:
        transport = FakeTransport(sse_lines=[])
        list(_provider(transport).stream(_request()))
        sent = transport.requests[0]
        assert sent["url"] == (
            f"{DEFAULT_BASE_URL}/{API_VERSION}/models/gemini-4-hydrogen"
            ":streamGenerateContent?alt=sse"
        )
        assert "?key=" not in sent["url"]
        assert sent["headers"]["accept"] == "text/event-stream"
        assert "stream" not in sent["body"]

    def test_logger_emits_request_metadata_without_content_or_key(self) -> None:
        import io

        stream = io.StringIO()
        logger = JsonLogger("test", level=LogLevel.DEBUG, stream=stream)
        transport = FakeTransport(responses=[_ok_response()])
        provider = _provider(transport, logger=logger)
        provider.generate(
            _request(
                messages=(ModelMessage(role="user", content="PROMPT-MARKER-XYZ"),),
                system="SYSTEM-MARKER-XYZ",
            )
        )
        output = stream.getvalue()
        records = [json.loads(line) for line in output.splitlines()]
        request_records = [r for r in records if r["message"] == "provider.request"]
        assert len(request_records) == 1
        record = request_records[0]
        assert record["fields"]["provider"] == "gemini"
        assert record["fields"]["request_id"] == "req_1"
        assert record["fields"]["model"] == "gemini-4-hydrogen"
        assert record["fields"]["max_output_tokens"] == 1024
        assert record["fields"]["stream"] is False
        assert "PROMPT-MARKER-XYZ" not in output
        assert "SYSTEM-MARKER-XYZ" not in output
        assert "test-key-not-real" not in output


class TestGeminiErrorNormalization:
    def test_missing_api_key_raises_authentication_error(self) -> None:
        provider = GeminiProvider(api_key=None, transport=FakeTransport())
        with pytest.raises(ProviderAuthenticationError) as info:
            provider.generate(_request())
        assert info.value.details["classification"] == "authentication"
        assert info.value.details["cause"] == "missing_credentials"

    @pytest.mark.parametrize(
        ("status", "google_status", "expected", "classification"),
        [
            (400, "INVALID_ARGUMENT", ProviderInvalidRequestError, "invalid_request"),
            (404, "NOT_FOUND", ProviderInvalidRequestError, "invalid_request"),
            (401, "UNAUTHENTICATED", ProviderAuthenticationError, "authentication"),
            (403, "PERMISSION_DENIED", ProviderAuthenticationError, "authentication"),
            (429, "RESOURCE_EXHAUSTED", ProviderRateLimitError, "rate_limit"),
            (500, "INTERNAL", ProviderUnavailableError, "unavailable"),
            (503, "UNAVAILABLE", ProviderUnavailableError, "unavailable"),
            (504, "DEADLINE_EXCEEDED", ProviderTimeoutError, "timeout"),
            (408, "DEADLINE_EXCEEDED", ProviderTimeoutError, "timeout"),
        ],
    )
    def test_http_status_maps_to_normalized_error(
        self,
        status: int,
        google_status: str,
        expected: type[ProviderError],
        classification: str,
    ) -> None:
        transport = FakeTransport(
            responses=[_error_response(status, google_status, "upstream explanation")]
        )
        with pytest.raises(expected) as info:
            _provider(transport).generate(_request())
        normalized = info.value
        assert isinstance(normalized, ProviderError)
        assert normalized.details["classification"] == classification
        assert normalized.details["upstream_status"] == status
        assert normalized.details["upstream_code"] == google_status
        assert "upstream explanation" in normalized.details["cause"]
        assert "test-key-not-real" not in json.dumps(normalized.to_dict())

    def test_google_status_maps_even_without_matching_http_code(self) -> None:
        transport = FakeTransport(responses=[_error_response(400, "RESOURCE_EXHAUSTED", "quota")])
        with pytest.raises(ProviderRateLimitError):
            _provider(transport).generate(_request())

    def test_invalid_key_message_on_http_400_maps_to_authentication(self) -> None:
        transport = FakeTransport(
            responses=[
                _error_response(
                    400, "INVALID_ARGUMENT", "API key not valid. Please pass a valid API key."
                )
            ]
        )
        with pytest.raises(ProviderAuthenticationError):
            _provider(transport).generate(_request())

    def test_rate_limit_propagates_retry_after(self) -> None:
        transport = FakeTransport(
            responses=[
                _error_response(
                    429,
                    "RESOURCE_EXHAUSTED",
                    "slow down",
                    headers={"retry-after": "2.5"},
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

    def test_response_missing_candidates_is_invalid_response_error(self) -> None:
        transport = FakeTransport(
            responses=[HttpResponse(status=200, body=json.dumps({"usageMetadata": {}}).encode())]
        )
        with pytest.raises(ProviderInvalidResponseError) as info:
            _provider(transport).generate(_request())
        assert info.value.details["cause"] == "missing_content"

    def test_blocked_prompt_without_candidates_is_content_filter(self) -> None:
        payload = {
            "promptFeedback": {"blockReason": "SAFETY"},
            "usageMetadata": {"promptTokenCount": 4, "totalTokenCount": 4},
        }
        transport = FakeTransport(
            responses=[HttpResponse(status=200, body=json.dumps(payload).encode())]
        )
        response = _provider(transport).generate(_request())
        assert response.finish_reason == "content_filter"
        assert response.content == ""
        assert response.usage.input_tokens == 4

    def test_empty_candidates_array_is_invalid_response(self) -> None:
        payload = {"candidates": [], "usageMetadata": {}}
        transport = FakeTransport(
            responses=[HttpResponse(status=200, body=json.dumps(payload).encode())]
        )
        with pytest.raises(ProviderInvalidResponseError) as info:
            _provider(transport).generate(_request())
        assert info.value.details["cause"] == "empty_candidates"

    def test_transport_timeout_is_normalized_and_keeps_provider(self) -> None:
        transport = FakeTransport(raise_on_request=ProviderTimeoutError("timed out"))
        with pytest.raises(ProviderTimeoutError) as info:
            _provider(transport).generate(_request())
        assert info.value.details["provider"] == "gemini"

    def test_transport_unavailable_is_normalized(self) -> None:
        transport = FakeTransport(raise_on_request=ProviderUnavailableError("unreachable"))
        with pytest.raises(ProviderUnavailableError) as info:
            _provider(transport).generate(_request())
        assert info.value.details["provider"] == "gemini"

    def test_error_body_not_json_still_normalizes(self) -> None:
        transport = FakeTransport(
            responses=[HttpResponse(status=502, body=b"<html>bad gateway</html>")]
        )
        with pytest.raises(ProviderUnavailableError) as info:
            _provider(transport).generate(_request())
        assert info.value.details["upstream_status"] == 502

    def test_api_key_never_appears_even_if_upstream_reflects_it(self) -> None:
        transport = FakeTransport(
            responses=[
                _error_response(
                    401,
                    "UNAUTHENTICATED",
                    "API key test-key-not-real is not valid for this project",
                )
            ]
        )
        with pytest.raises(ProviderAuthenticationError) as info:
            _provider(transport).generate(_request())
        serialized = json.dumps(info.value.to_dict())
        assert "test-key-not-real" not in serialized
        assert "[redacted]" in serialized


class TestGeminiStreaming:
    def _sse(self, events: list[dict[str, Any]]) -> list[str]:
        # Gemini SSE has no [DONE] sentinel; the stream ends at EOF.
        return [f"data: {json.dumps(event)}\n" for event in events]

    def test_stream_assembles_text_deltas_and_final_response(self) -> None:
        events = [
            {
                "candidates": [
                    {"content": {"role": "model", "parts": [{"text": "Hel"}]}, "index": 0}
                ],
                "modelVersion": "gemini-4-hydrogen",
                "responseId": "resp_stream_1",
            },
            {
                "candidates": [
                    {"content": {"role": "model", "parts": [{"text": "lo"}]}, "index": 0}
                ],
                "modelVersion": "gemini-4-hydrogen",
                "responseId": "resp_stream_1",
            },
            {
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": "!"}]},
                        "finishReason": "STOP",
                        "index": 0,
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 15,
                    "candidatesTokenCount": 7,
                    "thoughtsTokenCount": 3,
                    "totalTokenCount": 25,
                },
                "modelVersion": "gemini-4-hydrogen",
                "responseId": "resp_stream_1",
            },
        ]
        transport = FakeTransport(sse_lines=self._sse(events))
        chunks = list(_provider(transport).stream(_request()))
        expected_indices = [c.index for c in chunks if not c.done]
        assert expected_indices == sorted(expected_indices)
        deltas = "".join(c.delta for c in chunks if not c.done)
        assert deltas == "Hello!"
        final = chunks[-1].response
        assert final is not None
        assert final.content == "Hello!"
        assert final.streamed is True
        assert final.usage.input_tokens == 15
        assert final.usage.output_tokens == 10
        assert final.provider_request_id == "resp_stream_1"
        assert final.finish_reason == "stop"
        assert final.model == "gemini-4-hydrogen"
        assert final.metadata["model_version"] == "gemini-4-hydrogen"

    def test_stream_ignores_blank_and_comment_lines(self) -> None:
        events = [
            {"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "index": 0}]}
        ]
        lines = [": keepalive\n", "\n", *self._sse(events)]
        transport = FakeTransport(sse_lines=lines)
        final = list(_provider(transport).stream(_request()))[-1].response
        assert final is not None
        assert final.content == "ok"

    def test_stream_assembles_function_calls(self) -> None:
        events = [
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "functionCall": {
                                        "id": "fc_a",
                                        "name": "echo",
                                        "args": {"m": "hi"},
                                    }
                                }
                            ],
                        },
                        "finishReason": "STOP",
                        "index": 0,
                    }
                ]
            }
        ]
        transport = FakeTransport(sse_lines=self._sse(events))
        final = list(_provider(transport).stream(_request()))[-1].response
        assert final is not None
        assert final.finish_reason == "tool_calls"
        assert final.tool_call_proposals == (
            ToolCallProposal(id="fc_a", tool_name="echo", arguments={"m": "hi"}),
        )

    def test_stream_http_error_before_output_raises_normalized_error(self) -> None:
        transport = FakeTransport(
            stream_status=401,
            stream_error_body=json.dumps(
                {
                    "error": {
                        "code": 401,
                        "message": "API key not valid",
                        "status": "UNAUTHENTICATED",
                    }
                }
            ).encode(),
        )
        with pytest.raises(ProviderAuthenticationError):
            list(_provider(transport).stream(_request()))

    def test_stream_error_object_before_output_is_stream_error(self) -> None:
        events = [{"error": {"code": 500, "message": "boom", "status": "INTERNAL"}}]
        transport = FakeTransport(sse_lines=self._sse(events))
        with pytest.raises((ProviderUnavailableError, ProviderStreamError)):
            list(_provider(transport).stream(_request()))

    def test_partial_stream_then_error_does_not_hide_partial_output(self) -> None:
        events: list[dict[str, Any]] = [
            {"candidates": [{"content": {"role": "model", "parts": [{"text": "Hi"}]}, "index": 0}]},
            {"error": {"code": 503, "message": "unavailable", "status": "UNAVAILABLE"}},
        ]
        transport = FakeTransport(sse_lines=self._sse(events))
        provider = _provider(transport)
        yielded: list[str] = []
        with pytest.raises(ProviderStreamError) as info:
            for chunk in provider.stream(_request()):
                if not chunk.done:
                    yielded.append(chunk.delta)
        assert "".join(yielded) == "Hi"
        assert info.value.details["classification"] == "stream_interrupted"

    def test_stream_requires_api_key(self) -> None:
        provider = GeminiProvider(api_key=None, transport=FakeTransport())
        with pytest.raises(ProviderAuthenticationError):
            list(provider.stream(_request()))

    def test_streaming_capability_advertised(self) -> None:
        caps = _provider(FakeTransport()).capabilities("gemini-4-hydrogen")
        assert caps is not None
        assert caps.supports(ModelRequirements(streaming=True, tool_calls=True)) is True


class TestGeminiModelDiscovery:
    def test_available_model_names_lists_and_strips_prefix(self) -> None:
        payload = {
            "models": [
                {
                    "name": "models/gemini-4-hydrogen",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {"name": "models/gemini-3.5-flash-lite"},
                {"name": "models/gemini-4-hydrogen"},
                {"name": 123},
            ]
        }
        transport = FakeTransport(
            responses=[HttpResponse(status=200, body=json.dumps(payload).encode())]
        )
        names = _provider(transport).available_model_names()
        assert names == ("gemini-4-hydrogen", "gemini-3.5-flash-lite")
        sent = transport.requests[0]
        assert sent["method"] == "GET"
        assert sent["url"] == f"{DEFAULT_BASE_URL}/{API_VERSION}/models?pageSize=200"
        assert sent["body"] is None
        assert sent["headers"]["x-goog-api-key"] == "test-key-not-real"

    def test_available_model_names_requires_key(self) -> None:
        provider = GeminiProvider(api_key=None, transport=FakeTransport())
        with pytest.raises(ProviderAuthenticationError):
            provider.available_model_names()

    def test_available_model_names_maps_errors(self) -> None:
        transport = FakeTransport(responses=[_error_response(401, "UNAUTHENTICATED", "bad key")])
        with pytest.raises(ProviderAuthenticationError) as info:
            _provider(transport).available_model_names()
        assert info.value.details["provider"] == "gemini"

    def test_available_model_names_rejects_bad_shape(self) -> None:
        transport = FakeTransport(
            responses=[HttpResponse(status=200, body=json.dumps({"nope": True}).encode())]
        )
        with pytest.raises(ProviderInvalidResponseError):
            _provider(transport).available_model_names()
