"""Deterministic mock model provider for tests and local development.

No network, no randomness, no wall-clock dependence for response content:

* ``TOOL_CALLS: [{"tool": "...", "arguments": {...}}, ...]`` in the last user
  message produces structured tool-call proposals;
* ``JSON: {...}`` produces a JSON content payload (structured-output demo);
* anything else echoes ``[mock:<model>] <last user message>``.

A **script** of responses/exceptions can be supplied to exercise error paths,
retries and fallbacks deterministically (``MockProvider(script=[...])``).
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from ..errors import (
    ProviderAuthenticationError,
    ProviderInvalidResponseError,
)
from .base import (
    ModelCapabilities,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelSpec,
    ModelUsage,
    StreamChunk,
    ToolCallProposal,
    estimate_tokens,
)

_TOOL_CALLS_RE = re.compile(r"^\s*TOOL_CALLS:\s*(?P<body>\[.*\])\s*$", re.DOTALL)
_JSON_RE = re.compile(r"^\s*JSON:\s*(?P<body>.*)\s*$", re.DOTALL)
_CHUNK_SIZE = 16


@dataclass(frozen=True, slots=True)
class MockScriptEntry:
    """One scripted outcome: either a response spec or an exception to raise."""

    content: str | None = None
    tool_calls: tuple[ToolCallProposal, ...] = ()
    finish_reason: str = "stop"
    error: BaseException | None = None
    usage: ModelUsage | None = None
    provider_request_id: str | None = None
    enforce_capabilities: bool = True


def _default_models() -> tuple[ModelSpec, ...]:
    return (
        ModelSpec(
            name="mock-basic",
            description="Small deterministic model without streaming or tool calls.",
            capabilities=ModelCapabilities(
                max_context_tokens=1024,
                max_output_tokens=256,
                streaming=False,
                structured_output=False,
                tool_calls=False,
            ),
        ),
        ModelSpec(
            name="mock-fast",
            description="Deterministic model with streaming, tools and structured output.",
            capabilities=ModelCapabilities(
                max_context_tokens=8192,
                max_output_tokens=1024,
                streaming=True,
                structured_output=True,
                tool_calls=True,
                input_cost_per_1k_tokens=0.001,
                output_cost_per_1k_tokens=0.002,
            ),
        ),
        ModelSpec(
            name="mock-large",
            description="Deterministic large-context model.",
            capabilities=ModelCapabilities(
                max_context_tokens=128000,
                max_output_tokens=4096,
                streaming=True,
                structured_output=True,
                tool_calls=True,
                input_cost_per_1k_tokens=0.005,
                output_cost_per_1k_tokens=0.01,
            ),
        ),
    )


class MockProvider:
    """Deterministic in-process provider implementing :class:`ModelProvider`."""

    kind = "mock"

    def __init__(
        self,
        name: str = "mock",
        *,
        models: tuple[ModelSpec, ...] | None = None,
        script: list[MockScriptEntry | BaseException] | None = None,
        require_credentials: bool = False,
        api_key: str | None = None,
        clock: Any | None = None,
    ) -> None:
        self.name = name
        self._models = models if models is not None else _default_models()
        self._script: list[MockScriptEntry | BaseException] = list(script or [])
        self._require_credentials = require_credentials
        self._api_key = api_key
        self._clock = clock
        self._lock = threading.Lock()
        self._request_seq = 0
        self.calls: list[ModelRequest] = []

    # -- ModelProvider ------------------------------------------------------
    def models(self) -> tuple[ModelSpec, ...]:
        return self._models

    def capabilities(self, model: str) -> ModelCapabilities | None:
        for spec in self._models:
            if spec.name == model:
                return spec.capabilities
        return None

    def _check_credentials(self) -> None:
        if self._require_credentials and not self._api_key:
            raise ProviderAuthenticationError(
                "mock provider requires an API key but none is configured",
                provider=self.name,
                cause="missing_credentials",
            )

    def _next_scripted(self) -> MockScriptEntry | None:
        with self._lock:
            if not self._script:
                return None
            entry = self._script.pop(0)
        if isinstance(entry, BaseException):
            raise entry
        return entry

    def _select_model(self, request: ModelRequest) -> str:
        if request.model and self.capabilities(request.model) is not None:
            return request.model
        defaults = [s.name for s in self._models]
        if request.model and request.model not in defaults:
            raise ProviderInvalidResponseError(
                f"mock provider {self.name!r} does not expose model {request.model!r}",
                provider=self.name,
                cause="unknown_model",
            )
        return self._models[0].name if self._models else "mock-basic"

    def _deterministic_content(
        self, request: ModelRequest, model: str
    ) -> tuple[str, tuple[ToolCallProposal, ...], str]:
        last_user = ""
        for message in reversed(request.messages):
            if message.role == "user":
                last_user = message.content
                break
        caps = self.capabilities(model)
        tool_match = _TOOL_CALLS_RE.match(last_user)
        if tool_match and caps is not None and caps.tool_calls:
            try:
                raw_calls = json.loads(tool_match.group("body"))
            except json.JSONDecodeError as exc:
                raise ProviderInvalidResponseError(
                    "scripted TOOL_CALLS payload is not valid JSON",
                    provider=self.name,
                    cause=type(exc).__name__,
                ) from exc
            proposals: list[ToolCallProposal] = []
            if isinstance(raw_calls, list):
                for index, raw in enumerate(raw_calls):
                    if not isinstance(raw, dict):
                        continue
                    tool_name = str(raw.get("tool") or raw.get("tool_name") or "")
                    arguments = raw.get("arguments", {})
                    if not isinstance(arguments, dict):
                        arguments = {}
                    proposals.append(
                        ToolCallProposal(
                            id=f"mock_call_{index + 1}",
                            tool_name=tool_name,
                            arguments=dict(arguments),
                        )
                    )
            text = ""
            json_match = _JSON_RE.match(last_user)
            if json_match:
                text = json_match.group("body")
            return text, tuple(proposals), "tool_calls" if proposals else "stop"
        json_match = _JSON_RE.match(last_user)
        if json_match and caps is not None and caps.structured_output:
            return json_match.group("body").strip(), (), "stop"
        return f"[mock:{model}] {last_user}", (), "stop"

    def generate(self, request: ModelRequest) -> ModelResponse:
        self._check_credentials()
        started = time.perf_counter()
        model = self._select_model(request)
        with self._lock:
            self._request_seq += 1
            seq = self._request_seq
            self.calls.append(request)
        entry = self._next_scripted()
        if entry is not None:
            if entry.error is not None:
                raise entry.error
            content = entry.content if entry.content is not None else ""
            proposals = entry.tool_calls
            finish_reason = entry.finish_reason
            provider_request_id = entry.provider_request_id or f"mock_req_{seq}"
        else:
            content, proposals, finish_reason = self._deterministic_content(request, model)
            provider_request_id = f"mock_req_{seq}"
        caps = self.capabilities(model)
        usage = self._compute_usage(request, content, caps)
        latency_ms = (time.perf_counter() - started) * 1000.0
        return ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=model,
            content=content,
            tool_call_proposals=proposals,
            finish_reason=finish_reason,
            usage=usage,
            provider_request_id=provider_request_id,
            latency_ms=latency_ms,
        )

    def _compute_usage(
        self, request: ModelRequest, content: str, caps: ModelCapabilities | None
    ) -> ModelUsage:
        input_tokens = request.estimated_input_tokens()
        output_tokens = estimate_tokens(content)
        cost: float | None = None
        if caps is not None and (
            caps.input_cost_per_1k_tokens is not None or caps.output_cost_per_1k_tokens is not None
        ):
            in_cost = caps.input_cost_per_1k_tokens or 0.0
            out_cost = caps.output_cost_per_1k_tokens or 0.0
            cost = round(input_tokens / 1000.0 * in_cost + output_tokens / 1000.0 * out_cost, 8)
        # The mock counts tokens with a character heuristic, not a real tokenizer.
        return ModelUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost_usd=cost,
            usage_source="estimated",
        )

    def stream(self, request: ModelRequest) -> Iterator[StreamChunk]:
        self._check_credentials()
        model = self._select_model(request)
        response = self.generate(request)
        content = response.content
        index = 0
        for offset in range(0, len(content), _CHUNK_SIZE):
            yield StreamChunk(delta=content[offset : offset + _CHUNK_SIZE], index=index)
            index += 1
        final = ModelResponse(
            request_id=response.request_id,
            provider=response.provider,
            model=model,
            content=response.content,
            tool_call_proposals=response.tool_call_proposals,
            finish_reason=response.finish_reason,
            usage=response.usage,
            provider_request_id=response.provider_request_id,
            latency_ms=response.latency_ms,
            streamed=True,
        )
        yield StreamChunk(delta="", index=index, done=True, response=final)


def is_mock_provider(provider: object) -> bool:
    return isinstance(provider, ModelProvider) and getattr(provider, "kind", None) == "mock"


__all__ = ["MockProvider", "MockScriptEntry", "is_mock_provider"]
