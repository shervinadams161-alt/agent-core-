"""Anthropic Messages API provider (stdlib HTTP, no vendor SDK dependency).

Wire protocol: ``POST {base_url}/v1/messages`` with headers
``x-api-key: <key>``, ``anthropic-version: 2023-06-01`` and
``content-type: application/json``.  Streaming uses server-sent events
(``stream: true``).

The provider translates to/from the neutral contracts in
:mod:`agent_core.providers.base` and normalizes every upstream failure into a
:class:`~agent_core.errors.ProviderError` subclass carrying the upstream HTTP
status and error code — without ever exposing the API key or request headers.

The API key is read from the environment by configuration code
(``AGENT_CORE_ANTHROPIC_API_KEY`` via :func:`agent_core.providers.config.load_provider_configs`)
and passed in; it is never logged, returned, or persisted.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Any

from ..errors import (
    ProviderAuthenticationError,
    ProviderError,
    ProviderInvalidRequestError,
    ProviderInvalidResponseError,
    ProviderRateLimitError,
    ProviderStreamError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from ..observability.logging import JsonLogger
from .base import (
    ModelCapabilities,
    ModelRequest,
    ModelResponse,
    ModelSpec,
    ModelUsage,
    StreamChunk,
    ToolCallProposal,
)
from .http import HttpResponse, HttpTransport, UrllibTransport

DEFAULT_BASE_URL = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"

DEFAULT_ANTHROPIC_MODELS: tuple[ModelSpec, ...] = (
    ModelSpec(
        name="claude-sonnet-5-5",
        description="Current Sonnet model: 1M context, 128K max output.",
        capabilities=ModelCapabilities(
            max_context_tokens=1_000_000,
            max_output_tokens=128_000,
            streaming=True,
            structured_output=True,
            tool_calls=True,
        ),
    ),
    ModelSpec(
        name="claude-haiku-4-5",
        description="Fast small model: 200K context, 64K max output.",
        capabilities=ModelCapabilities(
            max_context_tokens=200_000,
            max_output_tokens=64_000,
            streaming=True,
            structured_output=True,
            tool_calls=True,
        ),
    ),
    ModelSpec(
        name="claude-sonnet-4-6",
        description="Previous-generation Sonnet: 1M context, 128K max output.",
        capabilities=ModelCapabilities(
            max_context_tokens=1_000_000,
            max_output_tokens=128_000,
            streaming=True,
            structured_output=True,
            tool_calls=True,
        ),
    ),
)

_STOP_REASON_MAP = {
    "end_turn": "stop",
    "stop_sequence": "stop_sequence",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}


class AnthropicProvider:
    """Anthropic Messages API provider implementing :class:`ModelProvider`."""

    kind = "anthropic"

    def __init__(
        self,
        *,
        name: str = "anthropic",
        api_key: str | None,
        base_url: str = DEFAULT_BASE_URL,
        transport: HttpTransport | None = None,
        models: tuple[ModelSpec, ...] | None = None,
        timeout_seconds: float = 30.0,
        anthropic_version: str = ANTHROPIC_VERSION,
        logger: JsonLogger | None = None,
    ) -> None:
        self.name = name
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._transport: HttpTransport = transport or UrllibTransport()
        self._models = models if models is not None else DEFAULT_ANTHROPIC_MODELS
        self._timeout = timeout_seconds
        self._version = anthropic_version
        self._log = logger

    # -- ModelProvider ------------------------------------------------------
    def models(self) -> tuple[ModelSpec, ...]:
        return self._models

    def capabilities(self, model: str) -> ModelCapabilities | None:
        for spec in self._models:
            if spec.name == model:
                return spec.capabilities
        return None

    # -- wire helpers -------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        if not self._api_key:
            raise ProviderAuthenticationError(
                "anthropic provider has no API key configured",
                provider=self.name,
                cause="missing_credentials",
            )
        return {
            "x-api-key": self._api_key,
            "anthropic-version": self._version,
            "content-type": "application/json",
            "accept": "application/json",
        }

    def _resolve_model(self, request: ModelRequest) -> str:
        if request.model:
            return request.model
        return self._models[0].name if self._models else "claude-haiku-4-5"

    def _build_payload(self, request: ModelRequest, *, stream: bool) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        for message in request.messages:
            if message.role not in ("user", "assistant"):
                # Tool results are carried as user-turn content blocks.
                if message.role == "tool":
                    messages.append(
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": message.tool_call_id or "tool_result",
                                    "content": message.content,
                                }
                            ],
                        }
                    )
                continue
            blocks: list[dict[str, Any]] = []
            if message.content:
                blocks.append({"type": "text", "text": message.content})
            for call in message.tool_calls:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.id,
                        "name": call.tool_name,
                        "input": call.arguments,
                    }
                )
            messages.append(
                {"role": message.role, "content": blocks or [{"type": "text", "text": ""}]}
            )
        payload: dict[str, Any] = {
            "model": self._resolve_model(request),
            "max_tokens": request.max_output_tokens,
            "messages": messages,
            "stream": stream,
        }
        if request.system:
            payload["system"] = request.system
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.tools:
            payload["tools"] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.input_schema,
                }
                for tool in request.tools
            ]
        if request.response_format and "json_schema" in request.response_format:
            payload["output_config"] = {"format": request.response_format["json_schema"]}
        return payload

    def _url(self) -> str:
        return f"{self._base_url}/v1/messages"

    def _timeout_for(self, request: ModelRequest) -> float:
        return request.timeout_seconds if request.timeout_seconds else self._timeout

    # -- response normalization ----------------------------------------------
    def _parse_response(self, response: ModelResponse, data: Mapping[str, Any]) -> ModelResponse:
        content_parts: list[str] = []
        proposals: list[ToolCallProposal] = []
        blocks = data.get("content")
        if not isinstance(blocks, list):
            raise ProviderInvalidResponseError(
                "provider response has no content array",
                provider=self.name,
                cause="missing_content",
            )
        for block in blocks:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text":
                text = block.get("text")
                if isinstance(text, str):
                    content_parts.append(text)
            elif block_type == "tool_use":
                raw_input = block.get("input", {})
                if not isinstance(raw_input, dict):
                    raw_input = {}
                proposals.append(
                    ToolCallProposal(
                        id=str(block.get("id") or f"call_{len(proposals)}"),
                        tool_name=str(block.get("name") or ""),
                        arguments=dict(raw_input),
                    )
                )
        raw_usage = data.get("usage")
        usage = ModelUsage()
        if isinstance(raw_usage, dict):
            usage = ModelUsage(
                input_tokens=int(raw_usage.get("input_tokens") or 0),
                output_tokens=int(raw_usage.get("output_tokens") or 0),
            )
        stop_reason = str(data.get("stop_reason") or "end_turn")
        finish_reason = _STOP_REASON_MAP.get(stop_reason, "stop")
        if proposals and finish_reason == "stop":
            finish_reason = "tool_calls"
        provider_request_id = data.get("id")
        from dataclasses import replace

        return replace(
            response,
            content="".join(content_parts),
            tool_call_proposals=tuple(proposals),
            finish_reason=finish_reason,
            usage=usage,
            provider_request_id=str(provider_request_id) if provider_request_id else None,
        )

    # -- error normalization ---------------------------------------------------
    def _raise_for_response(self, response: HttpResponse) -> None:
        if 200 <= response.status < 300:
            return
        upstream_code: str | None = None
        message = ""
        retry_after: float | None = None
        retry_header = response.header("retry-after")
        if retry_header:
            try:
                retry_after = float(retry_header)
            except ValueError:
                retry_after = None
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                upstream_code = str(err.get("type") or err.get("code") or "") or None
                message = str(err.get("message") or "")
            elif isinstance(err, str):
                message = err
        cause = message[:300] if message else f"http_{response.status}"
        common: dict[str, Any] = {
            "provider": self.name,
            "upstream_code": upstream_code,
            "upstream_status": response.status,
            "retry_after_seconds": retry_after,
            "cause": cause,
        }
        status = response.status
        if status in (401, 403):
            raise ProviderAuthenticationError("provider rejected the credentials", **common)
        if status == 429:
            raise ProviderRateLimitError("provider rate limit exceeded", **common)
        if status in (408, 504):
            raise ProviderTimeoutError("provider timed out", **common)
        if status == 529 or 500 <= status < 600:
            raise ProviderUnavailableError("provider is unavailable", **common)
        if status == 400 or status == 404 or status == 422:
            raise ProviderInvalidRequestError("provider rejected the request", **common)
        raise ProviderError("provider returned an unexpected error", **common)

    # -- generate ------------------------------------------------------------
    def generate(self, request: ModelRequest) -> ModelResponse:
        import time

        headers = self._headers()
        payload = self._build_payload(request, stream=False)
        started = time.perf_counter()
        if self._log is not None:
            self._log.debug(
                "provider.request",
                provider=self.name,
                model=self._resolve_model(request),
                request_id=request.request_id,
                message_count=len(request.messages),
                tool_count=len(request.tools),
                max_output_tokens=payload.get("max_tokens"),
                stream=False,
            )
        try:
            response = self._transport.request(
                "POST",
                self._url(),
                headers=headers,
                body=json.dumps(payload).encode("utf-8"),
                timeout_seconds=self._timeout_for(request),
            )
        except ProviderError as exc:
            if exc.provider is None:
                raise self._with_provider(exc) from exc
            raise
        latency_ms = (time.perf_counter() - started) * 1000.0
        self._raise_for_response(response)
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderInvalidResponseError(
                "provider response is not valid JSON",
                provider=self.name,
                cause="invalid_json",
            ) from exc
        if not isinstance(data, dict):
            raise ProviderInvalidResponseError(
                "provider response is not a JSON object",
                provider=self.name,
                cause="invalid_shape",
            )
        base = ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=self._resolve_model(request),
            content="",
            latency_ms=latency_ms,
        )
        return self._parse_response(base, data)

    def _with_provider(self, exc: ProviderError) -> ProviderError:
        details = dict(exc.details)
        details["provider"] = self.name
        replacement = type(exc)(exc.message, **{})
        replacement.details = details
        replacement.provider = self.name
        replacement.upstream_status = exc.upstream_status
        replacement.retry_after_seconds = exc.retry_after_seconds
        return replacement

    # -- streaming -----------------------------------------------------------
    def stream(self, request: ModelRequest) -> Iterator[StreamChunk]:
        import time

        headers = self._headers()
        headers["accept"] = "text/event-stream"
        payload = self._build_payload(request, stream=True)
        started = time.perf_counter()
        if self._log is not None:
            self._log.debug(
                "provider.request",
                provider=self.name,
                model=self._resolve_model(request),
                request_id=request.request_id,
                message_count=len(request.messages),
                tool_count=len(request.tools),
                max_output_tokens=payload.get("max_tokens"),
                stream=True,
            )
        stream_cm = self._transport.stream_lines(
            "POST",
            self._url(),
            headers=headers,
            body=json.dumps(payload).encode("utf-8"),
            timeout_seconds=self._timeout_for(request),
        )
        with stream_cm as stream:
            status = stream.status() if hasattr(stream, "status") else 200
            if status != 200:
                body_bytes = stream.body() if hasattr(stream, "body") else b""
                error_response = HttpResponse(status=status, body=body_bytes)
                self._raise_for_response(error_response)
            chunks = self._iter_sse(stream, request, started)
            emitted_any = False
            try:
                for chunk in chunks:
                    if chunk.done:
                        yield chunk
                        return
                    if chunk.delta:
                        emitted_any = True
                        yield chunk
            except ProviderError as exc:
                if emitted_any or isinstance(exc, ProviderStreamError):
                    raise ProviderStreamError(
                        "provider stream was interrupted after partial output",
                        provider=self.name,
                        upstream_code=exc.details.get("upstream_code"),
                        upstream_status=exc.upstream_status,
                        cause=exc.message,
                    ) from exc
                raise

    def _iter_sse(
        self, stream: Any, request: ModelRequest, started: float
    ) -> Iterator[StreamChunk]:
        import time

        content_parts: list[str] = []
        proposals: dict[int, dict[str, Any]] = {}
        finish_reason = "stop"
        usage = ModelUsage()
        provider_request_id: str | None = None
        index = 0
        for raw_line in stream:
            line = raw_line.strip()
            if not line or not line.startswith("data:"):
                continue
            data_str = line[len("data:") :].strip()
            if data_str == "[DONE]":
                break
            try:
                event = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            event_type = event.get("type")
            if event_type == "message_start":
                message = event.get("message")
                if isinstance(message, dict):
                    provider_request_id = message.get("id")
                    raw_usage = message.get("usage")
                    if isinstance(raw_usage, dict):
                        usage = ModelUsage(
                            input_tokens=int(raw_usage.get("input_tokens") or 0),
                            output_tokens=int(raw_usage.get("output_tokens") or 0),
                        )
            elif event_type == "content_block_start":
                block = event.get("content_block")
                block_index = int(event.get("index") or 0)
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    proposals[block_index] = {
                        "id": str(block.get("id") or f"call_{block_index}"),
                        "name": str(block.get("name") or ""),
                        "input_json": "",
                        "input": block.get("input") if isinstance(block.get("input"), dict) else {},
                    }
            elif event_type == "content_block_delta":
                delta = event.get("delta")
                if isinstance(delta, dict):
                    delta_type = delta.get("type")
                    if delta_type == "text_delta" and isinstance(delta.get("text"), str):
                        text = delta["text"]
                        content_parts.append(text)
                        yield StreamChunk(delta=text, index=index)
                        index += 1
                    elif delta_type == "input_json_delta" and isinstance(
                        delta.get("partial_json"), str
                    ):
                        block_index = int(event.get("index") or 0)
                        if block_index in proposals:
                            proposals[block_index]["input_json"] += delta["partial_json"]
            elif event_type == "message_delta":
                delta = event.get("delta")
                if isinstance(delta, dict) and delta.get("stop_reason"):
                    finish_reason = _STOP_REASON_MAP.get(str(delta["stop_reason"]), "stop")
                raw_usage = event.get("usage")
                if isinstance(raw_usage, dict) and raw_usage.get("output_tokens") is not None:
                    usage = ModelUsage(
                        input_tokens=usage.input_tokens,
                        output_tokens=int(raw_usage.get("output_tokens") or 0),
                    )
            elif event_type == "error":
                err = event.get("error")
                code = None
                message = "provider stream error"
                if isinstance(err, dict):
                    code = err.get("type")
                    message = str(err.get("message") or message)
                if code in ("overloaded_error", "api_error"):
                    raise ProviderUnavailableError(
                        "provider reported an error during streaming",
                        provider=self.name,
                        upstream_code=str(code),
                        cause=message[:300],
                    )
                raise ProviderStreamError(
                    "provider reported an error during streaming",
                    provider=self.name,
                    upstream_code=str(code) if code else None,
                    cause=message[:300],
                )
        tool_calls: list[ToolCallProposal] = []
        for block_index in sorted(proposals):
            entry = proposals[block_index]
            arguments = entry["input"]
            if entry["input_json"]:
                try:
                    parsed = json.loads(entry["input_json"])
                    if isinstance(parsed, dict):
                        arguments = parsed
                except json.JSONDecodeError:
                    raise ProviderInvalidResponseError(
                        "streamed tool input was not valid JSON",
                        provider=self.name,
                        cause="invalid_tool_json",
                    ) from None
            tool_calls.append(
                ToolCallProposal(id=entry["id"], tool_name=entry["name"], arguments=dict(arguments))
            )
        if tool_calls and finish_reason == "stop":
            finish_reason = "tool_calls"
        content = "".join(content_parts)
        latency_ms = (time.perf_counter() - started) * 1000.0
        final = ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=self._resolve_model(request),
            content=content,
            tool_call_proposals=tuple(tool_calls),
            finish_reason=finish_reason,
            usage=usage,
            provider_request_id=provider_request_id,
            latency_ms=latency_ms,
            streamed=True,
        )
        yield StreamChunk(delta="", index=index, done=True, response=final)


__all__ = [
    "ANTHROPIC_VERSION",
    "DEFAULT_ANTHROPIC_MODELS",
    "DEFAULT_BASE_URL",
    "AnthropicProvider",
]
