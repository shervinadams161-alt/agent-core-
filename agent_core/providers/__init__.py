"""Provider-independent model integration layer (Phase 2).

Modules
-------
* :mod:`.base` — contracts: ``ModelProvider``, ``ModelRequest``,
  ``ModelResponse``, ``ModelCapabilities``, ``ModelUsage``, streaming chunks,
  structured tool-call proposals, provider health.
* :mod:`.config` — typed provider configuration, env loading, validation.
* :mod:`.http` — stdlib HTTP transport (injectable for mocked tests).
* :mod:`.retry` — bounded retry + exponential backoff (idempotency-aware).
* :mod:`.mock` — deterministic in-process provider (`MockProvider`).
* :mod:`.anthropic` — the first real provider (Messages API over stdlib HTTP).
* :mod:`.gemini` — Google Gemini API provider via Google AI Studio (stdlib HTTP).
* :mod:`.registry` — `ProviderRegistry`: registration, lookup, health state.
* :mod:`.router` — `ModelRouter`: deterministic routing with explanations,
  bounded retries and explicit fallback.

Nothing outside this package imports a concrete provider; the composition root
(:mod:`agent_core.bootstrap`) wires the registry and router.
"""

from .anthropic import DEFAULT_ANTHROPIC_MODELS, AnthropicProvider
from .base import (
    ModelCapabilities,
    ModelMessage,
    ModelProvider,
    ModelRequest,
    ModelRequirements,
    ModelResponse,
    ModelSpec,
    ModelUsage,
    ProviderHealth,
    StreamChunk,
    ToolCallProposal,
    ToolDefinition,
    estimate_tokens,
)
from .config import (
    SUPPORTED_PROVIDER_KINDS,
    ProviderConfig,
    RetryPolicy,
    parse_fallback_pairs,
    provider_configs_from_env,
    validate_provider_config,
)
from .gemini import DEFAULT_GEMINI_MODELS, GeminiProvider
from .http import HttpResponse, HttpTransport, UrllibTransport
from .intelligence import DEFAULT_GEMINI_PRICING, ModelPricing, PriceQuote, PricingCatalog
from .mock import MockProvider, MockScriptEntry
from .rate_limiter import AdaptiveModelRateLimiter, KeyCooldownPool, RateLimitPolicy
from .registry import ProviderRegistry
from .retry import RetryOutcome, run_with_retries
from .router import (
    CandidateEvaluation,
    FallbackPolicy,
    ModelRouter,
    RoutedResult,
    RoutedStream,
    RoutingDecision,
)

__all__ = [
    "DEFAULT_ANTHROPIC_MODELS",
    "DEFAULT_GEMINI_MODELS",
    "DEFAULT_GEMINI_PRICING",
    "SUPPORTED_PROVIDER_KINDS",
    "AdaptiveModelRateLimiter",
    "AnthropicProvider",
    "CandidateEvaluation",
    "FallbackPolicy",
    "GeminiProvider",
    "HttpResponse",
    "HttpTransport",
    "KeyCooldownPool",
    "MockProvider",
    "MockScriptEntry",
    "ModelCapabilities",
    "ModelMessage",
    "ModelPricing",
    "ModelProvider",
    "ModelRequest",
    "ModelRequirements",
    "ModelResponse",
    "ModelRouter",
    "ModelSpec",
    "ModelUsage",
    "PriceQuote",
    "PricingCatalog",
    "ProviderConfig",
    "ProviderHealth",
    "ProviderRegistry",
    "RateLimitPolicy",
    "RetryOutcome",
    "RetryPolicy",
    "RoutedResult",
    "RoutedStream",
    "RoutingDecision",
    "StreamChunk",
    "ToolCallProposal",
    "ToolDefinition",
    "UrllibTransport",
    "estimate_tokens",
    "parse_fallback_pairs",
    "provider_configs_from_env",
    "run_with_retries",
    "validate_provider_config",
]
