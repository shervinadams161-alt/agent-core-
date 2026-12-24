"""Unit tests for live Gemini readiness: default pricing, gemini-helium, and KeyCooldownPool."""

from __future__ import annotations

import io
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from agent_core.bootstrap import build_container, build_provider_from_config
from agent_core.config import Settings
from agent_core.errors import (
    BudgetExceededError,
    ConfigError,
    ProviderAuthenticationError,
    ProviderInvalidRequestError,
    ProviderRateLimitError,
    ProviderStreamError,
    ProviderUnavailableError,
)
from agent_core.observability.logging import JsonLogger, LogLevel
from agent_core.providers.base import (
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelSpec,
    ModelUsage,
    StreamChunk,
)
from agent_core.providers.config import ProviderConfig, provider_configs_from_env
from agent_core.providers.gemini import DEFAULT_GEMINI_MODELS, GeminiProvider
from agent_core.providers.http import HttpResponse
from agent_core.providers.intelligence import (
    DEFAULT_GEMINI_PRICING,
    DEFAULT_GEMINI_PRICING_VERSION,
    BudgetLedger,
    BudgetLimits,
    ModelPricing,
    PricingCatalog,
)
from agent_core.providers.rate_limiter import KeyCooldownPool
from agent_core.providers.registry import ProviderRegistry
from agent_core.providers.router import ModelRouter, RouteConstraints

FAKE_KEY_1 = "AIzaSyFakeReadinessKeyOne11111111111111111"
FAKE_KEY_2 = "AIzaSyFakeReadinessKeyTwo22222222222222222"
FAKE_KEY_3 = "AIzaSyFakeReadinessKeyThree333333333333333"
FAKE_KEY_AQ = "AQ.FakeReadinessAuthKey44444444444444"


class _FakeMonotonicClock:
    """Deterministic monotonic clock callable for KeyCooldownPool tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self._now = float(start)

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        self._now += float(seconds)
        return self._now


def _ok_body(text: str = "hello", *, usage: dict[str, Any] | None = None) -> bytes:
    payload: dict[str, Any] = {
        "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
        "responseId": "resp-1",
        "modelVersion": "gemini-test-001",
    }
    if usage is not None:
        payload["usageMetadata"] = usage
    return json.dumps(payload).encode("utf-8")


def _err_body(status: str, message: str) -> bytes:
    return json.dumps({"error": {"status": status, "message": message}}).encode("utf-8")


def _request(
    *,
    model: str = "gemini-4-hydrogen",
    request_id: str = "req-1",
    content: str = "hi",
    max_output_tokens: int = 64,
) -> ModelRequest:
    return ModelRequest(
        request_id=request_id,
        messages=(ModelMessage(role="user", content=content),),
        model=model,
        max_output_tokens=max_output_tokens,
    )


class _ScriptedTransport:
    """Deterministic HTTP transport recording every request's headers and URL."""

    def __init__(
        self,
        responses: list[HttpResponse | Exception],
        *,
        stream_scripts: list[Any] | None = None,
    ) -> None:
        self._responses = list(responses)
        self._stream_scripts = list(stream_scripts or [])
        self.requests: list[dict[str, Any]] = []
        self.stream_requests: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        body: bytes | None = None,
        timeout_seconds: float = 30.0,
    ) -> HttpResponse:
        self.requests.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout_seconds": timeout_seconds,
            }
        )
        if not self._responses:
            raise AssertionError("unexpected extra HTTP request")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def stream_lines(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        body: bytes | None = None,
        timeout_seconds: float = 30.0,
    ) -> Any:
        self.stream_requests.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout_seconds": timeout_seconds,
            }
        )
        if not self._stream_scripts:
            raise AssertionError("unexpected extra stream request")
        item = self._stream_scripts.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _FakeStream:
    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        lines: list[str] | None = None,
    ) -> None:
        self._status = status
        self._body = body
        self._headers = dict(headers or {})
        self._lines = list(lines or [])

    def __enter__(self) -> _FakeStream:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def status(self) -> int:
        return self._status

    def body(self) -> bytes:
        return self._body

    def headers(self) -> dict[str, str]:
        return dict(self._headers)

    def __iter__(self) -> Any:
        return iter(self._lines)


class _CountingGeminiStubProvider:
    """Minimal Gemini-like provider exposing declared models with configurable usage."""

    def __init__(
        self,
        *,
        usage: ModelUsage,
        name: str = "gemini",
        kind: str = "gemini",
        models: tuple[ModelSpec, ...] | None = None,
    ) -> None:
        self.name = name
        self.kind = kind
        self._usage = usage
        self.calls: list[ModelRequest] = []
        self._models = models if models is not None else DEFAULT_GEMINI_MODELS

    def models(self) -> tuple[ModelSpec, ...]:
        return self._models

    def capabilities(self, model: str) -> ModelCapabilities | None:
        for spec in self._models:
            if spec.name == model:
                return spec.capabilities
        return None

    def generate(self, request: ModelRequest) -> ModelResponse:
        self.calls.append(request)
        return ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=request.model or "gemini-4-hydrogen",
            content="ok",
            finish_reason="stop",
            usage=self._usage,
            latency_ms=5.0,
        )

    def stream(self, request: ModelRequest) -> Any:
        yield StreamChunk(
            delta="",
            index=0,
            done=True,
            response=self.generate(request),
        )


class TestDefaultGeminiPricingAndBudget:
    def test_default_gemini_pricing_catalog_lookup_and_exact_rates(self) -> None:
        catalog = PricingCatalog()

        expected_per_1m = {
            "gemini-4-carbon": (Decimal("4.00"), Decimal("20.00"), Decimal("0.20")),
            "gemini-4-neon": (Decimal("3.00"), Decimal("15.00"), None),
            "gemini-4-hydrogen": (Decimal("1.50"), Decimal("7.50"), None),
            "gemini-helium": (Decimal("1.50"), Decimal("7.50"), None),
            "gemini-3.5-flash-lite": (Decimal("0.30"), Decimal("2.50"), None),
        }
        assert set(DEFAULT_GEMINI_PRICING) == set(expected_per_1m)

        for model, (in_1m, out_1m, cached_1m) in expected_per_1m.items():
            pricing = catalog.get_pricing("gemini", model)
            assert pricing is not None
            assert pricing.input_per_1k_usd == in_1m / Decimal(1000)
            assert pricing.output_per_1k_usd == out_1m / Decimal(1000)
            if cached_1m is None:
                assert pricing.cached_input_per_1k_usd is None
            else:
                assert pricing.cached_input_per_1k_usd == cached_1m / Decimal(1000)
            assert pricing.pricing_version == DEFAULT_GEMINI_PRICING_VERSION

            # Optional models/ prefix resolves identically.
            assert catalog.get_pricing("gemini", f"models/{model}") == pricing

            # 1M input + 1M output equals exact per-1M USD sum.
            quote = catalog.price(
                "gemini",
                model,
                input_tokens=1_000_000,
                output_tokens=1_000_000,
            )
            assert quote.known is True
            assert quote.cost_usd == in_1m + out_1m
            assert quote.pricing_status == "current"
            assert quote.source == "catalog"
            assert quote.pricing_version == DEFAULT_GEMINI_PRICING_VERSION

            cost_float, version = catalog.calculate_cost(
                "gemini",
                model,
                input_tokens=1_000_000,
                output_tokens=1_000_000,
            )
            assert cost_float == pytest.approx(float(in_1m + out_1m))
            assert version == DEFAULT_GEMINI_PRICING_VERSION

        # Cached input rate on gemini-4-carbon ($0.20 per 1M cached tokens).
        carbon_cached_quote = catalog.price(
            "gemini",
            "gemini-4-carbon",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cached_input_tokens=500_000,
        )
        # 500k * $4/1M ($2.00) + 500k * $0.20/1M ($0.10) + 1M * $20/1M ($20.00) = $22.10
        assert carbon_cached_quote.cost_usd == Decimal("22.10000000")

    def test_pricing_catalog_overrideable_and_uncataloged_models_stay_unknown(self) -> None:
        custom_carbon = ModelPricing(
            input_per_1k_usd=Decimal("0.002"),
            output_per_1k_usd=Decimal("0.010"),
            pricing_version="custom-override",
            effective_from="2026-01-01",
        )
        custom_helium = ModelPricing(
            input_per_1k_usd=Decimal("0.001"),
            output_per_1k_usd=Decimal("0.004"),
            pricing_version="custom-helium",
            effective_from="2026-01-01",
        )

        # Override via entries (bare model key and provider:model key).
        catalog = PricingCatalog(
            {
                "gemini-4-carbon": custom_carbon,
                "gemini:gemini-4-hydrogen": custom_carbon,
            }
        )
        assert catalog.get_pricing("gemini", "gemini-4-carbon") == custom_carbon
        assert catalog.get_pricing("gemini", "gemini-4-hydrogen") == custom_carbon

        # Override via set_pricing.
        catalog.set_pricing("gemini-helium", custom_helium)
        helium_quote = catalog.price(
            "gemini", "gemini-helium", input_tokens=1000, output_tokens=1000
        )
        assert helium_quote.cost_usd == Decimal("0.00500000")
        assert helium_quote.pricing_version == "custom-helium"

        # include_defaults=False starts completely empty.
        empty_catalog = PricingCatalog(include_defaults=False)
        assert empty_catalog.get_pricing("gemini", "gemini-4-carbon") is None
        empty_quote = empty_catalog.price(
            "gemini", "gemini-4-carbon", input_tokens=1000, output_tokens=1000
        )
        assert empty_quote.cost_usd is None
        assert empty_quote.pricing_status == "unknown"
        assert empty_quote.source == "none"

        # Uncataloged and mock models stay unknown with default PricingCatalog.
        default_catalog = PricingCatalog()
        for provider, model in (
            ("nobody", "nothing"),
            ("mock", "mock"),
            ("mock", "mock-fast"),
            ("custom", "m"),
            ("gemini", "gemini-uncataloged-custom"),
        ):
            assert default_catalog.get_pricing(provider, model) is None
            q = default_catalog.price(provider, model, input_tokens=500, output_tokens=200)
            assert q.cost_usd is None
            assert q.pricing_status == "unknown"
            assert q.source == "none"
            assert default_catalog.calculate_cost(
                provider, model, input_tokens=500, output_tokens=200
            ) == (None, None)

    def test_model_router_budget_cost_calculation_with_default_gemini_pricing(self) -> None:
        usage = ModelUsage(input_tokens=100_000, output_tokens=50_000, cached_input_tokens=20_000)
        provider = _CountingGeminiStubProvider(usage=usage)
        registry = ProviderRegistry()
        registry.register(
            provider,
            ProviderConfig(
                name="gemini",
                kind="gemini",
                api_key=FAKE_KEY_1,
                base_url="https://generativelanguage.googleapis.com",
            ),
        )
        ledger = BudgetLedger(BudgetLimits(max_tokens=1_000_000, max_cost_usd=5.0))
        router = ModelRouter(
            registry,
            default_provider="gemini",
            default_model="gemini-4-carbon",
            budget_ledger=ledger,
        )

        result = router.generate(_request(model="gemini-4-carbon", max_output_tokens=100))
        # (80_000 * 0.004 + 20_000 * 0.0002 + 50_000 * 0.02) / 1000 = 1.324 USD
        assert result.cost_estimate_usd == pytest.approx(1.324)
        assert result.cost_status == "estimated"
        assert result.pricing_version == DEFAULT_GEMINI_PRICING_VERSION
        assert ledger.snapshot().used_cost_usd == pytest.approx(1.324)

        # gemini-helium: 100_000 * 0.0015 + 100_000 * 0.0075 = 0.90 USD
        provider._usage = ModelUsage(input_tokens=100_000, output_tokens=100_000)
        helium_result = router.generate(_request(model="gemini-helium", request_id="req-2"))
        assert helium_result.cost_estimate_usd == pytest.approx(0.90)
        assert ledger.snapshot().used_cost_usd == pytest.approx(2.224)

        # Budget ceiling blocks a request before calling the provider.
        tight_ledger = BudgetLedger(BudgetLimits(max_cost_usd=0.01))
        tight_router = ModelRouter(
            registry,
            default_provider="gemini",
            default_model="gemini-4-carbon",
            budget_ledger=tight_ledger,
        )
        calls_before = len(provider.calls)
        with pytest.raises(BudgetExceededError):
            tight_router.generate(
                _request(model="gemini-4-carbon", request_id="req-3", max_output_tokens=1000)
            )
        assert len(provider.calls) == calls_before

        # RouteConstraints recognizes default Gemini pricing and rejects expensive models.
        cheap_decision = router.plan(
            _request(model="gemini-3.5-flash-lite", content="hi", max_output_tokens=10),
            constraints=RouteConstraints(
                max_estimated_cost_usd=Decimal("0.001"),
                require_known_pricing=True,
            ),
        )
        assert cheap_decision.provider == "gemini"
        assert cheap_decision.model == "gemini-3.5-flash-lite"
        assert cheap_decision.candidates[0].estimated_cost_usd is not None

        with pytest.raises(Exception) as exc_info:
            router.plan(
                _request(model="gemini-4-carbon", content="hi", max_output_tokens=50_000),
                constraints=RouteConstraints(
                    max_estimated_cost_usd=Decimal("0.01"),
                    require_known_pricing=True,
                ),
            )
        reasons = [
            r for candidate in exc_info.value.details["candidates"] for r in candidate["reasons"]
        ]
        assert any(r.startswith("estimated_cost_exceeds_limit:") for r in reasons)

        # Uncataloged custom model still triggers unknown pricing refusal.
        registry.register(
            _CountingGeminiStubProvider(
                usage=usage,
                name="custom",
                kind="mock",
                models=(
                    ModelSpec(
                        name="uncataloged-model-xyz",
                        capabilities=ModelCapabilities(
                            max_context_tokens=8192, max_output_tokens=1024
                        ),
                    ),
                ),
            ),
            ProviderConfig(
                name="custom",
                kind="mock",
            ),
        )
        with pytest.raises(Exception) as unknown_exc:
            router.plan(
                ModelRequest(
                    request_id="req-unk",
                    messages=(ModelMessage(role="user", content="hi"),),
                    provider="custom",
                    model="uncataloged-model-xyz",
                    max_output_tokens=16,
                ),
                constraints=RouteConstraints(require_known_pricing=True),
            )
        unknown_reasons = [
            r for candidate in unknown_exc.value.details["candidates"] for r in candidate["reasons"]
        ]
        assert "pricing_unknown" in unknown_reasons


class TestGeminiKeyCooldownPoolRotationAndRedaction:
    def test_rotates_key_on_429_and_honors_numeric_retry_after(self) -> None:
        clock = _FakeMonotonicClock(1000.0)
        pool = KeyCooldownPool([FAKE_KEY_1, FAKE_KEY_2], default_cooldown_seconds=30.0, clock=clock)
        log_buf = io.StringIO()
        logger = JsonLogger("test.gemini.pool", stream=log_buf, level=LogLevel.DEBUG)
        transport = _ScriptedTransport(
            [
                HttpResponse(
                    status=429,
                    headers={"Retry-After": "12"},
                    body=_err_body("RESOURCE_EXHAUSTED", "Rate limit exceeded"),
                ),
                HttpResponse(status=200, body=_ok_body("from-key-2")),
                HttpResponse(status=200, body=_ok_body("still-key-2")),
                HttpResponse(status=200, body=_ok_body("key-1-recovered")),
            ]
        )
        provider = GeminiProvider(
            key_pool=pool,
            transport=transport,
            logger=logger,
        )

        resp = provider.generate(_request(request_id="r1"))
        assert resp.content == "from-key-2"
        assert [r["headers"]["x-goog-api-key"] for r in transport.requests] == [
            FAKE_KEY_1,
            FAKE_KEY_2,
        ]

        snap = pool.snapshot()
        assert snap[0]["cooldown_remaining_seconds"] == pytest.approx(12.0)
        assert snap[0]["cooldown_count"] == 1
        assert snap[1]["cooldown_remaining_seconds"] == 0.0
        assert snap[1]["success_count"] == 1

        # While key 1 is cooling down, subsequent call goes straight to key 2.
        resp2 = provider.generate(_request(request_id="r2"))
        assert resp2.content == "still-key-2"
        assert transport.requests[-1]["headers"]["x-goog-api-key"] == FAKE_KEY_2

        # Once numeric Retry-After (12s) elapses, key 1 is healthy again.
        clock.advance(12.0)
        resp3 = provider.generate(_request(request_id="r3"))
        assert resp3.content == "key-1-recovered"
        assert transport.requests[-1]["headers"]["x-goog-api-key"] == FAKE_KEY_1
        assert FAKE_KEY_1 not in log_buf.getvalue()
        assert FAKE_KEY_2 not in log_buf.getvalue()

    def test_rotates_key_on_503_and_three_key_pool(self) -> None:
        clock = _FakeMonotonicClock(2000.0)
        pool = KeyCooldownPool(
            [FAKE_KEY_1, FAKE_KEY_2, FAKE_KEY_3],
            default_cooldown_seconds=10.0,
            clock=clock,
        )
        transport = _ScriptedTransport(
            [
                HttpResponse(
                    status=503,
                    body=_err_body("UNAVAILABLE", "temporarily overloaded"),
                ),
                HttpResponse(
                    status=429,
                    headers={"Retry-After": "4"},
                    body=_err_body("RESOURCE_EXHAUSTED", "quota exceeded"),
                ),
                HttpResponse(status=200, body=_ok_body("served-by-key-3")),
            ]
        )
        provider = GeminiProvider(key_pool=pool, transport=transport)

        resp = provider.generate(_request())
        assert resp.content == "served-by-key-3"
        assert [r["headers"]["x-goog-api-key"] for r in transport.requests] == [
            FAKE_KEY_1,
            FAKE_KEY_2,
            FAKE_KEY_3,
        ]
        snap = pool.snapshot()
        assert snap[0]["cooldown_remaining_seconds"] == pytest.approx(10.0)
        assert snap[1]["cooldown_remaining_seconds"] == pytest.approx(4.0)
        assert snap[2]["success_count"] == 1

    def test_non_numeric_retry_after_falls_back_to_default_cooldown(self) -> None:
        clock = _FakeMonotonicClock(500.0)
        pool = KeyCooldownPool([FAKE_KEY_1, FAKE_KEY_2], default_cooldown_seconds=9.0, clock=clock)
        transport = _ScriptedTransport(
            [
                HttpResponse(
                    status=429,
                    headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"},
                    body=_err_body("RESOURCE_EXHAUSTED", "rate limited"),
                ),
                HttpResponse(status=200, body=_ok_body("ok")),
            ]
        )
        provider = GeminiProvider(key_pool=pool, transport=transport)
        assert provider.generate(_request()).content == "ok"
        assert pool.snapshot()[0]["cooldown_remaining_seconds"] == pytest.approx(9.0)

    def test_all_keys_fail_and_subsequent_call_fails_fast_without_network(self) -> None:
        clock = _FakeMonotonicClock(100.0)
        pool = KeyCooldownPool([FAKE_KEY_1, FAKE_KEY_2], default_cooldown_seconds=15.0, clock=clock)
        transport = _ScriptedTransport(
            [
                HttpResponse(
                    status=429,
                    headers={"Retry-After": "20"},
                    body=_err_body("RESOURCE_EXHAUSTED", "key 1 exhausted"),
                ),
                HttpResponse(
                    status=503,
                    headers={"Retry-After": "6"},
                    body=_err_body("UNAVAILABLE", "key 2 overloaded"),
                ),
            ]
        )
        provider = GeminiProvider(key_pool=pool, transport=transport)

        with pytest.raises(ProviderUnavailableError) as exc_info:
            provider.generate(_request(request_id="r-all-fail"))
        assert exc_info.value.upstream_status == 503
        assert len(transport.requests) == 2

        # Now both keys are cooling down: next call fails fast with zero network requests.
        with pytest.raises(ProviderRateLimitError) as fast_exc:
            provider.generate(_request(request_id="r-all-cool"))
        assert len(transport.requests) == 2
        assert fast_exc.value.details["cause"] == "all_keys_cooling_down"
        assert fast_exc.value.retry_after_seconds == pytest.approx(6.0)

    def test_transport_throttle_errors_trigger_cooldown_and_rotation(self) -> None:
        clock = _FakeMonotonicClock(300.0)
        pool = KeyCooldownPool([FAKE_KEY_1, FAKE_KEY_2], default_cooldown_seconds=10.0, clock=clock)
        transport = _ScriptedTransport(
            [
                ProviderRateLimitError("transport 429", retry_after_seconds=7.0),
                HttpResponse(status=200, body=_ok_body("recovered-transport")),
            ]
        )
        provider = GeminiProvider(key_pool=pool, transport=transport)
        assert provider.generate(_request()).content == "recovered-transport"
        assert pool.snapshot()[0]["cooldown_remaining_seconds"] == pytest.approx(7.0)

    def test_non_throttle_errors_do_not_cool_down_or_rotate(self) -> None:
        for status, err_status, exc_type in (
            (400, "INVALID_ARGUMENT", ProviderInvalidRequestError),
            (401, "UNAUTHENTICATED", ProviderAuthenticationError),
        ):
            pool = KeyCooldownPool([FAKE_KEY_1, FAKE_KEY_2], default_cooldown_seconds=30.0)
            transport = _ScriptedTransport(
                [HttpResponse(status=status, body=_err_body(err_status, "bad request"))]
            )
            provider = GeminiProvider(key_pool=pool, transport=transport)

            with pytest.raises(exc_type):
                provider.generate(_request())
            assert len(transport.requests) == 1
            assert [e["cooldown_count"] for e in pool.snapshot()] == [0, 0]

    def test_stream_rotates_key_on_pre_output_429_and_marks_success(self) -> None:
        clock = _FakeMonotonicClock(400.0)
        pool = KeyCooldownPool([FAKE_KEY_1, FAKE_KEY_2], default_cooldown_seconds=20.0, clock=clock)
        sse_ok = [
            'data: {"candidates":[{"content":{"parts":[{"text":"hello "}]}}]}\n',
            (
                'data: {"candidates":[{"content":{"parts":[{"text":"world"}]},'
                '"finishReason":"STOP"}]}\n'
            ),
        ]
        transport = _ScriptedTransport(
            [],
            stream_scripts=[
                _FakeStream(
                    status=429,
                    headers={"Retry-After": "5"},
                    body=_err_body("RESOURCE_EXHAUSTED", "rate limited"),
                ),
                _FakeStream(status=200, lines=sse_ok),
            ],
        )
        provider = GeminiProvider(key_pool=pool, transport=transport)
        chunks = list(provider.stream(_request()))
        assert "".join(c.delta for c in chunks if not c.done) == "hello world"
        assert chunks[-1].done is True
        assert [r["headers"]["x-goog-api-key"] for r in transport.stream_requests] == [
            FAKE_KEY_1,
            FAKE_KEY_2,
        ]
        snap = pool.snapshot()
        assert snap[0]["cooldown_remaining_seconds"] == pytest.approx(5.0)
        assert snap[1]["success_count"] == 1

    def test_stream_partial_output_does_not_switch_keys(self) -> None:
        pool = KeyCooldownPool([FAKE_KEY_1, FAKE_KEY_2], default_cooldown_seconds=20.0)
        partial_then_err = [
            'data: {"candidates":[{"content":{"parts":[{"text":"partial"}]}}]}\n',
            'data: {"error":{"status":"UNAVAILABLE","message":"dropped"}}\n',
        ]
        transport = _ScriptedTransport(
            [], stream_scripts=[_FakeStream(status=200, lines=partial_then_err)]
        )
        provider = GeminiProvider(key_pool=pool, transport=transport)

        seen: list[str] = []
        with pytest.raises(ProviderStreamError):
            for chunk in provider.stream(_request()):
                if not chunk.done and chunk.delta:
                    seen.append(chunk.delta)
        assert seen == ["partial"]
        assert len(transport.stream_requests) == 1

    def test_never_logs_or_leaks_raw_api_keys_in_errors_snapshots_or_logs(self) -> None:
        opaque_1 = "opaque-custom-secret-key-one-9999"
        opaque_2 = "opaque-custom-secret-key-two-8888"
        log_buf = io.StringIO()
        logger = JsonLogger("test.gemini.redact", stream=log_buf, level=LogLevel.DEBUG)
        pool = KeyCooldownPool([opaque_1, FAKE_KEY_2, opaque_2], default_cooldown_seconds=15.0)
        transport = _ScriptedTransport(
            [
                HttpResponse(
                    status=429,
                    headers={"Retry-After": "5"},
                    body=_err_body(
                        "RESOURCE_EXHAUSTED",
                        f"Quota exceeded for {opaque_1} and {FAKE_KEY_2}",
                    ),
                ),
                HttpResponse(
                    status=503,
                    body=_err_body(
                        "UNAVAILABLE",
                        f"Backend unavailable for {FAKE_KEY_2} and {opaque_2}",
                    ),
                ),
                HttpResponse(
                    status=401,
                    body=_err_body(
                        "UNAUTHENTICATED",
                        f"Key rejected: {opaque_2}",
                    ),
                ),
            ]
        )
        provider = GeminiProvider(key_pool=pool, transport=transport, logger=logger)

        with pytest.raises(ProviderAuthenticationError) as exc_info:
            provider.generate(_request())

        err = exc_info.value
        all_surfaces = "\n".join(
            [
                log_buf.getvalue(),
                repr(provider),
                str(provider),
                repr(pool),
                str(pool),
                json.dumps(pool.snapshot()),
                json.dumps(provider.key_pool_snapshot()),
                err.message,
                str(err),
                json.dumps(err.to_dict()),
                json.dumps(err.details),
            ]
        )
        for secret in (opaque_1, FAKE_KEY_2, opaque_2):
            assert secret not in all_surfaces


class TestSingleKeyBackwardsCompatibilityAndGeminiHelium:
    def test_single_gemini_api_key_backwards_compatibility(self, tmp_path: Path) -> None:
        configs = provider_configs_from_env({"GEMINI_API_KEY": FAKE_KEY_1})
        assert [c.name for c in configs] == ["gemini"]
        cfg = configs[0]
        assert cfg.api_key == FAKE_KEY_1
        assert cfg.api_keys == ()
        assert cfg.effective_api_keys == (FAKE_KEY_1,)
        public = cfg.to_public_dict()
        assert public["api_key_configured"] is True
        assert public["api_key_count"] == 1
        assert FAKE_KEY_1 not in json.dumps(public)

        # Single-key provider has key_pool=None and makes exactly one request on 429.
        transport = _ScriptedTransport(
            [HttpResponse(status=429, body=_err_body("RESOURCE_EXHAUSTED", "slow down"))]
        )
        provider = GeminiProvider(api_key=FAKE_KEY_1, transport=transport)
        assert provider.key_pool is None
        assert provider.has_credentials is True
        assert provider.key_pool_snapshot() is None
        with pytest.raises(ProviderRateLimitError):
            provider.generate(_request())
        assert len(transport.requests) == 1

        # Container built with single GEMINI_API_KEY keeps GeminiProvider in single-key mode.
        settings = Settings(
            db_path=str(tmp_path / "single.db"),
            api_token="test-token",
            operator_key="test-operator",
            log_level="ERROR",
            model_provider="gemini",
            model="gemini-4-hydrogen",
        )
        container = build_container(settings, env={"GEMINI_API_KEY": FAKE_KEY_1})
        try:
            gemini = container.providers.get("gemini")
            assert isinstance(gemini, GeminiProvider)
            assert gemini.key_pool is None
            assert gemini.has_credentials is True
        finally:
            container.close()

    def test_gemini_api_keys_env_config_and_container_wiring(self, tmp_path: Path) -> None:
        configs = provider_configs_from_env(
            {"GEMINI_API_KEYS": f"{FAKE_KEY_1},{FAKE_KEY_2},{FAKE_KEY_1}"}
        )
        assert [c.name for c in configs] == ["gemini"]
        cfg = configs[0]
        assert cfg.api_key == FAKE_KEY_1
        assert cfg.api_keys == (FAKE_KEY_1, FAKE_KEY_2)
        assert cfg.effective_api_keys == (FAKE_KEY_1, FAKE_KEY_2)
        public = cfg.to_public_dict()
        assert public["api_key_configured"] is True
        assert public["api_key_count"] == 2
        assert FAKE_KEY_1 not in json.dumps(public)
        assert FAKE_KEY_2 not in json.dumps(public)

        # Malformed key in GEMINI_API_KEYS fails without leaking any key text.
        with pytest.raises(ConfigError) as exc_info:
            provider_configs_from_env({"GEMINI_API_KEYS": f"{FAKE_KEY_1},bad-key-format"})
        assert FAKE_KEY_1 not in str(exc_info.value)
        assert "bad-key-format" not in str(exc_info.value)
        assert "bad-key-format" not in json.dumps(exc_info.value.details)

        # Container wires KeyCooldownPool into GeminiProvider and redacts every key.
        settings = Settings(
            db_path=str(tmp_path / "pool.db"),
            api_token="test-token",
            operator_key="test-operator",
            log_level="ERROR",
            model_provider="gemini",
            model="gemini-helium",
        )
        container = build_container(
            settings,
            env={"GEMINI_API_KEYS": f"{FAKE_KEY_1},{FAKE_KEY_2}"},
        )
        try:
            gemini = container.providers.get("gemini")
            assert isinstance(gemini, GeminiProvider)
            assert gemini.key_pool is not None
            assert len(gemini.key_pool) == 2
            assert container.gemini_key_pool is gemini.key_pool
            redacted = container.model_context_builder.redactor.redact_text(
                f"k1={FAKE_KEY_1} k2={FAKE_KEY_2}"
            )
            assert FAKE_KEY_1 not in redacted
            assert FAKE_KEY_2 not in redacted
        finally:
            container.close()

    def test_end_to_end_container_router_rotation_pricing_and_redaction(
        self, tmp_path: Path
    ) -> None:
        transport = _ScriptedTransport(
            [
                HttpResponse(
                    status=429,
                    headers={"Retry-After": "8"},
                    body=_err_body(
                        "RESOURCE_EXHAUSTED",
                        f"Quota hit for {FAKE_KEY_1}",
                    ),
                ),
                HttpResponse(
                    status=200,
                    body=_ok_body(
                        "e2e-ok",
                        usage={"promptTokenCount": 10_000, "candidatesTokenCount": 2_000},
                    ),
                ),
            ]
        )
        settings = Settings(
            db_path=str(tmp_path / "e2e.db"),
            api_token="test-token",
            operator_key="test-operator",
            log_level="ERROR",
            model_provider="gemini",
            model="gemini-helium",
            budget_max_tokens=100_000,
            budget_max_cost_usd=1.0,
        )
        container = build_container(
            settings,
            env={"GEMINI_API_KEYS": f"{FAKE_KEY_1},{FAKE_KEY_2}"},
        )
        try:
            gemini = container.providers.get("gemini")
            assert isinstance(gemini, GeminiProvider)
            gemini._transport = transport  # type: ignore[attr-defined]

            routed = container.router.generate(_request(model="gemini-helium", request_id="e2e-1"))
            assert routed.response.content == "e2e-ok"
            assert [r["headers"]["x-goog-api-key"] for r in transport.requests] == [
                FAKE_KEY_1,
                FAKE_KEY_2,
            ]
            # 10_000 * $1.50/1M ($0.015) + 2_000 * $7.50/1M ($0.015) = $0.03
            assert routed.cost_estimate_usd == pytest.approx(0.03)
            assert routed.pricing_version == DEFAULT_GEMINI_PRICING_VERSION
            assert container.budget_ledger is not None
            assert container.budget_ledger.snapshot().used_cost_usd == pytest.approx(0.03)
            assert gemini.key_pool is not None
            remaining = gemini.key_pool.snapshot()[0]["cooldown_remaining_seconds"]
            assert 7.5 <= remaining <= 8.0
            assert FAKE_KEY_1 not in json.dumps(gemini.key_pool_snapshot())
            assert FAKE_KEY_2 not in json.dumps(gemini.key_pool_snapshot())
        finally:
            container.close()

    def test_gemini_helium_in_default_gemini_models_and_usable(self) -> None:
        names = [spec.name for spec in DEFAULT_GEMINI_MODELS]
        assert "gemini-helium" in names
        assert {
            "gemini-4-hydrogen",
            "gemini-4-carbon",
            "gemini-4-neon",
            "gemini-helium",
            "gemini-3.5-flash-lite",
        }.issubset(set(names))
        assert DEFAULT_GEMINI_MODELS[0].name == "gemini-4-hydrogen"

        transport = _ScriptedTransport(
            [HttpResponse(status=200, body=_ok_body("helium-ok"))],
            stream_scripts=[
                _FakeStream(
                    status=200,
                    lines=[
                        (
                            'data: {"candidates":[{"content":{"parts":[{"text":"helium-stream"}]},'
                            '"finishReason":"STOP"}]}\n'
                        )
                    ],
                )
            ],
        )
        provider = GeminiProvider(api_key=FAKE_KEY_AQ, transport=transport)
        caps = provider.capabilities("gemini-helium")
        assert caps is not None
        assert caps.max_context_tokens == 1_048_576
        assert caps.max_output_tokens == 65_536
        assert caps.streaming is True
        assert caps.structured_output is True
        assert caps.tool_calls is True

        resp = provider.generate(_request(model="gemini-helium"))
        assert resp.content == "helium-ok"
        assert "gemini-helium:generateContent" in transport.requests[0]["url"]

        chunks = list(provider.stream(_request(model="gemini-helium")))
        assert chunks[-1].done is True
        assert chunks[-1].response is not None
        assert chunks[-1].response.content == "helium-stream"

        # Configured model list referencing gemini-helium preserves declared capabilities.
        built = build_provider_from_config(
            ProviderConfig(
                name="gemini",
                kind="gemini",
                api_key=FAKE_KEY_1,
                base_url="https://generativelanguage.googleapis.com",
                extra={"models": ["gemini-helium"]},
            )
        )
        assert isinstance(built, GeminiProvider)
        assert [m.name for m in built.models()] == ["gemini-helium"]
        assert built.capabilities("gemini-helium") == caps
