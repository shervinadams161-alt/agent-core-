"""Provider-independent model integration contracts.

Every provider (real or mock) implements :class:`ModelProvider` and speaks the
common request/response types declared here.  Nothing in this module imports a
concrete provider, an HTTP library or a specific vendor SDK: the runtime and
the router only ever see these normalized structures.

The contracts deliberately separate:

* **system instructions** (``ModelRequest.system``) from the conversation
  (``ModelRequest.messages``), so system text is never mixed into user turns;
* **tool-call proposals** (structured ``ToolCallProposal`` objects) from
  execution — a proposal is data and never runs by itself;
* **usage** (token counts, optional cost estimate) from the response text.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

# ---------------------------------------------------------------------------
# Capabilities and model descriptors
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ModelCapabilities:
    """Declared capabilities and limits of one model.

    ``input_cost_per_1k_tokens`` / ``output_cost_per_1k_tokens`` are optional
    pricing metadata (USD per 1 000 tokens).  They are only populated when a
    provider configuration supplies real values; nothing here guesses prices.
    """

    max_context_tokens: int
    max_output_tokens: int
    streaming: bool = False
    structured_output: bool = False
    tool_calls: bool = False
    input_cost_per_1k_tokens: float | None = None
    output_cost_per_1k_tokens: float | None = None

    def supports(self, requirements: ModelRequirements) -> bool:
        """Return True if these capabilities satisfy ``requirements``."""
        if requirements.streaming and not self.streaming:
            return False
        if requirements.structured_output and not self.structured_output:
            return False
        if requirements.tool_calls and not self.tool_calls:
            return False
        if self.max_context_tokens < requirements.min_context_tokens:
            return False
        return self.max_output_tokens >= requirements.min_output_tokens

    def missing(self, requirements: ModelRequirements) -> list[str]:
        """List the requirement names this model does not satisfy (for explanations)."""
        missing: list[str] = []
        if requirements.streaming and not self.streaming:
            missing.append("streaming")
        if requirements.structured_output and not self.structured_output:
            missing.append("structured_output")
        if requirements.tool_calls and not self.tool_calls:
            missing.append("tool_calls")
        if self.max_context_tokens < requirements.min_context_tokens:
            missing.append("max_context_tokens")
        if self.max_output_tokens < requirements.min_output_tokens:
            missing.append("max_output_tokens")
        return missing

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_context_tokens": self.max_context_tokens,
            "max_output_tokens": self.max_output_tokens,
            "streaming": self.streaming,
            "structured_output": self.structured_output,
            "tool_calls": self.tool_calls,
            "input_cost_per_1k_tokens": self.input_cost_per_1k_tokens,
            "output_cost_per_1k_tokens": self.output_cost_per_1k_tokens,
        }


@dataclass(frozen=True, slots=True)
class ModelSpec:
    """A model exposed by a provider: its name plus declared capabilities."""

    name: str
    capabilities: ModelCapabilities
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "capabilities": self.capabilities.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class ModelRequirements:
    """Capabilities a request requires from the selected model."""

    streaming: bool = False
    structured_output: bool = False
    tool_calls: bool = False
    min_context_tokens: int = 0
    min_output_tokens: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "streaming": self.streaming,
            "structured_output": self.structured_output,
            "tool_calls": self.tool_calls,
            "min_context_tokens": self.min_context_tokens,
            "min_output_tokens": self.min_output_tokens,
        }


# ---------------------------------------------------------------------------
# Messages, tool definitions and structured tool-call proposals
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ToolCallProposal:
    """A model-generated tool call as structured data.

    It is a *proposal only*: the runtime persists it and runs it through the
    existing permission + approval gate before anything executes.
    """

    id: str
    tool_name: str
    arguments: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "tool_name": self.tool_name, "arguments": self.arguments}


@dataclass(frozen=True, slots=True)
class ModelMessage:
    """One conversation message in provider-neutral form.

    ``role`` is ``user``, ``assistant`` or ``tool``.  System instructions are
    never carried here — they travel in :attr:`ModelRequest.system`.
    """

    role: str
    content: str
    tool_calls: tuple[ToolCallProposal, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "content": self.content,
            "tool_calls": [t.to_dict() for t in self.tool_calls],
            "tool_call_id": self.tool_call_id,
            "name": self.name,
        }


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """A tool schema exposed to the model so it can *propose* calls."""

    name: str
    description: str
    input_schema: dict[str, Any]

    @classmethod
    def from_spec(cls, spec: Any) -> ToolDefinition:
        return cls(
            name=spec.name,
            description=spec.description,
            input_schema=dict(spec.input_schema),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }


# ---------------------------------------------------------------------------
# Request / response / usage / streaming
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ModelUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float | None = None
    cached_input_tokens: int = 0
    actual_cost_usd: float | None = None
    pricing_version: str | None = None
    # Where the token counts came from: "provider" (reported by the provider),
    # "estimated" (computed locally), or "unknown" (not stated).  The router
    # overwrites this on settlement; providers may set it when they know.
    usage_source: str = "unknown"

    def __post_init__(self) -> None:
        if self.usage_source not in ("provider", "estimated", "unknown"):
            raise ValueError("usage_source must be provider, estimated, or unknown")

    @property
    def cost_status(self) -> str:
        if self.actual_cost_usd is not None:
            return "actual_reported"
        if self.estimated_cost_usd is not None:
            return "estimated"
        return "unknown"

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "total_tokens": self.total_tokens,
            "estimated_cost_usd": self.estimated_cost_usd,
            "actual_cost_usd": self.actual_cost_usd,
            "cost_status": self.cost_status,
            "pricing_version": self.pricing_version,
            "usage_source": self.usage_source,
        }


def estimate_tokens(text: str) -> int:
    """Deterministic rough token estimate (≈4 characters per token).

    Used for context budgeting when a provider has no exact tokenizer
    available client-side.  It is intentionally simple and deterministic;
    providers still report authoritative usage after the call.
    """
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


@dataclass(frozen=True, slots=True)
class ModelRequest:
    """A provider-neutral model request."""

    request_id: str
    messages: tuple[ModelMessage, ...]
    system: str | None = None
    provider: str | None = None
    model: str | None = None
    max_output_tokens: int = 1024
    temperature: float | None = None
    timeout_seconds: float | None = None
    stream: bool = False
    requirements: ModelRequirements = field(default_factory=ModelRequirements)
    response_format: dict[str, Any] | None = None
    tools: tuple[ToolDefinition, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def with_route(self, provider: str, model: str) -> ModelRequest:
        """Return a copy pinned to a concrete provider/model."""
        return ModelRequest(
            request_id=self.request_id,
            messages=self.messages,
            system=self.system,
            provider=provider,
            model=model,
            max_output_tokens=self.max_output_tokens,
            temperature=self.temperature,
            timeout_seconds=self.timeout_seconds,
            stream=self.stream,
            requirements=self.requirements,
            response_format=self.response_format,
            tools=self.tools,
            metadata=dict(self.metadata),
        )

    def estimated_input_tokens(self) -> int:
        """Deterministic estimate of prompt size (system + messages + tools)."""
        total = estimate_tokens(self.system or "")
        for message in self.messages:
            total += 4  # per-message framing overhead
            total += estimate_tokens(message.content)
            for call in message.tool_calls:
                total += estimate_tokens(call.tool_name) + estimate_tokens(
                    _stable_json(call.arguments)
                )
        for tool in self.tools:
            total += estimate_tokens(tool.name) + estimate_tokens(tool.description)
            total += estimate_tokens(_stable_json(tool.input_schema))
        return total


def _stable_json(value: Any) -> str:
    import json

    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return str(value)


@dataclass(frozen=True, slots=True)
class ModelResponse:
    """A normalized model response, independent of the provider wire format."""

    request_id: str
    provider: str
    model: str
    content: str
    tool_call_proposals: tuple[ToolCallProposal, ...] = ()
    finish_reason: str = "stop"
    usage: ModelUsage = field(default_factory=ModelUsage)
    provider_request_id: str | None = None
    latency_ms: float = 0.0
    streamed: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "provider": self.provider,
            "model": self.model,
            "content": self.content,
            "tool_call_proposals": [p.to_dict() for p in self.tool_call_proposals],
            "finish_reason": self.finish_reason,
            "usage": self.usage.to_dict(),
            "provider_request_id": self.provider_request_id,
            "latency_ms": round(self.latency_ms, 3),
            "streamed": self.streamed,
        }


@dataclass(frozen=True, slots=True)
class StreamChunk:
    """One streamed delta; the final chunk carries the assembled response."""

    delta: str = ""
    index: int = 0
    done: bool = False
    response: ModelResponse | None = None


# ---------------------------------------------------------------------------
# Provider protocol and health
# ---------------------------------------------------------------------------


@runtime_checkable
class ModelProvider(Protocol):
    """The contract every model provider implements.

    Providers translate between the neutral request/response types and their
    wire format, normalize errors into :class:`~agent_core.errors.ProviderError`
    subclasses, and never perform retries (the router owns retry policy).
    """

    name: str

    def models(self) -> tuple[ModelSpec, ...]: ...

    def capabilities(self, model: str) -> ModelCapabilities | None: ...

    def generate(self, request: ModelRequest) -> ModelResponse: ...

    def stream(self, request: ModelRequest) -> Iterator[StreamChunk]: ...


@dataclass(frozen=True, slots=True)
class ProviderHealth:
    """Snapshot of a provider's availability and recent outcomes."""

    provider: str
    status: str  # healthy | degraded | unknown | unavailable | credentials_missing | disabled
    available: bool
    unavailable_reason: str | None = None
    consecutive_failures: int = 0
    failure_threshold: int = 3
    cooldown_until: str | None = None
    last_success_at: str | None = None
    last_failure_at: str | None = None
    last_error: str | None = None
    last_latency_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "status": self.status,
            "available": self.available,
            "unavailable_reason": self.unavailable_reason,
            "consecutive_failures": self.consecutive_failures,
            "failure_threshold": self.failure_threshold,
            "cooldown_until": self.cooldown_until,
            "last_success_at": self.last_success_at,
            "last_failure_at": self.last_failure_at,
            "last_error": self.last_error,
            "last_latency_ms": (
                round(self.last_latency_ms, 3) if self.last_latency_ms is not None else None
            ),
        }


__all__ = [
    "ModelCapabilities",
    "ModelMessage",
    "ModelProvider",
    "ModelRequest",
    "ModelRequirements",
    "ModelResponse",
    "ModelSpec",
    "ModelUsage",
    "ProviderHealth",
    "StreamChunk",
    "ToolCallProposal",
    "ToolDefinition",
    "estimate_tokens",
]
