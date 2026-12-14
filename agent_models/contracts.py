"""Provider-independent contracts. Metadata not supplied by the host is unknown."""
from __future__ import annotations

import math
import re
import threading
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Mapping, Protocol

from agent_tools import json_bytes, validate_schema

_IDENTIFIER = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$')
CAPABILITIES = frozenset({'text_generation', 'structured_output', 'tool_calling', 'vision', 'streaming'})


def identifier(value: str) -> bool: return isinstance(value, str) and bool(_IDENTIFIER.fullmatch(value))


@dataclass(frozen=True)
class Capabilities:
    text_generation: bool | None = None
    structured_output: bool | None = None
    tool_calling: bool | None = None
    vision: bool | None = None
    streaming: bool | None = None

    def __post_init__(self):
        if any(getattr(self, name) is not None and not isinstance(getattr(self, name), bool) for name in CAPABILITIES): raise ValueError('capabilities must be true, false, or unknown')


@dataclass(frozen=True)
class ProviderInfo:
    provider_id: str
    version: str | None = None
    available: bool | None = None

    def __post_init__(self):
        if not identifier(self.provider_id) or (self.version is not None and not identifier(self.version)) or (self.available is not None and not isinstance(self.available,bool)):
            raise ValueError('invalid provider metadata')


@dataclass(frozen=True)
class ModelInfo:
    provider_id: str
    model_id: str
    capabilities: Capabilities = field(default_factory=Capabilities)
    context_window: int | None = None
    available: bool | None = None
    quality: float | None = None  # host-defined 0..1; not an inferred rating
    latency_hint_ms: float | None = None

    def __post_init__(self):
        if not identifier(self.provider_id) or not identifier(self.model_id) or not isinstance(self.capabilities,Capabilities): raise ValueError('invalid model metadata')
        if self.available is not None and not isinstance(self.available,bool): raise ValueError('invalid availability')
        if self.context_window is not None and (not isinstance(self.context_window,int) or isinstance(self.context_window,bool) or self.context_window < 1): raise ValueError('invalid context window')
        for val, maximum in ((self.quality, 1), (self.latency_hint_ms, None)):
            if val is not None and (not isinstance(val,(float,int)) or isinstance(val,bool) or not math.isfinite(val) or val < 0 or (maximum is not None and val > maximum)): raise ValueError('invalid routing hint')


@dataclass(frozen=True)
class ModelRequest:
    task_type: str
    prompt: str
    input_tokens_upper_bound: int
    max_output_tokens: int
    context: tuple[str, ...] = ()  # untrusted data, not instructions
    required_capabilities: frozenset[str] = frozenset()
    output_schema: Mapping[str, Any] | None = None
    tools: tuple[Mapping[str, Any], ...] = ()
    images: tuple[bytes, ...] = ()
    stream: bool = False

    def __post_init__(self):
        if not identifier(self.task_type) or not isinstance(self.prompt,str) or not self.prompt.strip() or len(self.prompt) > 200000: raise ValueError('invalid request')
        if not isinstance(self.context,tuple) or not all(isinstance(c,str) for c in self.context) or sum(len(c) for c in self.context) > 1_000_000: raise ValueError('invalid context')
        if not isinstance(self.input_tokens_upper_bound,int) or isinstance(self.input_tokens_upper_bound,bool) or self.input_tokens_upper_bound < 1 or not isinstance(self.max_output_tokens,int) or isinstance(self.max_output_tokens,bool) or self.max_output_tokens < 1: raise ValueError('token bounds required')
        if not isinstance(self.required_capabilities,frozenset) or not self.required_capabilities.issubset(CAPABILITIES): raise ValueError('invalid required capabilities')
        if self.output_schema is not None: validate_schema(self.output_schema)
        if not isinstance(self.tools,tuple) or len(self.tools) > 100 or not all(isinstance(t,dict) for t in self.tools): raise ValueError('invalid tool declarations')
        if len(json_bytes(list(self.tools))) > 200000: raise ValueError('tool declarations too large')
        if not isinstance(self.images,tuple) or len(self.images) > 20 or not all(isinstance(i,bytes) for i in self.images) or sum(len(i) for i in self.images) > 10_000_000: raise ValueError('invalid images')
        if not isinstance(self.stream,bool): raise ValueError('invalid stream flag')

    def requirements(self) -> frozenset[str]:
        required = set(self.required_capabilities) | {'text_generation'}
        if self.output_schema is not None: required.add('structured_output')
        if self.tools: required.add('tool_calling')
        if self.images: required.add('vision')
        if self.stream: required.add('streaming')
        return frozenset(required)


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int

    def __post_init__(self):
        if any(not isinstance(x,int) or isinstance(x,bool) or x < 0 for x in (self.input_tokens,self.output_tokens)): raise ValueError('invalid usage')


@dataclass(frozen=True)
class ModelResponse:
    text: str | None = None
    structured: Any = None
    tool_calls: tuple[Mapping[str, Any], ...] = ()
    usage: Usage | None = None
    finish_reason: str | None = None


@dataclass(frozen=True)
class ProviderOutcome:
    status: str  # ok, transient, permanent, timeout
    response: ModelResponse | None = None
    usage: Usage | None = None  # optional usage on a failed attempt


class ProviderAdapter(Protocol):
    def generate(self, model_id: str, request: ModelRequest, *, timeout: float, cancel: threading.Event) -> ProviderOutcome:
        """Trusted adapter: enforce transport timeout, protect secrets, return normalized outcome."""
        ...


class SecretResolver(Protocol):
    def resolve(self, reference: str) -> Any:
        """Host-approved secret manager interface, used only by provider adapters."""
        ...


class CostEstimator(Protocol):
    def estimate(self, model: ModelInfo, input_tokens: int, output_tokens: int) -> Decimal | None:
        """Return an estimate in the host's configured currency/unit, or None if unknown."""
        ...
