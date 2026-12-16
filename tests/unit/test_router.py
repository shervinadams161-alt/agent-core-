"""Model router tests: deterministic routing, capability matching, explicit fallback."""

from __future__ import annotations

import pytest

from agent_core.clock import ManualClock
from agent_core.errors import (
    NoCompatibleProviderError,
    ProviderAuthenticationError,
    ProviderError,
    ProviderInvalidRequestError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    UnsupportedCapabilityError,
)
from agent_core.providers.base import (
    ModelCapabilities,
    ModelMessage,
    ModelProvider,
    ModelRequest,
    ModelRequirements,
    ModelResponse,
    ModelSpec,
    ModelUsage,
)
from agent_core.providers.config import ProviderConfig, RetryPolicy
from agent_core.providers.intelligence import BudgetLedger, BudgetLimits
from agent_core.providers.mock import MockProvider, MockScriptEntry
from agent_core.providers.registry import ProviderRegistry
from agent_core.providers.router import FallbackPolicy, ModelRouter

BACKUP_MODELS = (
    ModelSpec(
        name="backup-model",
        description="Backup test model",
        capabilities=ModelCapabilities(
            max_context_tokens=8192,
            max_output_tokens=1024,
            streaming=True,
            structured_output=True,
            tool_calls=True,
        ),
    ),
)


def _request(**overrides) -> ModelRequest:
    values = {
        "request_id": "req_route",
        "messages": (ModelMessage(role="user", content="hi"),),
        "model": "mock-fast",
    }
    values.update(overrides)
    return ModelRequest(**values)


def _registry(*providers: tuple[str, ModelProvider, ProviderConfig | None]) -> ProviderRegistry:
    registry = ProviderRegistry()
    for name, provider, config in providers:
        registry.register(
            provider,
            config or ProviderConfig(name=name, kind="mock", default_model="mock-fast"),
        )
    return registry


def _no_sleep(_: float) -> None:
    return None


class TestRoutingSelection:
    def test_explicit_requested_provider_and_model_is_used(self) -> None:
        primary = MockProvider()
        other = MockProvider(name="other", models=BACKUP_MODELS)
        registry = _registry(("mock", primary, None), ("other", other, None))
        router = ModelRouter(registry, sleep=_no_sleep)
        result = router.generate(_request(provider="other", model="backup-model"))
        assert result.decision.provider == "other"
        assert result.decision.model == "backup-model"
        assert result.decision.source == "requested"
        assert len(primary.calls) == 0 and len(other.calls) == 1
        assert "other/backup-model" in result.decision.explanation

    def test_default_provider_and_model_used_when_request_has_none(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(
            registry, default_provider="mock", default_model="mock-large", sleep=_no_sleep
        )
        decision = router.plan(_request(provider=None, model=None))
        assert decision.provider == "mock"
        assert decision.model == "mock-large"
        assert decision.source == "default"
        assert "(default)" in decision.explanation

    def test_model_name_resolves_provider_when_unique(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(registry, sleep=_no_sleep)
        decision = router.plan(_request(provider=None, model="mock-large"))
        assert decision.provider == "mock"
        assert decision.model == "mock-large"
        assert decision.source == "requested"

    def test_model_name_present_on_two_providers_picks_registration_order(self) -> None:
        first = MockProvider(name="first", models=BACKUP_MODELS)
        second = MockProvider(name="second", models=BACKUP_MODELS)
        registry = _registry(("first", first, None), ("second", second, None))
        router = ModelRouter(registry, sleep=_no_sleep)
        decision = router.plan(_request(provider=None, model="backup-model"))
        assert decision.provider == "first"
        assert [c.provider for c in decision.candidates] == ["first", "second"]

    def test_routing_explanation_lists_candidate_evaluations(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(registry, sleep=_no_sleep)
        decision = router.plan(_request())
        payload = decision.to_dict()
        assert payload["provider"] == "mock"
        assert payload["explanation"]
        assert payload["candidates"][0]["provider"] == "mock"
        assert payload["candidates"][0]["compatible"] is True

    def test_rejected_candidates_are_explained(self) -> None:
        provider = MockProvider()
        backup = MockProvider(name="backup", models=BACKUP_MODELS)
        registry = _registry(("mock", provider, None), ("backup", backup, None))
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            fallback=FallbackPolicy.from_pairs([("backup", "backup-model")]),
            sleep=_no_sleep,
        )
        # require streaming: mock-fast supports it, so ask for a capability no
        # candidate has to force the explicit error and inspect the reasons.
        with pytest.raises(UnsupportedCapabilityError) as info:
            router.plan(_request(requirements=ModelRequirements(min_context_tokens=10**9)))
        candidates = info.value.details["candidates"]
        assert {c["provider"] for c in candidates} == {"mock", "backup"}
        assert all(not c["compatible"] for c in candidates)
        assert any("missing_capability:max_context_tokens" in c["reasons"] for c in candidates)

    def test_unknown_provider_raises_no_compatible(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(registry, sleep=_no_sleep)
        with pytest.raises(NoCompatibleProviderError) as info:
            router.generate(_request(provider="ghost", model="mock-fast"))
        assert info.value.details["requested_provider"] == "ghost"
        assert info.value.code == "no_compatible_provider"
        assert len(provider.calls) == 0

    def test_unknown_model_raises_no_compatible(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(registry, sleep=_no_sleep)
        with pytest.raises(NoCompatibleProviderError) as info:
            router.generate(_request(model="nonexistent"))
        assert "no compatible provider" in info.value.message.lower()
        with pytest.raises(NoCompatibleProviderError):
            router.generate(_request(provider="mock", model="nonexistent"))

    def test_no_providers_and_no_defaults_raises_no_compatible(self) -> None:
        router = ModelRouter(ProviderRegistry(), sleep=_no_sleep)
        with pytest.raises(NoCompatibleProviderError) as info:
            router.generate(_request(provider=None, model=None))
        assert info.value.details["configured_providers"] == []

    def test_provider_pinned_without_model_uses_provider_default(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(registry, sleep=_no_sleep)
        decision = router.plan(_request(provider="mock", model=None))
        assert decision.provider == "mock"
        assert decision.model == "mock-fast"
        assert decision.source == "default"


class TestCapabilityMatching:
    def test_streaming_requirement_filters_incapable_model(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(registry, sleep=_no_sleep)
        with pytest.raises(UnsupportedCapabilityError) as info:
            router.plan(
                _request(
                    provider="mock",
                    model="mock-basic",
                    requirements=ModelRequirements(streaming=True),
                )
            )
        reasons = info.value.details["candidates"][0]["reasons"]
        assert "missing_capability:streaming" in reasons

    def test_context_window_requirement_reported(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(registry, sleep=_no_sleep)
        with pytest.raises(UnsupportedCapabilityError) as info:
            router.plan(
                _request(
                    provider="mock",
                    model="mock-basic",
                    requirements=ModelRequirements(min_context_tokens=5000),
                )
            )
        reasons = info.value.details["candidates"][0]["reasons"]
        assert "missing_capability:max_context_tokens" in reasons

    def test_output_token_requirement_filters(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(registry, sleep=_no_sleep)
        with pytest.raises(UnsupportedCapabilityError) as info:
            router.plan(_request(provider="mock", model="mock-basic", max_output_tokens=512))
        reasons = info.value.details["candidates"][0]["reasons"]
        assert any(r.startswith("max_output_tokens_exceeds_model_limit") for r in reasons)

    def test_capability_mismatch_and_not_found_are_distinguished(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(registry, sleep=_no_sleep)
        # Model exists but lacks tool calls -> UnsupportedCapabilityError.
        with pytest.raises(UnsupportedCapabilityError):
            router.plan(
                _request(
                    provider="mock",
                    model="mock-basic",
                    requirements=ModelRequirements(tool_calls=True),
                )
            )
        # Model does not exist anywhere -> NoCompatibleProviderError.
        with pytest.raises(NoCompatibleProviderError):
            router.plan(_request(provider="mock", model="mock-missing"))

    def test_supported_request_passes(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(registry, sleep=_no_sleep)
        decision = router.plan(
            _request(
                provider="mock",
                model="mock-fast",
                requirements=ModelRequirements(
                    streaming=True,
                    structured_output=True,
                    tool_calls=True,
                    min_context_tokens=1000,
                    min_output_tokens=100,
                ),
                max_output_tokens=1024,
            )
        )
        assert decision.provider == "mock" and decision.model == "mock-fast"


class TestFallback:
    def _pair(self) -> tuple[MockProvider, MockProvider, ModelRouter, ProviderRegistry]:
        primary = MockProvider()
        backup = MockProvider(name="backup", models=BACKUP_MODELS)
        registry = _registry(("mock", primary, None), ("backup", backup, None))
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            fallback=FallbackPolicy.from_pairs([("backup", "backup-model")]),
            sleep=_no_sleep,
        )
        return primary, backup, router, registry

    def test_explicit_fallback_used_when_primary_unavailable(self) -> None:
        _primary, backup, router, registry = self._pair()
        first = router.plan(_request(provider=None, model=None))
        assert first.provider == "mock"
        registry.record_failure("mock", error="down", cooldown=True)
        registry.record_failure("mock", error="down", cooldown=True)
        registry.record_failure("mock", error="down", cooldown=True)
        assert registry.health("mock").available is False
        decision = router.plan(_request(provider=None, model=None))
        assert decision.provider == "backup"
        assert decision.model == "backup-model"
        assert decision.source == "fallback"
        reasons = next(c for c in decision.candidates if c.provider == "mock").reasons
        assert any(r.startswith("provider_unavailable") for r in reasons)
        result = router.generate(_request(provider=None, model=None))
        assert result.decision.provider == "backup"
        assert result.decision.source == "fallback"
        assert result.attempted == (("backup", "backup-model"),)
        assert len(backup.calls) == 1

    def test_no_fallback_configured_means_no_silent_substitution(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(
            registry, default_provider="mock", default_model="mock-fast", sleep=_no_sleep
        )
        registry.record_failure("mock", error="down", cooldown=True)
        registry.record_failure("mock", error="down", cooldown=True)
        registry.record_failure("mock", error="down", cooldown=True)
        with pytest.raises(NoCompatibleProviderError) as info:
            router.generate(_request(provider=None, model=None))
        candidates = info.value.details["candidates"]
        assert candidates[0]["provider"] == "mock"
        assert any(r.startswith("provider_unavailable") for r in candidates[0]["reasons"])
        assert len(provider.calls) == 0

    def test_configured_fallback_not_used_when_primary_succeeds(self) -> None:
        primary, backup, router, _ = self._pair()
        result = router.generate(_request(provider=None, model=None))
        assert result.decision.provider == "mock"
        assert len(primary.calls) == 1
        assert len(backup.calls) == 0
        assert result.attempts == 1

    def test_fallback_policy_parses_strictly(self) -> None:
        policy = FallbackPolicy.from_pairs([("p2", "m2"), ("p3", "m3")])
        assert policy.candidates == (("p2", "m2"), ("p3", "m3"))
        assert policy.to_dict()["candidates"] == [
            {"provider": "p2", "model": "m2"},
            {"provider": "p3", "model": "m3"},
        ]
        empty = FallbackPolicy.from_pairs([])
        assert empty.candidates == ()


class TestRetryAndFallbackDuringGenerate:
    def test_retryable_error_is_retried_then_succeeds(self) -> None:
        provider = MockProvider(
            script=[
                ProviderRateLimitError("slow down", provider="mock"),
                ProviderTimeoutError("timed out", provider="mock"),
                MockScriptEntry(content="finally"),
            ]
        )
        registry = _registry(("mock", provider, None))
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            sleep=_no_sleep,
        )
        result = router.generate(_request(provider=None, model=None))
        assert result.attempts == 3
        assert result.retries == 2
        assert result.decision.provider == "mock"
        assert result.response.content == "finally"
        assert len(provider.calls) == 3

    def test_exhausted_retries_raise_normalized_error(self) -> None:
        provider = MockProvider(
            script=[ProviderUnavailableError("down", provider="mock") for _ in range(10)]
        )
        registry = _registry(("mock", provider, None))
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            sleep=_no_sleep,
        )
        with pytest.raises(ProviderUnavailableError) as info:
            router.generate(_request(provider=None, model=None))
        assert info.value.retryable is True
        assert info.value.details["provider"] == "mock"
        # Default provider RetryPolicy max_attempts=3.
        assert len(provider.calls) == 3

    def test_auth_error_not_retried_but_can_fall_back(self) -> None:
        primary = MockProvider(script=[ProviderAuthenticationError("bad key", provider="mock")])
        backup = MockProvider(name="backup", models=BACKUP_MODELS)
        registry = _registry(("mock", primary, None), ("backup", backup, None))
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            fallback=FallbackPolicy.from_pairs([("backup", "backup-model")]),
            sleep=_no_sleep,
        )
        result = router.generate(_request(provider=None, model=None))
        assert result.decision.provider == "backup"
        assert result.decision.source == "fallback"
        assert "fallback" in result.decision.explanation
        assert result.attempted == (("mock", "mock-fast"), ("backup", "backup-model"))
        assert len(primary.calls) == 1  # not retried
        assert len(backup.calls) == 1
        assert result.attempts == 2
        assert result.retries == 0

    def test_invalid_request_error_neither_retried_nor_fallback(self) -> None:
        primary = MockProvider(script=[ProviderInvalidRequestError("bad", provider="mock")])
        backup = MockProvider(name="backup", models=BACKUP_MODELS)
        registry = _registry(("mock", primary, None), ("backup", backup, None))
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            fallback=FallbackPolicy.from_pairs([("backup", "backup-model")]),
            sleep=_no_sleep,
        )
        with pytest.raises(ProviderInvalidRequestError):
            router.generate(_request(provider=None, model=None))
        assert len(primary.calls) == 1
        assert len(backup.calls) == 0

    def test_fallback_attempted_on_retryable_failure_if_primary_exhausted(self) -> None:
        primary = MockProvider(
            script=[ProviderUnavailableError("down", provider="mock") for _ in range(10)]
        )
        backup = MockProvider(name="backup", models=BACKUP_MODELS)
        registry = _registry(("mock", primary, None), ("backup", backup, None))
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            fallback=FallbackPolicy.from_pairs([("backup", "backup-model")]),
            sleep=_no_sleep,
        )
        result = router.generate(_request(provider=None, model=None))
        assert result.decision.provider == "backup"
        assert result.decision.source == "fallback"
        assert result.attempted == (("mock", "mock-fast"), ("backup", "backup-model"))
        assert len(primary.calls) == 3
        assert result.attempts == 4
        assert result.retries == 2

    def test_health_records_success_and_failure(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(
            registry, default_provider="mock", default_model="mock-fast", sleep=_no_sleep
        )
        router.generate(_request(provider=None, model=None))
        health = registry.health("mock")
        assert health.status == "healthy"
        assert health.last_success_at is not None

    def test_repeated_failures_trigger_cooldown_then_recover(self) -> None:
        clock = ManualClock()
        config = ProviderConfig(
            name="mock",
            kind="mock",
            default_model="mock-fast",
            failure_threshold=2,
            cooldown_seconds=30,
            max_retries=0,
        )
        failed = MockProvider(
            script=[ProviderUnavailableError("x", provider="mock") for _ in range(5)]
        )
        registry = ProviderRegistry(clock=clock)
        registry.register(failed, config)
        router = ModelRouter(
            registry, default_provider="mock", default_model="mock-fast", sleep=_no_sleep
        )
        with pytest.raises(ProviderError):
            router.generate(_request(provider=None, model=None))
        assert registry.health("mock").status == "degraded"
        assert registry.health("mock").available is True
        with pytest.raises(ProviderError):
            router.generate(_request(provider=None, model=None))
        # second failure reached the threshold -> cooldown
        assert registry.health("mock").status == "unavailable"
        assert registry.health("mock").available is False
        with pytest.raises(NoCompatibleProviderError):
            router.plan(_request(provider=None, model=None))
        clock.advance(31)
        healed = registry.health("mock")
        assert healed.status == "degraded"
        assert healed.available is True

    def test_request_id_and_routing_metadata_in_result(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(
            registry, default_provider="mock", default_model="mock-fast", sleep=_no_sleep
        )
        result = router.generate(_request(provider=None, model=None))
        assert result.response.request_id == "req_route"
        assert result.decision.to_dict()["provider"] == "mock"
        assert result.decision.to_dict()["request_id"] == "req_route"
        assert result.cost_estimate_usd is not None  # mock-fast has pricing metadata
        assert isinstance(result.attempts, int)

    def test_router_uses_provider_retry_policy_when_configured(self) -> None:
        provider = MockProvider(
            script=[ProviderUnavailableError("down", provider="mock") for _ in range(10)]
        )
        config = ProviderConfig(
            name="mock",
            kind="mock",
            default_model="mock-fast",
            max_retries=1,
            retry_base_delay_seconds=0,
        )
        registry = _registry(("mock", provider, config))
        router = ModelRouter(
            registry, default_provider="mock", default_model="mock-fast", sleep=_no_sleep
        )
        with pytest.raises(ProviderUnavailableError):
            router.generate(_request(provider=None, model=None))
        assert len(provider.calls) == 2  # 1 retry => 2 attempts

    def test_provider_config_retry_policy_takes_precedence(self) -> None:
        provider = MockProvider(
            script=[ProviderUnavailableError("down", provider="mock") for _ in range(10)]
        )
        config = ProviderConfig(
            name="mock",
            kind="mock",
            default_model="mock-fast",
            max_retries=3,
            retry_base_delay_seconds=0,
        )
        registry = _registry(("mock", provider, config))
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            retry_policy=RetryPolicy(max_attempts=1),
            sleep=_no_sleep,
        )
        with pytest.raises(ProviderUnavailableError):
            router.generate(_request(provider=None, model=None))
        assert len(provider.calls) == 4  # provider config wins: 3 retries = 4 attempts


class TestStreaming:
    def test_stream_uses_compatible_candidate(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(
            registry, default_provider="mock", default_model="mock-fast", sleep=_no_sleep
        )
        chunks_iter, meta = router.stream(_request(provider=None, model=None))
        chunks = list(chunks_iter)
        assert chunks[-1].done is True
        assert chunks[-1].response is not None
        assert chunks[-1].response.streamed is True
        assert meta.decision.provider == "mock"
        assert meta.attempts == 1

    def test_stream_settles_estimated_usage_in_the_budget_ledger(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        ledger = BudgetLedger(BudgetLimits(max_tokens=10_000, max_cost_usd=10))
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            budget_ledger=ledger,
            sleep=_no_sleep,
        )

        chunks_iter, _meta = router.stream(
            _request(
                provider=None,
                model=None,
                metadata={"agent_id": "agent-stream-usage"},
            )
        )
        assert ledger.snapshot().reserved_tokens == 0
        chunks = list(chunks_iter)
        assert chunks[-1].response is not None
        snapshot = ledger.snapshot()
        assert snapshot.reserved_tokens == 0
        assert snapshot.used_tokens > 0
        record = ledger.usage_records()[-1]
        assert record.cost_status == "estimated"
        assert record.actual_cost_usd is None
        assert record.estimated_cost_usd is not None
        assert record.pricing_version == "model_spec"
        assert record.agent_id == "agent-stream-usage"

    def test_generate_estimates_tokens_when_provider_omits_usage(self) -> None:
        class NoUsageProvider(MockProvider):
            def generate(self, request):  # type: ignore[override]
                return ModelResponse(
                    request_id=request.request_id,
                    provider=self.name,
                    model=request.model or "mock-fast",
                    content="some generated content",
                    usage=ModelUsage(),
                )

        provider = NoUsageProvider()
        registry = _registry(("mock", provider, None))
        ledger = BudgetLedger(BudgetLimits(max_tokens=10_000, max_cost_usd=10))
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            budget_ledger=ledger,
            sleep=_no_sleep,
        )

        result = router.generate(
            _request(
                provider=None,
                model=None,
                metadata={"agent_id": "agent-generate-usage"},
            )
        )
        record = ledger.usage_records()[-1]
        assert result.response.usage.input_tokens > 0
        assert result.response.usage.output_tokens > 0
        assert record.total_tokens > 0
        assert record.cost_status == "estimated"
        assert record.actual_cost_usd is None
        assert record.estimated_cost_usd is not None
        assert record.agent_id == "agent-generate-usage"

    def test_provider_reported_zero_cost_is_not_unknown_or_estimated(self) -> None:
        class ZeroCostProvider(MockProvider):
            def generate(self, request):  # type: ignore[override]
                return ModelResponse(
                    request_id=request.request_id,
                    provider=self.name,
                    model=request.model or "mock-fast",
                    content="ok",
                    usage=ModelUsage(
                        input_tokens=2,
                        output_tokens=1,
                        actual_cost_usd=0.0,
                    ),
                )

        provider = ZeroCostProvider(name="zero-cost")
        registry = _registry(("zero-cost", provider, None))
        ledger = BudgetLedger(BudgetLimits(max_tokens=10_000, max_cost_usd=1.0))
        router = ModelRouter(registry, budget_ledger=ledger, sleep=_no_sleep)

        result = router.generate(
            _request(
                request_id="req_zero_cost",
                provider="zero-cost",
                model="mock-fast",
            )
        )

        record = ledger.usage_records()[-1]
        snapshot = ledger.snapshot()
        assert result.actual_cost_usd == 0.0
        assert result.cost_status == "actual_reported"
        assert record.actual_cost_usd == 0.0
        assert record.cost_status == "actual_reported"
        assert snapshot.reported_actual_cost_usd == 0.0
        assert snapshot.unknown_cost_requests == 0

    def test_closing_partial_stream_retains_uncertain_reservation(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        ledger = BudgetLedger(BudgetLimits(max_tokens=10_000, max_cost_usd=10))
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            budget_ledger=ledger,
            sleep=_no_sleep,
        )

        chunks_iter, _meta = router.stream(_request(provider=None, model=None))
        iterator = iter(chunks_iter)
        first = next(iterator)
        assert first.delta
        iterator.close()
        snapshot = ledger.snapshot()
        assert snapshot.uncertain_requests == 1
        assert snapshot.reserved_tokens > 0

    def test_stream_requires_streaming_capability(self) -> None:
        provider = MockProvider()
        registry = _registry(("mock", provider, None))
        router = ModelRouter(
            registry, default_provider="mock", default_model="mock-basic", sleep=_no_sleep
        )
        with pytest.raises(UnsupportedCapabilityError):
            router.stream(_request(provider=None, model=None))

    def test_stream_no_compatible_candidate_raises(self) -> None:
        router = ModelRouter(ProviderRegistry(), sleep=_no_sleep)
        with pytest.raises(NoCompatibleProviderError):
            router.stream(_request(provider=None, model=None))

    def test_stream_partial_output_interruption_is_stream_error(self) -> None:
        from agent_core.errors import ProviderStreamError

        class BrokenStream(MockProvider):
            def stream(self, request):  # type: ignore[override]
                from agent_core.providers.base import StreamChunk

                yield StreamChunk(delta="partial", index=0, done=False)
                raise ProviderUnavailableError("connection reset", provider="mock")

        provider = BrokenStream()
        registry = _registry(("mock", provider, None))
        ledger = BudgetLedger(BudgetLimits(max_tokens=10_000, max_cost_usd=10))
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            budget_ledger=ledger,
            sleep=_no_sleep,
        )
        chunks_iter, _meta = router.stream(_request(provider=None, model=None))
        seen: list[str] = []
        with pytest.raises(ProviderStreamError) as info:
            for chunk in chunks_iter:
                if not chunk.done:
                    seen.append(chunk.delta)
        assert "".join(seen) == "partial"
        assert info.value.details["partial_output"] is True
        uncertain = ledger.snapshot()
        assert uncertain.uncertain_requests == 1
        assert uncertain.reserved_tokens > 0
        ledger.release("req_route")
        assert ledger.snapshot().reserved_tokens == 0


class TestRegistryAwareDefaults:
    """B-3: no configured default is resolved from the registry, never guessed."""

    def test_no_default_prefers_mock_and_its_default_model(self) -> None:
        primary = MockProvider()
        other = MockProvider(name="other", models=BACKUP_MODELS)
        registry = _registry(
            (
                "other",
                other,
                ProviderConfig(name="other", kind="mock", default_model="backup-model"),
            ),
            ("mock", primary, None),
        )
        router = ModelRouter(registry, sleep=_no_sleep)
        decision = router.plan(_request(provider=None, model=None))
        assert (decision.provider, decision.model) == ("mock", "mock-fast")
        assert decision.source == "default"
        result = router.generate(_request(provider=None, model=None))
        assert len(primary.calls) == 1 and len(other.calls) == 0
        assert result.decision.provider == "mock"

    def test_no_default_single_registered_provider_uses_its_default_model(self) -> None:
        other = MockProvider(name="solo", models=BACKUP_MODELS)
        registry = _registry(
            ("solo", other, ProviderConfig(name="solo", kind="mock", default_model="backup-model"))
        )
        router = ModelRouter(registry, sleep=_no_sleep)
        decision = router.plan(_request(provider=None, model=None))
        assert (decision.provider, decision.model) == ("solo", "backup-model")
        assert decision.source == "default"

    def test_no_default_ambiguous_providers_still_raise_no_compatible(self) -> None:
        first = MockProvider(name="first", models=BACKUP_MODELS)
        second = MockProvider(name="second", models=BACKUP_MODELS)
        registry = _registry(("first", first, None), ("second", second, None))
        router = ModelRouter(registry, sleep=_no_sleep)
        with pytest.raises(NoCompatibleProviderError) as info:
            router.plan(_request(provider=None, model=None))
        assert info.value.details["configured_providers"] == ["first", "second"]
        assert len(first.calls) == 0 and len(second.calls) == 0

    def test_provider_pinned_without_model_uses_first_exposed_model_without_config_default(
        self,
    ) -> None:
        provider = MockProvider(name="other", models=BACKUP_MODELS)
        registry = _registry(
            ("other", provider, ProviderConfig(name="other", kind="mock", default_model=""))
        )
        router = ModelRouter(registry, sleep=_no_sleep)
        decision = router.plan(_request(provider="other", model=None))
        assert (decision.provider, decision.model) == ("other", "backup-model")
        assert decision.source == "default"


class TestStreamFallback:
    """Streaming falls back only before any output and only for eligible errors."""

    def test_pre_output_fallback_serves_from_second_candidate(self) -> None:
        from agent_core.providers.base import StreamChunk

        class FailingStream(MockProvider):
            def stream(self, request):  # type: ignore[override]
                raise ProviderUnavailableError("down", provider=self.name)
                yield StreamChunk(delta="never", index=0, done=False)  # pragma: no cover

        primary = FailingStream()
        backup = MockProvider(name="backup", models=BACKUP_MODELS)
        registry = _registry(
            ("mock", primary, None),
            (
                "backup",
                backup,
                ProviderConfig(name="backup", kind="mock", default_model="backup-model"),
            ),
        )
        ledger = BudgetLedger(BudgetLimits(max_tokens=10_000, max_cost_usd=10))
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            fallback=FallbackPolicy.from_pairs([("backup", "backup-model")]),
            budget_ledger=ledger,
            sleep=_no_sleep,
        )
        chunks_iter, meta = router.stream(_request(provider=None, model=None))
        chunks = list(chunks_iter)
        assert chunks[-1].done is True
        assert chunks[-1].response is not None
        assert meta.attempts == 2
        assert meta.decision.provider == "backup"
        assert meta.decision.source == "fallback"
        assert (meta.decision.model) == "backup-model"
        # the failed attempt released its reservation; the fallback settled its own
        snapshot = ledger.snapshot()
        assert snapshot.reserved_tokens == 0
        assert snapshot.used_tokens > 0

    def test_partial_output_failure_is_not_rerouted(self) -> None:
        from agent_core.errors import ProviderStreamError
        from agent_core.providers.base import StreamChunk

        class BrokenStream(MockProvider):
            def stream(self, request):  # type: ignore[override]
                yield StreamChunk(delta="partial", index=0, done=False)
                raise ProviderUnavailableError("connection reset", provider=self.name)

        primary = BrokenStream()
        backup = MockProvider(name="backup", models=BACKUP_MODELS)
        registry = _registry(
            ("mock", primary, None),
            (
                "backup",
                backup,
                ProviderConfig(name="backup", kind="mock", default_model="backup-model"),
            ),
        )
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            fallback=FallbackPolicy.from_pairs([("backup", "backup-model")]),
            sleep=_no_sleep,
        )
        chunks_iter, meta = router.stream(_request(provider=None, model=None))
        seen: list[str] = []
        with pytest.raises(ProviderStreamError):
            for chunk in chunks_iter:
                if not chunk.done:
                    seen.append(chunk.delta)
        assert "".join(seen) == "partial"
        assert len(backup.calls) == 0
        assert meta.attempts == 1

    def test_non_eligible_error_fails_without_fallback(self) -> None:
        from agent_core.providers.base import StreamChunk

        class BadRequestStream(MockProvider):
            def stream(self, request):  # type: ignore[override]
                raise ProviderInvalidRequestError("bad input", provider=self.name)
                yield StreamChunk(delta="never", index=0, done=False)  # pragma: no cover

        primary = BadRequestStream()
        backup = MockProvider(name="backup", models=BACKUP_MODELS)
        registry = _registry(
            ("mock", primary, None),
            (
                "backup",
                backup,
                ProviderConfig(name="backup", kind="mock", default_model="backup-model"),
            ),
        )
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            fallback=FallbackPolicy.from_pairs([("backup", "backup-model")]),
            sleep=_no_sleep,
        )
        chunks_iter, meta = router.stream(_request(provider=None, model=None))
        with pytest.raises(ProviderInvalidRequestError):
            list(chunks_iter)
        assert meta.attempts == 1
        assert len(backup.calls) == 0

    def test_stream_fallback_can_be_disabled(self) -> None:
        from agent_core.providers.base import StreamChunk

        class FailingStream(MockProvider):
            def stream(self, request):  # type: ignore[override]
                raise ProviderUnavailableError("down", provider=self.name)
                yield StreamChunk(delta="never", index=0, done=False)  # pragma: no cover

        primary = FailingStream()
        backup = MockProvider(name="backup", models=BACKUP_MODELS)
        registry = _registry(
            ("mock", primary, None),
            (
                "backup",
                backup,
                ProviderConfig(name="backup", kind="mock", default_model="backup-model"),
            ),
        )
        router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            fallback=FallbackPolicy.from_pairs([("backup", "backup-model")]),
            allow_stream_fallback=False,
            sleep=_no_sleep,
        )
        chunks_iter, meta = router.stream(_request(provider=None, model=None))
        with pytest.raises(ProviderUnavailableError):
            list(chunks_iter)
        assert meta.attempts == 1
        assert len(backup.calls) == 0
