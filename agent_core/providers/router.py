"""Deterministic model router: selection, explanation, retries and fallback.

Routing is a pure function of the request plus registry state:

1. Build an ordered list of candidate ``(provider, model)`` pairs:
   - the **requested** model (from the request, the agent's preference, or the
     configured default) on the requested provider, or on every provider that
     exposes it;
   - then each configured **fallback** candidate in configuration order.
2. A candidate is *compatible* when its provider is registered and available
   (enabled, credentials present, not in cooldown) AND the model declares the
   required capabilities and enough context/output capacity.
3. The first compatible candidate is selected.  The decision — including every
   rejected candidate with per-reason explanations — is returned as
   :class:`RoutingDecision` and logged.

Guarantees
----------
* **No silent model substitution**: the router never invents a model that was
  not requested, agent-preferred, defaulted, or explicitly configured as a
  fallback.
* **Explicit failure**: when nothing is compatible, ``NoCompatibleProviderError``
  is raised with the full candidate list and explanations.
* **Bounded retries**: retryable failures (rate limit, timeout, unavailable)
  are retried up to ``max_retries`` with exponential backoff; non-retryable
  failures (auth, invalid request, invalid response) move to the next fallback
  immediately.  Streaming failures after partial output are never retried.
* **No credential leakage**: provider configs are exposed only via
  ``to_public_dict`` (``api_key_configured`` boolean).
"""

from __future__ import annotations

import contextlib
import math
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

from ..errors import (
    NoCompatibleProviderError,
    ProviderError,
    ProviderInvalidResponseError,
    ProviderStreamError,
    ProviderTimeoutError,
    UnsupportedCapabilityError,
)
from ..observability.logging import JsonLogger, get_logger
from ..observability.tracing import TraceContext
from .base import (
    ModelCapabilities,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelSpec,
    ModelUsage,
    StreamChunk,
    estimate_tokens,
)
from .config import ProviderConfig, RetryPolicy
from .intelligence import (
    BudgetLedger,
    CircuitBreaker,
    ModelPricing,
    PricingCatalog,
    ProviderPerformanceTracker,
    UsageRecord,
    money_str,
    quantize_cost,
    scope_key,
    to_decimal,
)
from .rate_limiter import AdaptiveModelRateLimiter
from .registry import ProviderRegistry
from .retry import run_with_retries


def _non_negative_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _non_negative_cost(value: object) -> float | None:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(float(value))
        or value < 0
    ):
        return None
    return float(value)


def _request_agent_id(request: ModelRequest) -> str | None:
    metadata = request.metadata
    if not isinstance(metadata, dict):
        return None
    value = metadata.get("agent_id")
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


_SCOPE_FIELDS: tuple[tuple[str, str], ...] = (
    ("agent_id", "agent"),
    ("task_id", "task"),
    ("role", "role"),
    ("supervisor_id", "supervisor"),
    ("coordination_id", "coordination"),
    ("mission_id", "mission"),
)


def _request_scopes(request: ModelRequest, provider: str) -> tuple[str, ...]:
    """Budget scope keys for one call: provider plus any identifiers in metadata.

    Identifiers that are not safe scope identifiers are skipped (never truncated).
    """
    keys: list[str] = []
    metadata = request.metadata if isinstance(request.metadata, dict) else {}
    for field_name, kind in _SCOPE_FIELDS:
        value = metadata.get(field_name)
        if isinstance(value, str) and value.strip():
            try:
                keys.append(scope_key(kind, value.strip()))
            except ValueError:
                continue
    with contextlib.suppress(ValueError):
        keys.append(scope_key("provider", provider))
    return tuple(sorted(set(keys)))


@dataclass(frozen=True, slots=True)
class _Settlement:
    """Normalised, labelled outcome of one provider call (for ledger and response)."""

    usage: ModelUsage
    usage_source: str
    pricing_version: str | None
    pricing_status: str
    cost_status: str
    cost_known: bool
    estimated_cost: Decimal | None
    actual_cost: Decimal | None
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int
    total_tokens: int

    def commit_kwargs(self, request: ModelRequest, provider: str, model: str) -> dict[str, Any]:
        return {
            "actual_tokens": self.total_tokens,
            "actual_input_tokens": self.input_tokens,
            "actual_output_tokens": self.output_tokens,
            "actual_cost_usd": self.actual_cost,
            "estimated_cost_usd": self.estimated_cost,
            "cost_known": self.cost_known,
            "cached_input_tokens": self.cached_input_tokens,
            "usage_source": self.usage_source,
            "pricing_version": self.pricing_version,
            "pricing_status": self.pricing_status,
            "scopes": _request_scopes(request, provider),
            "provider": provider,
            "model": model,
            "usage_record": UsageRecord(
                request_id=request.request_id,
                provider=provider,
                model=model,
                input_tokens=self.input_tokens,
                output_tokens=self.output_tokens,
                cached_input_tokens=self.cached_input_tokens,
                total_tokens=self.total_tokens,
                pricing_version=self.pricing_version,
                estimated_cost_usd=float(self.estimated_cost)
                if self.estimated_cost is not None
                else None,
                actual_cost_usd=float(self.actual_cost) if self.actual_cost is not None else None,
                cost_known=self.cost_known,
                cost_status=self.cost_status,
                agent_id=_request_agent_id(request),
                usage_source=self.usage_source,
                pricing_status=self.pricing_status,
                scopes=_request_scopes(request, provider),
                estimated_cost_decimal=money_str(self.estimated_cost)
                if self.estimated_cost is not None
                else None,
                actual_cost_decimal=money_str(self.actual_cost)
                if self.actual_cost is not None
                else None,
            ),
        }


def _settle_usage(
    usage: ModelUsage,
    *,
    request: ModelRequest,
    provider: str,
    model: str,
    estimated_input_tokens: int,
    content: str,
    capabilities: Any | None,
    pricing: PricingCatalog,
) -> _Settlement:
    """Label and price one call's usage.

    Provider-reported counts are used as given and labelled ``provider``.  When the
    provider reports no counts, locally estimated counts are used and labelled
    ``estimated`` so they are never presented as provider-confirmed.  Cost comes
    from a provider-reported actual when present, else from the versioned catalog
    (or the model spec), else it is unknown.  Nothing is fabricated.
    """
    reported_in = _non_negative_int(usage.input_tokens)
    reported_out = _non_negative_int(usage.output_tokens)
    reported_total = _non_negative_int(usage.total_tokens)
    reported_cached = _non_negative_int(usage.cached_input_tokens)
    if reported_in or reported_out or reported_total:
        source = "estimated" if usage.usage_source == "estimated" else "provider"
        in_tok = reported_in
        out_tok = reported_out
        if reported_total > in_tok + out_tok:
            # Provider gave a total with no split: attribute the rest to output.
            out_tok = reported_total - in_tok
        total = in_tok + out_tok
    else:
        source = "estimated"
        in_tok = estimated_input_tokens
        out_tok = estimate_tokens(content) if content else 0
        total = in_tok + out_tok
    cached = min(reported_cached, in_tok)

    quote = pricing.price(
        provider,
        model,
        input_tokens=in_tok,
        output_tokens=out_tok,
        cached_input_tokens=cached,
        fallback_capabilities=capabilities,
    )
    supplied_actual = _non_negative_cost(usage.actual_cost_usd)
    supplied_estimate = _non_negative_cost(usage.estimated_cost_usd)
    actual: Decimal | None = None
    if supplied_actual is not None:
        actual = quantize_cost(to_decimal(supplied_actual, field="actual_cost_usd"))
    estimated: Decimal | None = quote.cost_usd
    pricing_status = quote.pricing_status
    pricing_version = quote.pricing_version
    if estimated is None and supplied_estimate is not None:
        estimated = quantize_cost(to_decimal(supplied_estimate, field="estimated_cost_usd"))
        pricing_status = "provider_reported"
        pricing_version = usage.pricing_version
    if actual is None:
        cost_status = "estimated" if estimated is not None else "unknown"
    else:
        cost_status = "actual_reported"
    cost_known = cost_status != "unknown"
    final_usage = ModelUsage(
        input_tokens=in_tok,
        output_tokens=out_tok,
        cached_input_tokens=cached,
        estimated_cost_usd=float(estimated) if estimated is not None else None,
        actual_cost_usd=float(actual) if actual is not None else None,
        pricing_version=pricing_version,
        usage_source=source,
    )
    return _Settlement(
        usage=final_usage,
        usage_source=source,
        pricing_version=pricing_version,
        pricing_status=pricing_status,
        cost_status=cost_status,
        cost_known=cost_known,
        estimated_cost=estimated,
        actual_cost=actual,
        input_tokens=in_tok,
        output_tokens=out_tok,
        cached_input_tokens=cached,
        total_tokens=total,
    )


@dataclass(frozen=True, slots=True)
class FallbackPolicy:
    """Explicit fallback configuration.  Empty by default — no silent substitution."""

    candidates: tuple[tuple[str, str], ...] = ()

    @classmethod
    def from_pairs(
        cls, pairs: list[tuple[str, str]] | tuple[tuple[str, str], ...]
    ) -> FallbackPolicy:
        seen: list[tuple[str, str]] = []
        for provider, model in pairs:
            if provider and model and (provider, model) not in seen:
                seen.append((provider, model))
        return cls(candidates=tuple(seen))

    def to_dict(self) -> dict[str, Any]:
        return {"candidates": [{"provider": p, "model": m} for p, m in self.candidates]}


@dataclass(frozen=True, slots=True)
class RouteConstraints:
    """Per-request limits checked during planning, before any provider is called.

    ``max_estimated_cost_usd`` is compared with a pre-call estimate (declared input tokens plus
    the requested output cap, priced with the model's declared rates). A candidate whose price
    is not declared cannot be checked against a cap, so it is rejected with ``pricing_unknown``
    instead of being assumed affordable.
    """

    max_estimated_cost_usd: Decimal | None = None
    require_known_pricing: bool = False

    @property
    def prices_matter(self) -> bool:
        return self.max_estimated_cost_usd is not None or self.require_known_pricing


@dataclass(frozen=True, slots=True)
class CandidateEvaluation:
    provider: str
    model: str
    source: str  # "requested" | "agent_preference" | "default" | "fallback"
    compatible: bool
    reasons: tuple[str, ...] = ()
    #: Pre-call cost estimate as a decimal string, when constraints asked for one.
    estimated_cost_usd: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "source": self.source,
            "compatible": self.compatible,
            "reasons": list(self.reasons),
            "estimated_cost_usd": self.estimated_cost_usd,
        }


@dataclass(frozen=True, slots=True)
class RoutingDecision:
    request_id: str
    provider: str
    model: str
    source: str
    explanation: str
    candidates: tuple[CandidateEvaluation, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "provider": self.provider,
            "model": self.model,
            "source": self.source,
            "explanation": self.explanation,
            "candidates": [c.to_dict() for c in self.candidates],
        }


@dataclass(frozen=True, slots=True)
class RoutedResult:
    response: ModelResponse
    decision: RoutingDecision
    attempts: int
    retries: int
    cost_estimate_usd: float | None
    actual_cost_usd: float | None = None
    cost_status: str = "unknown"
    pricing_version: str | None = None
    # Candidate providers actually attempted, in order (primary first).  When a
    # fallback served the request, ``decision`` names the fallback and
    # ``attempted`` shows which candidates failed before it.
    attempted: tuple[tuple[str, str], ...] = ()


@dataclass(slots=True)
class RoutedStream:
    decision: RoutingDecision
    attempts: int
    retries: int


class ModelRouter:
    def __init__(
        self,
        registry: ProviderRegistry,
        *,
        default_provider: str | None = None,
        default_model: str | None = None,
        fallback: FallbackPolicy | None = None,
        retry_policy: RetryPolicy | None = None,
        logger: JsonLogger | None = None,
        sleep: Callable[[float], None] = time.sleep,
        allow_stream_fallback: bool = True,
        circuit_breaker: CircuitBreaker | None = None,
        budget_ledger: BudgetLedger | None = None,
        performance_tracker: ProviderPerformanceTracker | None = None,
        pricing_catalog: PricingCatalog | None = None,
        rate_limiter: AdaptiveModelRateLimiter | None = None,
    ) -> None:
        self._registry = registry
        self._default_provider = default_provider
        self._default_model = default_model
        self._fallback = fallback or FallbackPolicy()
        self._retry_policy = retry_policy or RetryPolicy()
        self._log = logger or get_logger("agent_core.router")
        self._sleep = sleep
        self._allow_stream_fallback = allow_stream_fallback
        self._circuit_breaker = circuit_breaker
        self._budget_ledger = budget_ledger
        self._performance_tracker = performance_tracker
        self._pricing = pricing_catalog or PricingCatalog()
        self._rate_limiter = rate_limiter

    # -- configuration accessors ---------------------------------------------
    @property
    def fallback(self) -> FallbackPolicy:
        return self._fallback

    @property
    def retry_policy(self) -> RetryPolicy:
        return self._retry_policy

    @property
    def rate_limiter(self) -> AdaptiveModelRateLimiter | None:
        """Optional per-model AIMD rate limiter wired into the router."""
        return self._rate_limiter

    @property
    def budget_ledger(self) -> BudgetLedger | None:
        """The ledger that owns routed-call reservations, when configured."""
        return self._budget_ledger

    @property
    def defaults(self) -> tuple[str | None, str | None]:
        return self._default_provider, self._default_model

    def _model_spec(self, provider: str, model: str) -> ModelSpec | None:
        try:
            return next(
                (spec for spec in self._registry.models(provider) if spec.name == model),
                None,
            )
        except Exception:
            return None

    # -- routing (pure) --------------------------------------------------------
    def _provider_default_model(self, provider: str) -> str | None:
        """The configured (or first exposed) model of a provider, when it exists."""
        try:
            config = self._registry.config(provider)
        except Exception:
            config = None
        if config is not None and config.default_model:
            return config.default_model
        try:
            models = self._registry.models(provider)
        except Exception:
            models = ()
        if models:
            return models[0].name
        return None

    def _auto_default_provider(self) -> str | None:
        """Registry-aware default provider when none is configured.

        A usable default exists only when it is unambiguous: an explicitly
        registered ``mock`` provider (the offline default) or a single
        registered provider.  Two or more non-mock providers without a
        configured default stay an explicit routing error instead of silently
        picking one.
        """
        try:
            names = self._registry.names()
        except Exception:
            return None
        if not names:
            return None
        if "mock" in names:
            return "mock"
        if len(names) == 1:
            return names[0]
        return None

    def _requested_identity(self, request: ModelRequest) -> tuple[str | None, str | None, str]:
        """Determine the (provider, model, source) the request asks for."""
        if request.provider and request.model:
            return request.provider, request.model, "requested"
        if request.model:
            return None, request.model, "requested"
        if request.provider and self._default_model:
            return request.provider, self._default_model, "default"
        if request.provider:
            # provider pinned, model unspecified: use that provider's default model
            model = self._provider_default_model(request.provider)
            if model is not None:
                return request.provider, model, "default"
            return None, None, "default"
        if self._default_provider and self._default_model:
            return self._default_provider, self._default_model, "default"
        if self._default_provider:
            model = self._provider_default_model(self._default_provider)
            if model is not None:
                return self._default_provider, model, "default"
            return None, None, "default"
        if self._default_model:
            # A default model without a provider is resolved across providers
            # exposing that exact model name.
            return None, self._default_model, "default"
        auto_provider = self._auto_default_provider()
        if auto_provider is not None:
            model = self._provider_default_model(auto_provider)
            if model is not None:
                return auto_provider, model, "default"
        return None, None, "default"

    def _candidate_list(
        self,
        request: ModelRequest,
        extra_fallback: tuple[tuple[str, str], ...] = (),
    ) -> list[tuple[str, str, str]]:
        provider, model, source = self._requested_identity(request)
        candidates: list[tuple[str, str, str]] = []
        seen: set[tuple[str, str]] = set()

        def add(p: str | None, m: str | None, src: str) -> None:
            if not p or not m:
                return
            key = (p, m)
            if key in seen:
                return
            seen.add(key)
            candidates.append((p, m, src))

        if provider is not None and model is not None:
            add(provider, model, source)
        elif model is not None:
            # Model requested without a provider: consider every provider that
            # exposes that exact model name (never a different model).
            for name in self._registry.names():
                try:
                    models = self._registry.models(name)
                except Exception:
                    continue
                if any(spec.name == model for spec in models):
                    add(name, model, source)
        for fb_provider, fb_model in self._fallback.candidates:
            add(fb_provider, fb_model, "fallback")
        # A request's own chain is explicit too: it is only tried after the requested model.
        for fb_provider, fb_model in extra_fallback:
            add(fb_provider, fb_model, "fallback")
        return candidates

    def _evaluate(
        self,
        provider: str,
        model: str,
        request: ModelRequest,
        constraints: RouteConstraints | None = None,
    ) -> list[str]:
        """Return the list of reasons this candidate cannot serve the request."""
        reasons: list[str] = []
        try:
            config = self._registry.config(provider)
        except Exception:
            return ["provider_not_registered"]
        if not self._registry.has(provider):
            return ["provider_not_registered"]
        health = self._registry.health(provider)
        if not health.available:
            reasons.append(f"provider_unavailable:{health.unavailable_reason or health.status}")
        if self._circuit_breaker is not None and not self._circuit_breaker.allow_request(provider):
            reasons.append("circuit_breaker_open")
        caps: ModelCapabilities | None = None
        try:
            caps = self._registry.capabilities(provider, model)
        except Exception:
            caps = None
        if caps is None:
            reasons.append("model_not_found")
            return reasons
        missing = caps.missing(request.requirements)
        reasons.extend(f"missing_capability:{m}" for m in missing)
        if request.max_output_tokens > caps.max_output_tokens:
            reasons.append(
                f"max_output_tokens_exceeds_model_limit:{request.max_output_tokens}>{caps.max_output_tokens}"
            )
        if constraints is not None and constraints.prices_matter:
            reasons.extend(
                self._cost_reasons(caps, request, constraints, provider=provider, model=model)
            )
        _ = config
        return reasons

    def _catalog_pricing(self, provider: str, model: str) -> ModelPricing | None:
        cleaned_model = model[len("models/") :] if model.startswith("models/") else model
        return self._pricing.get_pricing(provider, cleaned_model)

    @staticmethod
    def _estimate_cost(
        caps: ModelCapabilities,
        request: ModelRequest,
        *,
        pricing: ModelPricing | None = None,
    ) -> Decimal | None:
        """Pre-call estimate from declared rates or catalog pricing. ``None`` when unknown."""
        if caps.input_cost_per_1k_tokens is not None and caps.output_cost_per_1k_tokens is not None:
            rate_in = to_decimal(caps.input_cost_per_1k_tokens, field="input_cost_per_1k_tokens")
            rate_out = to_decimal(caps.output_cost_per_1k_tokens, field="output_cost_per_1k_tokens")
        elif pricing is not None:
            rate_in = pricing.input_per_1k_usd
            rate_out = pricing.output_per_1k_usd
        else:
            return None
        total = (
            Decimal(request.estimated_input_tokens()) * rate_in
            + Decimal(request.max_output_tokens) * rate_out
        ) / Decimal(1000)
        return quantize_cost(total)

    def _cost_reasons(
        self,
        caps: ModelCapabilities,
        request: ModelRequest,
        constraints: RouteConstraints,
        *,
        provider: str | None = None,
        model: str | None = None,
    ) -> list[str]:
        pricing = (
            self._catalog_pricing(provider, model)
            if provider is not None and model is not None
            else None
        )
        estimate = self._estimate_cost(caps, request, pricing=pricing)
        if estimate is None:
            return ["pricing_unknown"]
        limit = constraints.max_estimated_cost_usd
        if limit is not None and estimate > limit:
            return [f"estimated_cost_exceeds_limit:{money_str(estimate)}>{money_str(limit)}"]
        return []

    def plan(
        self,
        request: ModelRequest,
        *,
        fallback: tuple[tuple[str, str], ...] = (),
        constraints: RouteConstraints | None = None,
    ) -> RoutingDecision:
        """Compute the routing decision without calling any provider.

        Order: the requested model, then the configured fallback chain, then ``fallback`` (this
        request's explicit chain). ``constraints`` adds cost checks per candidate. Calling
        without them behaves exactly as before.
        """
        evaluations: list[CandidateEvaluation] = []
        for provider, model, source in self._candidate_list(request, fallback):
            reasons = self._evaluate(provider, model, request, constraints)
            estimate: str | None = None
            if constraints is not None and constraints.prices_matter:
                try:
                    caps = self._registry.capabilities(provider, model)
                except Exception:
                    caps = None
                if caps is not None:
                    value = self._estimate_cost(
                        caps,
                        request,
                        pricing=self._catalog_pricing(provider, model),
                    )
                    estimate = None if value is None else money_str(value)
            evaluations.append(
                CandidateEvaluation(
                    provider=provider,
                    model=model,
                    source=source,
                    compatible=not reasons,
                    reasons=tuple(reasons),
                    estimated_cost_usd=estimate,
                )
            )
        for evaluation in evaluations:
            if evaluation.compatible:
                skipped = [e for e in evaluations if not e.compatible]
                explanation = (
                    f"selected {evaluation.provider}/{evaluation.model} ({evaluation.source})"
                )
                if skipped:
                    explanation += "; skipped " + ", ".join(
                        f"{e.provider}/{e.model} ({'; '.join(e.reasons)})" for e in skipped
                    )
                return RoutingDecision(
                    request_id=request.request_id,
                    provider=evaluation.provider,
                    model=evaluation.model,
                    source=evaluation.source,
                    explanation=explanation,
                    candidates=tuple(evaluations),
                )
        # Nothing compatible: decide which explicit error best explains why.
        if not evaluations:
            if (
                self._default_provider is None
                and self._default_model is None
                and not (request.provider or request.model)
            ):
                message = "no provider or model was requested and no default is configured"
                details: dict[str, Any] = {"configured_providers": self._registry.names()}
                # If a model was requested without provider and no provider exposes it,
                # that is effectively "no compatible provider".
                raise NoCompatibleProviderError(message, details=details)
            message = "no compatible provider for the requested model"
            raise NoCompatibleProviderError(
                message,
                details={
                    "requested_provider": request.provider,
                    "requested_model": request.model,
                    "candidates": [e.to_dict() for e in evaluations],
                },
            )
        # If there is at least one candidate with a real model but capabilities
        # are the only problem, report UnsupportedCapabilityError (explicit).
        model_found = [e for e in evaluations if "model_not_found" not in e.reasons]
        capability_only = model_found and all(
            any(
                r.startswith("missing_capability:") or r.startswith("max_output_tokens")
                for r in e.reasons
            )
            and not any(
                r.startswith("provider_unavailable") or r == "provider_not_registered"
                for r in e.reasons
            )
            for e in model_found
        )
        details = {
            "requested_provider": request.provider,
            "requested_model": request.model,
            "candidates": [e.to_dict() for e in evaluations],
            "requirements": request.requirements.to_dict(),
        }
        if capability_only:
            raise UnsupportedCapabilityError(
                "no compatible model supports the required capabilities", details=details
            )
        raise NoCompatibleProviderError(
            "no compatible provider/model is currently available", details=details
        )

    # -- execution -----------------------------------------------------------
    def _log_decision(self, decision: RoutingDecision) -> None:
        self._log.info(
            "router.decision",
            request_id=decision.request_id,
            provider=decision.provider,
            model=decision.model,
            source=decision.source,
            explanation=decision.explanation,
            candidates=[c.to_dict() for c in decision.candidates],
        )

    def _policy_for(self, provider: str) -> RetryPolicy:
        try:
            config: ProviderConfig = self._registry.config(provider)
            return config.retry_policy()
        except Exception:
            return self._retry_policy

    def _log_budget_warnings(
        self, request: ModelRequest, warnings: tuple[dict[str, Any], ...]
    ) -> None:
        """Surface limits that are close to exhaustion (before any refusal)."""
        for warning in warnings:
            self._log.warning(
                "router.budget_warning",
                request_id=request.request_id,
                **warning,
            )

    def generate(self, request: ModelRequest, *, trace: TraceContext | None = None) -> RoutedResult:
        """Route, call the provider with bounded retries, and fall back explicitly."""
        decision = self.plan(request)
        self._log_decision(decision)
        compatible = [c for c in decision.candidates if c.compatible]
        # compatible order is preserved; the selected one is first.
        ordered = [
            c for c in compatible if (c.provider, c.model) == (decision.provider, decision.model)
        ] + [c for c in compatible if (c.provider, c.model) != (decision.provider, decision.model)]
        last_error: ProviderError | None = None
        total_attempts = 0
        total_retries = 0
        for index, candidate in enumerate(ordered):
            provider = self._registry.get(candidate.provider)
            pinned = request.with_route(candidate.provider, candidate.model)
            policy = self._policy_for(candidate.provider)

            attempts_used = {"n": 0}

            def counted(
                p: ModelProvider = provider,
                r: ModelRequest = pinned,
                counter: dict[str, int] = attempts_used,
                c: CandidateEvaluation = candidate,
            ) -> ModelResponse:
                counter["n"] += 1
                if self._rate_limiter is not None:
                    self._rate_limiter.acquire(c.provider, c.model)
                return p.generate(r)

            def on_retry(
                attempt: int, delay: float, exc: BaseException, c: CandidateEvaluation = candidate
            ) -> None:
                self._log.warning(
                    "router.retry",
                    request_id=request.request_id,
                    provider=c.provider,
                    model=c.model,
                    attempt=attempt,
                    delay_seconds=delay,
                    error_code=getattr(exc, "code", None),
                    classification=getattr(exc, "classification", None),
                )
                # Only failures that will be retried arrive here; the final failure is
                # recorded by the ProviderError handler below, so each one counts once.
                if self._rate_limiter is not None:
                    self._rate_limiter.record_error(c.provider, c.model, exc)

            span_cm = (
                trace.span(
                    "model.generate",
                    provider=candidate.provider,
                    model=candidate.model,
                    request_id=request.request_id,
                )
                if trace is not None
                else _NullSpan()
            )
            res_id = request.request_id
            t_start = time.perf_counter()
            provider_succeeded = False
            spec_obj = self._model_spec(candidate.provider, candidate.model)
            model_caps = spec_obj.capabilities if spec_obj is not None else None
            est_in_tokens = request.estimated_input_tokens()
            est_out_tokens = max(1, _non_negative_int(request.max_output_tokens) or 256)
            quote = self._pricing.price(
                candidate.provider,
                candidate.model,
                input_tokens=est_in_tokens,
                output_tokens=est_out_tokens,
                fallback_capabilities=model_caps,
            )
            if self._budget_ledger is not None:
                # Raises BudgetExceededError before any provider call when a limit is hit.
                warnings = self._budget_ledger.reserve(
                    res_id,
                    tokens=est_in_tokens + est_out_tokens,
                    input_tokens=est_in_tokens,
                    output_tokens=est_out_tokens,
                    cost_usd=quote.cost_usd,
                    cost_known=quote.known,
                    scopes=_request_scopes(request, candidate.provider),
                    provider=candidate.provider,
                    model=candidate.model,
                )
                self._log_budget_warnings(request, warnings)
            try:
                with span_cm:
                    response, outcome = run_with_retries(
                        counted,
                        policy=policy,
                        idempotent=True,  # model generation is side-effect free / idempotent
                        sleep=self._sleep,
                        on_retry=on_retry,
                    )
                provider_succeeded = True
                lat_ms = (time.perf_counter() - t_start) * 1000.0
                if self._rate_limiter is not None:
                    self._rate_limiter.record_success(candidate.provider, candidate.model)
                if self._circuit_breaker is not None:
                    self._circuit_breaker.record_success(candidate.provider)
                if self._performance_tracker is not None:
                    self._performance_tracker.record(
                        f"{candidate.provider}:{candidate.model}",
                        succeeded=True,
                        latency_ms=lat_ms,
                    )
                settled = _settle_usage(
                    response.usage,
                    request=request,
                    provider=candidate.provider,
                    model=candidate.model,
                    estimated_input_tokens=est_in_tokens,
                    content=response.content,
                    capabilities=model_caps,
                    pricing=self._pricing,
                )
                response = replace(response, usage=settled.usage)
                pricing_version = settled.pricing_version
                if self._budget_ledger is not None:
                    self._budget_ledger.commit(
                        res_id,
                        **settled.commit_kwargs(request, candidate.provider, candidate.model),
                    )
            except ProviderError as exc:
                lat_ms = (time.perf_counter() - t_start) * 1000.0
                will_fallback = index < len(ordered) - 1 and exc.fallback_eligible
                if self._budget_ledger is not None:
                    if provider_succeeded or (
                        isinstance(exc, ProviderTimeoutError) and not will_fallback
                    ):
                        self._budget_ledger.mark_uncertain(res_id)
                    else:
                        self._budget_ledger.release(res_id)
                if self._rate_limiter is not None:
                    self._rate_limiter.record_error(candidate.provider, candidate.model, exc)
                if self._circuit_breaker is not None:
                    self._circuit_breaker.record_failure(candidate.provider)
                if self._performance_tracker is not None:
                    self._performance_tracker.record(
                        f"{candidate.provider}:{candidate.model}",
                        succeeded=False,
                        latency_ms=lat_ms,
                    )
                used = max(1, attempts_used["n"])
                total_attempts += used
                total_retries += max(0, used - 1)
                # Attach attempt metadata so callers (runtime/persistence) can
                # record retry counts without re-deriving them.
                exc.details.setdefault("attempts", used)
                exc.details.setdefault("retries", max(0, used - 1))
                exc.details.setdefault(
                    "attempted_candidates",
                    [[c.provider, c.model] for c in ordered[: index + 1]],
                )
                self._registry.record_failure(
                    candidate.provider,
                    error=f"{exc.code}: {exc.message}",
                    cooldown=bool(exc.retryable or exc.fallback_eligible),
                )
                self._log.warning(
                    "router.provider_failure",
                    request_id=request.request_id,
                    provider=candidate.provider,
                    model=candidate.model,
                    error_code=exc.code,
                    classification=exc.classification,
                    attempts=used,
                    fallback_eligible=exc.fallback_eligible,
                )
                last_error = exc
                has_next = index < len(ordered) - 1
                if has_next and exc.fallback_eligible:
                    continue
                raise
            except BaseException:
                if self._budget_ledger is not None:
                    if provider_succeeded:
                        self._budget_ledger.mark_uncertain(res_id)
                    else:
                        self._budget_ledger.release(res_id)
                raise
            self._registry.record_success(candidate.provider, latency_ms=response.latency_ms)
            self._log.info(
                "router.provider_success",
                request_id=request.request_id,
                provider=candidate.provider,
                model=candidate.model,
                finish_reason=response.finish_reason,
                latency_ms=round(response.latency_ms, 3),
                usage=response.usage.to_dict(),
                attempts=outcome.attempts,
                retries=outcome.retries,
            )
            total_attempts += outcome.attempts
            total_retries += outcome.retries
            serving = decision
            if (candidate.provider, candidate.model) != (decision.provider, decision.model):
                # Explicit fallback served the request: the reported decision
                # names the provider that actually handled it, and the
                # explanation records the substitution (never silent).
                skipped = [
                    f"{e.provider}/{e.model}"
                    for e in decision.candidates
                    if e.compatible
                    and (e.provider, e.model) != (candidate.provider, candidate.model)
                ]
                explanation = (
                    f"selected {candidate.provider}/{candidate.model} (fallback; earlier "
                    f"candidate(s) failed: " + "; ".join(skipped) + ")"
                )
                serving = RoutingDecision(
                    request_id=decision.request_id,
                    provider=candidate.provider,
                    model=candidate.model,
                    source="fallback",
                    explanation=explanation,
                    candidates=decision.candidates,
                )
            return RoutedResult(
                response=response,
                decision=serving,
                attempts=total_attempts,
                retries=total_retries,
                cost_estimate_usd=settled.usage.estimated_cost_usd,
                actual_cost_usd=settled.usage.actual_cost_usd,
                cost_status=settled.cost_status,
                pricing_version=pricing_version,
                attempted=tuple((c.provider, c.model) for c in ordered[: index + 1]),
            )
        assert last_error is not None  # pragma: no cover - loop always returns or raises
        raise last_error

    def stream(
        self, request: ModelRequest, *, trace: TraceContext | None = None
    ) -> tuple[Iterator[StreamChunk], RoutedStream]:
        """Route and stream.  Returns the chunk iterator plus routing metadata.

        A fallback candidate is attempted only when the preceding candidate
        fails *before* it produced any output and the error is
        fallback-eligible (the same rule as :meth:`generate`), and only when
        ``allow_stream_fallback`` is enabled.  A failure after partial output
        is never rerouted: it is raised as ``ProviderStreamError`` so partial
        output cannot be silently duplicated.
        """
        decision = self.plan(request)
        self._log_decision(decision)
        compatible = [c for c in decision.candidates if c.compatible]
        ordered = [
            c for c in compatible if (c.provider, c.model) == (decision.provider, decision.model)
        ] + [c for c in compatible if (c.provider, c.model) != (decision.provider, decision.model)]
        if not ordered:
            raise NoCompatibleProviderError(
                "no compatible provider/model is currently available",
                details={"candidates": [c.to_dict() for c in decision.candidates]},
            )
        started = time.perf_counter()
        meta = RoutedStream(decision=decision, attempts=0, retries=0)

        def chunk_iter() -> Iterator[StreamChunk]:
            last_error: ProviderError | None = None
            for index, candidate in enumerate(ordered):
                provider = self._registry.get(candidate.provider)
                pinned = request.with_route(candidate.provider, candidate.model)
                emitted = False
                stream_started = False
                release_on_exit = True
                collected: list[str] = []
                final: ModelResponse | None = None
                estimated_input_tokens = request.estimated_input_tokens()
                estimated_output_tokens = max(
                    1, _non_negative_int(request.max_output_tokens) or 256
                )
                meta.attempts = index + 1
                try:
                    model_spec = self._model_spec(candidate.provider, candidate.model)
                    model_caps = model_spec.capabilities if model_spec is not None else None
                    quote = self._pricing.price(
                        candidate.provider,
                        candidate.model,
                        input_tokens=estimated_input_tokens,
                        output_tokens=estimated_output_tokens,
                        fallback_capabilities=model_caps,
                    )
                    if self._budget_ledger is not None:
                        # Raises BudgetExceededError before the stream opens.
                        warnings = self._budget_ledger.reserve(
                            request.request_id,
                            tokens=estimated_input_tokens + estimated_output_tokens,
                            input_tokens=estimated_input_tokens,
                            output_tokens=estimated_output_tokens,
                            cost_usd=quote.cost_usd,
                            cost_known=quote.known,
                            scopes=_request_scopes(request, candidate.provider),
                            provider=candidate.provider,
                            model=candidate.model,
                        )
                        self._log_budget_warnings(request, warnings)
                    stream_started = True
                    if self._rate_limiter is not None:
                        self._rate_limiter.acquire(candidate.provider, candidate.model)
                    for chunk in provider.stream(pinned):
                        if chunk.done:
                            final = chunk.response
                            break
                        if chunk.delta:
                            emitted = True
                            collected.append(chunk.delta)
                        yield chunk

                    if final is None:
                        content = "".join(collected)
                        final = ModelResponse(
                            request_id=request.request_id,
                            provider=candidate.provider,
                            model=candidate.model,
                            content=content,
                            finish_reason="stop",
                            latency_ms=(time.perf_counter() - started) * 1000.0,
                            streamed=True,
                        )
                    settled = _settle_usage(
                        final.usage,
                        request=request,
                        provider=candidate.provider,
                        model=candidate.model,
                        estimated_input_tokens=estimated_input_tokens,
                        content=final.content,
                        capabilities=model_caps,
                        pricing=self._pricing,
                    )
                    final = replace(final, streamed=True, usage=settled.usage)
                    if self._budget_ledger is not None:
                        self._budget_ledger.commit(
                            request.request_id,
                            **settled.commit_kwargs(request, candidate.provider, candidate.model),
                        )
                    release_on_exit = False
                    if self._rate_limiter is not None:
                        self._rate_limiter.record_success(candidate.provider, candidate.model)
                    self._registry.record_success(candidate.provider, latency_ms=final.latency_ms)
                    self._log.info(
                        "router.provider_success",
                        request_id=request.request_id,
                        provider=candidate.provider,
                        model=candidate.model,
                        finish_reason=final.finish_reason,
                        latency_ms=round(final.latency_ms, 3),
                        usage=final.usage.to_dict(),
                        attempts=index + 1,
                        retries=0,
                        streamed=True,
                    )
                    serving = decision
                    if (candidate.provider, candidate.model) != (
                        decision.provider,
                        decision.model,
                    ):
                        skipped = [
                            f"{e.provider}/{e.model}"
                            for e in decision.candidates
                            if e.compatible
                            and (e.provider, e.model) != (candidate.provider, candidate.model)
                        ]
                        explanation = (
                            f"selected {candidate.provider}/{candidate.model} (fallback; earlier "
                            f"candidate(s) failed: " + "; ".join(skipped) + ")"
                        )
                        serving = RoutingDecision(
                            request_id=decision.request_id,
                            provider=candidate.provider,
                            model=candidate.model,
                            source="fallback",
                            explanation=explanation,
                            candidates=decision.candidates,
                        )
                    meta.decision = serving
                    yield StreamChunk(delta="", index=0, done=True, response=final)
                    return
                except ProviderStreamError as exc:
                    if self._budget_ledger is not None:
                        if emitted:
                            self._budget_ledger.mark_uncertain(request.request_id)
                            release_on_exit = False
                        else:
                            self._budget_ledger.release(request.request_id)
                            release_on_exit = False
                    self._registry.record_failure(
                        candidate.provider, error=f"{exc.code}: {exc.message}", cooldown=False
                    )
                    self._log.warning(
                        "router.stream_failure",
                        request_id=request.request_id,
                        provider=candidate.provider,
                        model=candidate.model,
                        error_code=exc.code,
                        partial_output=emitted,
                    )
                    raise
                except ProviderError as exc:
                    if self._rate_limiter is not None:
                        self._rate_limiter.record_error(candidate.provider, candidate.model, exc)
                    if self._budget_ledger is not None:
                        if emitted:
                            self._budget_ledger.mark_uncertain(request.request_id)
                            release_on_exit = False
                        else:
                            self._budget_ledger.release(request.request_id)
                            release_on_exit = False
                    self._registry.record_failure(
                        candidate.provider, error=f"{exc.code}: {exc.message}", cooldown=False
                    )
                    if emitted:
                        self._log.warning(
                            "router.stream_failure",
                            request_id=request.request_id,
                            provider=candidate.provider,
                            model=candidate.model,
                            error_code=exc.code,
                            partial_output=True,
                        )
                        raise ProviderStreamError(
                            "provider stream was interrupted after partial output",
                            provider=candidate.provider,
                            upstream_code=exc.details.get("upstream_code"),
                            cause=exc.message,
                            details={"partial_output": True},
                        ) from exc
                    has_next = index < len(ordered) - 1
                    if has_next and self._allow_stream_fallback and exc.fallback_eligible:
                        next_candidate = ordered[index + 1]
                        self._log.warning(
                            "router.stream_fallback",
                            request_id=request.request_id,
                            provider=candidate.provider,
                            model=candidate.model,
                            error_code=exc.code,
                            classification=exc.classification,
                            next_provider=next_candidate.provider,
                            next_model=next_candidate.model,
                        )
                        last_error = exc
                        continue
                    raise
                except GeneratorExit:
                    if self._budget_ledger is not None:
                        if stream_started:
                            self._budget_ledger.mark_uncertain(request.request_id)
                        else:
                            self._budget_ledger.release(request.request_id)
                        release_on_exit = False
                    raise
                except BaseException:
                    if self._budget_ledger is not None:
                        if stream_started:
                            self._budget_ledger.mark_uncertain(request.request_id)
                        else:
                            self._budget_ledger.release(request.request_id)
                        release_on_exit = False
                    raise
                finally:
                    if self._budget_ledger is not None and release_on_exit:
                        self._budget_ledger.release(request.request_id)
            assert last_error is not None  # pragma: no cover - last candidate raises
            raise last_error

        return chunk_iter(), meta


class _NullSpan:
    def __enter__(self) -> _NullSpan:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def set(self, **_: Any) -> _NullSpan:
        return self


__all__ = [
    "CandidateEvaluation",
    "FallbackPolicy",
    "ModelRouter",
    "RoutedResult",
    "RoutedStream",
    "RoutingDecision",
]


# Re-exported for convenience; keeps provider modules free of routing imports.
__all__ += ["ModelUsage", "ProviderInvalidResponseError"]
