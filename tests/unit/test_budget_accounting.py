"""Deterministic tests for scoped token and cost accounting (Mission 2).

Covers decimal money, versioned pricing, the reserve/commit/release/reconcile
lifecycle, separate input and output limits, warnings, reallocation, audit,
usage-source labelling, and router settlement.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from agent_core.errors import BudgetExceededError, ProviderUnavailableError
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations, current_schema_version
from agent_core.providers.base import ModelMessage, ModelRequest, ModelResponse, ModelUsage
from agent_core.providers.config import ProviderConfig
from agent_core.providers.intelligence import (
    BudgetLedger,
    BudgetLimits,
    ModelPricing,
    PricingCatalog,
    ScopeLimit,
    money_str,
    to_decimal,
)
from agent_core.providers.mock import MockProvider
from agent_core.providers.registry import ProviderRegistry
from agent_core.providers.router import ModelRouter

NOW = datetime(2026, 12, 17, tzinfo=UTC)


def _ledger(**limits: object) -> BudgetLedger:
    values: dict[str, object] = {"max_tokens": 1_000_000, "max_cost_usd": 1000.0}
    values.update(limits)
    return BudgetLedger(BudgetLimits(**values))  # type: ignore[arg-type]


# ----------------------------------------------------------------- decimal money


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, -0.5, True, "abc", None])
def test_money_inputs_reject_non_finite_negative_and_bool(bad: object) -> None:
    with pytest.raises(ValueError):
        to_decimal(bad, field="cost")


def test_float_rates_are_converted_exactly_not_through_binary_error() -> None:
    # 0.1 * 3 is 0.30000000000000004 in binary floats; the ledger must say 0.3.
    pricing = ModelPricing(input_per_1k_usd=0.1, output_per_1k_usd=0.0)
    cost = pricing.calculate_cost_decimal(input_tokens=3000, output_tokens=0)
    assert cost == Decimal("0.30000000")
    assert money_str(cost) == "0.30000000"


def test_cost_is_never_scientific_notation() -> None:
    assert money_str(Decimal("0E-8")) == "0.00000000"


def test_cached_tokens_are_priced_at_cached_rate() -> None:
    pricing = ModelPricing(
        input_per_1k_usd="0.01",
        output_per_1k_usd="0.02",
        cached_input_per_1k_usd="0.001",
    )
    # 1000 input of which 400 cached, plus 500 output.
    cost = pricing.calculate_cost_decimal(
        input_tokens=1000, output_tokens=500, cached_input_tokens=400
    )
    assert cost == Decimal("0.01640000")  # 600*0.01 + 400*0.001 + 500*0.02, over 1000


def test_cached_rate_defaults_to_input_rate_and_cached_is_capped() -> None:
    pricing = ModelPricing(input_per_1k_usd="0.01", output_per_1k_usd="0")
    assert pricing.calculate_cost_decimal(
        input_tokens=1000, output_tokens=0, cached_input_tokens=5000
    ) == Decimal("0.01000000")


# ------------------------------------------------------------ versioned pricing


def test_versioned_pricing_uses_version_in_effect_at_call_time() -> None:
    catalog = PricingCatalog(
        {"mock:m": ModelPricing("0.01", "0.01", pricing_version="v1", effective_from="2026-01-01")}
    )
    catalog.add_pricing_version(
        "mock:m", ModelPricing("0.02", "0.02", pricing_version="v2", effective_from="2026-06-01")
    )
    before = catalog.price(
        "mock",
        "m",
        input_tokens=1000,
        output_tokens=0,
        at=datetime(2026, 3, 1, tzinfo=UTC),
    )
    after = catalog.price(
        "mock",
        "m",
        input_tokens=1000,
        output_tokens=0,
        at=datetime(2026, 7, 1, tzinfo=UTC),
    )
    assert (before.pricing_version, before.cost_usd) == ("v1", Decimal("0.01000000"))
    assert (after.pricing_version, after.cost_usd) == ("v2", Decimal("0.02000000"))


def test_unknown_pricing_is_explicit_and_never_fabricated() -> None:
    quote = PricingCatalog().price("nobody", "nothing", input_tokens=10, output_tokens=10)
    assert quote.cost_usd is None
    assert quote.pricing_status == "unknown"
    assert quote.source == "none"
    assert PricingCatalog().calculate_cost(
        "nobody", "nothing", input_tokens=10, output_tokens=10
    ) == (None, None)


def test_stale_pricing_is_flagged_but_still_labelled_with_its_version() -> None:
    catalog = PricingCatalog(
        {
            "mock:m": ModelPricing(
                "0.01", "0.01", pricing_version="2025-01", effective_from="2025-01-01"
            )
        },
        max_age_days=30,
        clock=lambda: NOW,
    )
    quote = catalog.price("mock", "m", input_tokens=1000, output_tokens=0)
    assert quote.pricing_status == "stale"
    assert quote.pricing_version == "2025-01"
    assert quote.cost_usd == Decimal("0.01000000")


def test_model_spec_fallback_is_labelled_as_model_spec() -> None:
    caps = SimpleNamespace(input_cost_per_1k_tokens="0.5", output_cost_per_1k_tokens="1.5")
    quote = PricingCatalog().price(
        "mock", "m", input_tokens=2000, output_tokens=1000, fallback_capabilities=caps
    )
    assert quote.pricing_status == "model_spec"
    assert quote.cost_usd == Decimal("2.50000000")


def test_invalid_pricing_is_rejected_at_construction() -> None:
    with pytest.raises(ValueError):
        ModelPricing(input_per_1k_usd=-1, output_per_1k_usd=0)
    with pytest.raises(ValueError):
        ModelPricing(input_per_1k_usd="nan", output_per_1k_usd=0)
    with pytest.raises(ValueError):
        ModelPricing(input_per_1k_usd=0, output_per_1k_usd=0, effective_from="not-a-date")


# ------------------------------------------------------ lifecycle and reconciling


def test_reserve_then_commit_reconciles_to_provider_actuals() -> None:
    ledger = _ledger()
    ledger.reserve("r1", tokens=100, cost_usd="0.10", input_tokens=60, output_tokens=40)
    assert ledger.snapshot().reserved_tokens == 100
    ledger.commit(
        "r1",
        actual_tokens=40,
        actual_input_tokens=25,
        actual_output_tokens=15,
        actual_cost_usd="0.04",
        usage_source="provider",
    )
    snap = ledger.snapshot()
    assert (snap.reserved_tokens, snap.used_tokens) == (0, 40)
    assert snap.used_input_tokens == 25 and snap.used_output_tokens == 15
    assert snap.used_cost_decimal == "0.04000000"
    assert snap.reserved_cost_decimal == "0.00000000"
    assert snap.provider_reported_requests == 1


def test_release_returns_budget_for_a_call_that_never_reached_the_provider() -> None:
    ledger = _ledger(max_tokens=100)
    ledger.reserve("r1", tokens=100)
    ledger.release("r1")
    snap = ledger.snapshot()
    assert snap.reserved_tokens == 0 and snap.remaining_tokens == 100
    assert snap.released_requests == 1
    ledger.reserve("r2", tokens=100)  # the budget is usable again


def test_uncertain_call_stays_charged_until_settled() -> None:
    ledger = _ledger(max_tokens=100)
    ledger.reserve("r1", tokens=80)
    ledger.mark_uncertain("r1")
    snap = ledger.snapshot()
    assert snap.uncertain_requests == 1 and snap.reserved_tokens == 80
    with pytest.raises(BudgetExceededError):
        ledger.reserve("r2", tokens=30)


def test_duplicate_identical_commit_is_idempotent() -> None:
    ledger = _ledger()
    ledger.reserve("r1", tokens=10)
    ledger.commit("r1", actual_tokens=8, actual_cost_usd="0.01", usage_source="provider")
    ledger.commit("r1", actual_tokens=8, actual_cost_usd="0.01", usage_source="provider")
    assert ledger.snapshot().used_tokens == 8


def test_conflicting_duplicate_commit_keeps_first_value_and_is_audited() -> None:
    ledger = _ledger()
    ledger.reserve("r1", tokens=10)
    ledger.commit("r1", actual_tokens=8, usage_source="provider")
    ledger.commit("r1", actual_tokens=50, usage_source="provider")
    assert ledger.snapshot().used_tokens == 8
    actions = [entry["action"] for entry in ledger.audit_log()]
    assert "duplicate_settlement_ignored" in actions


def test_overrun_is_recorded_and_reported_not_hidden() -> None:
    ledger = _ledger()
    ledger.reserve("r1", tokens=10)
    ledger.commit("r1", actual_tokens=25, usage_source="provider")
    snap = ledger.snapshot()
    assert snap.used_tokens == 25
    assert snap.overrun_requests == 1
    assert "overrun_recorded" in [entry["action"] for entry in ledger.audit_log()]


def test_reservation_id_reuse_with_different_values_is_refused() -> None:
    ledger = _ledger()
    ledger.reserve("r1", tokens=10)
    with pytest.raises(ValueError):
        ledger.reserve("r1", tokens=20)


# ---------------------------------------------------------- limits and warnings


def test_separate_input_and_output_limits_are_enforced_independently() -> None:
    ledger = _ledger()
    ledger.set_scope_limit(ScopeLimit("agent:a", max_input_tokens=100), reason="test")
    ledger.set_scope_limit(ScopeLimit("agent:b", max_output_tokens=50), reason="test")

    ledger.reserve("a1", tokens=90, input_tokens=80, output_tokens=10, scopes=["agent:a"])
    with pytest.raises(BudgetExceededError) as refused:
        ledger.reserve("a2", tokens=31, input_tokens=30, output_tokens=1, scopes=["agent:a"])
    detail = refused.value.details
    assert detail["reason"] == "scope_input_tokens"
    assert detail["dimension"] == "input_tokens"
    assert detail["scope_key"] == "agent:a"
    assert detail["remaining"] == 20

    # Output is unlimited for agent:a but capped for agent:b.
    ledger.reserve("a3", tokens=500, input_tokens=10, output_tokens=490, scopes=["agent:a"])
    ledger.reserve("b1", tokens=60, input_tokens=10, output_tokens=50, scopes=["agent:b"])
    with pytest.raises(BudgetExceededError) as out:
        ledger.reserve("b2", tokens=2, input_tokens=1, output_tokens=1, scopes=["agent:b"])
    assert out.value.details["reason"] == "scope_output_tokens"


def test_unknown_split_is_charged_conservatively_to_both_split_limits() -> None:
    ledger = _ledger()
    ledger.set_scope_limit(ScopeLimit("agent:a", max_input_tokens=50), reason="test")
    with pytest.raises(BudgetExceededError):
        ledger.reserve("r1", tokens=60, scopes=["agent:a"])


def test_warnings_are_returned_before_the_hard_limit() -> None:
    ledger = _ledger(max_tokens=100, warn_fraction=0.8)
    assert ledger.reserve("r1", tokens=50) == ()
    warnings = ledger.reserve("r2", tokens=35)  # 85% of the global token budget
    assert warnings and warnings[0]["dimension"] == "total_tokens"
    assert warnings[0]["scope_key"] == "global"
    ledger.reserve("r3", tokens=15)  # exactly at the limit is allowed
    with pytest.raises(BudgetExceededError) as refused:
        ledger.reserve("r4", tokens=1)
    assert refused.value.details["reason"] == "token_budget"


def test_cost_limit_is_exact_in_decimal_at_the_boundary() -> None:
    # Three reservations of 0.1 against a 0.3 cap: exact decimal admits all three.
    ledger = _ledger(max_cost_usd=0.3)
    for i in range(3):
        ledger.reserve(f"c{i}", tokens=1, cost_usd=0.1)
    with pytest.raises(BudgetExceededError) as refused:
        ledger.reserve("c3", tokens=1, cost_usd=0.1)
    assert refused.value.details["reason"] == "cost_budget"
    assert refused.value.details["limit"] == "0.30000000"


def test_scope_cost_limit_is_enforced_per_scope() -> None:
    ledger = _ledger()
    ledger.set_scope_limit(ScopeLimit("task:t1", max_cost_usd="0.05"), reason="test")
    ledger.reserve("x1", tokens=1, cost_usd="0.04", scopes=["task:t1"])
    with pytest.raises(BudgetExceededError) as refused:
        ledger.reserve("x2", tokens=1, cost_usd="0.02", scopes=["task:t1"])
    assert refused.value.details["reason"] == "scope_cost"
    # An unscoped request is not affected by the task's cap.
    ledger.reserve("x3", tokens=1, cost_usd="0.02")


def test_unknown_cost_is_refused_when_configured_to_fail_closed() -> None:
    ledger = _ledger(fail_on_unknown_pricing=True)
    with pytest.raises(BudgetExceededError) as refused:
        ledger.reserve("u1", tokens=10, cost_known=False)
    assert refused.value.details["reason"] == "unknown_pricing"


def test_unknown_cost_is_counted_as_unknown_not_zero() -> None:
    ledger = _ledger()
    ledger.reserve("u1", tokens=10, cost_known=False)
    ledger.commit("u1", actual_tokens=10, usage_source="provider")
    snap = ledger.snapshot()
    assert snap.unknown_cost_requests == 1
    assert snap.used_cost_decimal == "0.00000000"


def test_check_admission_explains_the_exhausted_scope() -> None:
    ledger = _ledger()
    ledger.set_scope_limit(ScopeLimit("supervisor:s1", max_total_tokens=10), reason="test")
    assert ledger.check_admission(["supervisor:s1"]) is None
    ledger.reserve("r1", tokens=10, scopes=["supervisor:s1"])
    explanation = ledger.check_admission(["supervisor:s1"])
    assert explanation is not None
    assert explanation["scope_key"] == "supervisor:s1"
    assert explanation["dimension"] == "total_tokens"
    assert explanation["remaining"] == 0


# -------------------------------------------------------- reallocation and audit


def test_reallocation_moves_allowance_atomically_and_respects_committed_usage() -> None:
    ledger = _ledger()
    ledger.set_scope_limit(ScopeLimit("agent:a", max_total_tokens=100), reason="setup")
    ledger.set_scope_limit(ScopeLimit("agent:b", max_total_tokens=100), reason="setup")
    ledger.reserve("a1", tokens=60, scopes=["agent:a"])

    src, dst = ledger.reallocate(
        "agent:a", "agent:b", tokens=30, actor="ops", reason="rebalance for a batch job"
    )
    assert (src.max_total_tokens, dst.max_total_tokens) == (70, 130)

    with pytest.raises(BudgetExceededError) as refused:
        ledger.reallocate("agent:a", "agent:b", tokens=20, reason="too much")
    assert refused.value.details["reason"] == "reallocation_below_committed"
    assert ledger.get_scope_limit("agent:a").max_total_tokens == 70  # unchanged

    actions = [entry for entry in ledger.audit_log() if entry["action"] == "reallocate"]
    assert actions and actions[0]["actor"] == "ops"
    assert actions[0]["detail"]["to"] == "agent:b"


def test_limit_changes_require_a_reason_and_are_audited() -> None:
    ledger = _ledger()
    with pytest.raises(ValueError):
        ledger.set_scope_limit(ScopeLimit("agent:a", max_total_tokens=5), reason="  ")
    ledger.set_scope_limit(ScopeLimit("agent:a", max_total_tokens=5), actor="ops", reason="cap")
    ledger.set_scope_limit(ScopeLimit("agent:a", max_total_tokens=9), actor="ops", reason="raise")
    limit_entries = [e for e in ledger.audit_log() if e["action"] == "limit_set"]
    assert len(limit_entries) == 2
    assert limit_entries[0]["detail"]["before"]["max_total_tokens"] == 5


def test_reset_erases_usage_but_keeps_limits_and_audit() -> None:
    ledger = _ledger()
    ledger.set_scope_limit(ScopeLimit("agent:a", max_total_tokens=50), reason="keep")
    ledger.reserve("r1", tokens=20, scopes=["agent:a"])
    removed = ledger.reset()
    assert removed == 1
    assert ledger.snapshot().used_tokens == 0 and ledger.snapshot().reserved_tokens == 0
    assert ledger.get_scope_limit("agent:a") is not None
    assert "reset" in [e["action"] for e in ledger.audit_log()]


# -------------------------------------------------------------- reporting


def test_report_separates_provider_estimated_and_unknown_usage() -> None:
    ledger = _ledger()
    ledger.reserve("p1", tokens=10, cost_usd="0.01", provider="openai", model="m1")
    ledger.commit(
        "p1",
        actual_tokens=10,
        actual_input_tokens=6,
        actual_output_tokens=4,
        actual_cost_usd="0.01",
        usage_source="provider",
        pricing_version="2026-01",
        pricing_status="current",
        provider="openai",
        model="m1",
    )
    ledger.reserve("e1", tokens=10, cost_usd="0.02", provider="openai", model="m1")
    ledger.commit(
        "e1",
        actual_tokens=10,
        actual_input_tokens=6,
        actual_output_tokens=4,
        estimated_cost_usd="0.02",
        usage_source="estimated",
        pricing_status="current",
        provider="openai",
        model="m1",
    )
    ledger.reserve("x1", tokens=5)
    ledger.commit("x1", actual_tokens=5, usage_source="unknown")

    report = ledger.report()
    assert report["usage_sources"] == {"provider": 1, "estimated": 1, "unknown": 1}
    # Groups are keyed by pricing version, so the two openai rows are separate groups.
    groups = [g for g in report["by_provider_model"] if g["provider"] == "openai"]
    assert sum(g["requests"] for g in groups) == 2
    assert sum(Decimal(g["actual_cost"]) for g in groups) == Decimal("0.01")
    assert sum(Decimal(g["estimated_cost"]) for g in groups) == Decimal("0.03")
    provider_group = next(g for g in groups if g["usage_sources"]["provider"] == 1)
    assert provider_group["pricing_version"] == "2026-01"


def test_report_lists_scope_usage_warnings_and_exhaustion() -> None:
    ledger = _ledger()
    ledger.set_scope_limit(
        ScopeLimit("agent:a", max_total_tokens=10, warn_fraction=0.5), reason="t"
    )
    ledger.reserve("r1", tokens=6, scopes=["agent:a"])
    report = ledger.report()
    entry = next(s for s in report["scopes"] if s["scope_key"] == "agent:a")
    assert entry["remaining"]["total_tokens"] == 4
    assert entry["exhausted"] is False
    assert entry["warning"]["dimension"] == "total_tokens"
    assert report["warnings"][0]["scope_key"] == "agent:a"


def test_legacy_rows_written_before_migration_12_remain_readable() -> None:
    db = SqliteDatabase(":memory:")
    apply_migrations(db)
    db.execute(
        """
        INSERT INTO provider_budget_ledger (
            reservation_id, state, reserved_tokens, estimated_cost_usd, actual_tokens,
            actual_cost_usd, usage_json, created_at, updated_at
        ) VALUES ('legacy-1', 'settled', 0, 0.5, 10, 0.25, NULL, '2026-01-01', '2026-01-01')
        """
    )
    ledger = BudgetLedger(BudgetLimits(max_tokens=1000, max_cost_usd=10.0), database=db)
    snap = ledger.snapshot()
    assert snap.used_tokens == 10
    assert snap.used_cost_usd == 0.25
    assert snap.estimated_cost_usd == 0.5


def test_schema_version_includes_scoped_budget_accounting() -> None:
    db = SqliteDatabase(":memory:")
    assert apply_migrations(db) >= 12
    assert current_schema_version(db) >= 12


# ------------------------------------------------------------- router settlement


class _CountingProvider(MockProvider):
    """Returns the configured usage and counts provider calls."""

    def __init__(self, name: str, usage: ModelUsage, content: str = "generated text") -> None:
        super().__init__(name=name)
        self._usage = usage
        self._content = content
        self.calls = 0

    def generate(self, request):  # type: ignore[override]
        self.calls += 1
        return ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=request.model or "mock-fast",
            content=self._content,
            usage=self._usage,
        )


def _request(provider: str, **overrides: object) -> ModelRequest:
    values: dict[str, object] = {
        "request_id": "req-1",
        "messages": (ModelMessage(role="user", content="hello there"),),
        "model": "mock-fast",
        "provider": provider,
    }
    values.update(overrides)
    return ModelRequest(**values)  # type: ignore[arg-type]


def _router(provider: _CountingProvider, ledger: BudgetLedger, catalog=None) -> ModelRouter:
    registry = ProviderRegistry()
    registry.register(
        provider, ProviderConfig(name=provider.name, kind="mock", default_model="mock-fast")
    )
    return ModelRouter(
        registry,
        default_provider=provider.name,
        default_model="mock-fast",
        budget_ledger=ledger,
        pricing_catalog=catalog,
        sleep=lambda _s: None,
    )


def test_router_labels_zero_reported_usage_as_estimated_not_provider() -> None:
    provider = _CountingProvider("zero-usage", ModelUsage())
    ledger = _ledger()
    result = _router(provider, ledger).generate(_request("zero-usage"))

    assert result.response.usage.usage_source == "estimated"
    record = ledger.usage_records()[0]
    assert record.usage_source == "estimated"
    assert ledger.report()["usage_sources"]["estimated"] == 1
    assert ledger.report()["usage_sources"]["provider"] == 0


def test_router_labels_provider_reported_usage_as_provider() -> None:
    provider = _CountingProvider("reports", ModelUsage(input_tokens=10, output_tokens=5))
    ledger = _ledger()
    result = _router(provider, ledger).generate(_request("reports"))
    assert result.response.usage.usage_source == "provider"
    assert ledger.usage_records()[0].usage_source == "provider"
    assert ledger.snapshot().provider_reported_requests == 1


def test_router_records_cached_tokens_and_versioned_price() -> None:
    catalog = PricingCatalog(
        {
            "mock-test:mock-fast": ModelPricing(
                "0.01",
                "0.02",
                cached_input_per_1k_usd="0.001",
                pricing_version="2026-01",
                effective_from="2026-01-01",
            )
        },
        clock=lambda: NOW,
    )
    provider = _CountingProvider(
        "mock-test",
        ModelUsage(input_tokens=1000, output_tokens=500, cached_input_tokens=400),
    )
    ledger = _ledger()
    _router(provider, ledger, catalog).generate(_request("mock-test"))
    record = ledger.usage_records()[0]
    assert record.cached_input_tokens == 400
    assert record.pricing_version == "2026-01"
    assert record.actual_cost_decimal is None
    assert record.estimated_cost_decimal == "0.01640000"
    assert ledger.snapshot().cached_input_tokens == 400


def test_router_does_not_fabricate_cost_for_unpriced_model(monkeypatch) -> None:
    provider = _CountingProvider("nopricing", ModelUsage(input_tokens=10, output_tokens=5))
    ledger = _ledger()
    router = _router(provider, ledger)
    # No catalog entry and no model spec: the only honest answer is "unknown".
    monkeypatch.setattr(router, "_model_spec", lambda _provider, _model: None)
    result = router.generate(_request("nopricing"))
    assert result.cost_status == "unknown"
    assert result.response.usage.estimated_cost_usd is None
    assert result.response.usage.pricing_version is None
    assert result.response.usage.estimated_cost_usd is None
    assert ledger.snapshot().unknown_cost_requests == 1


def test_router_refuses_before_any_provider_call_when_scope_is_exhausted() -> None:
    provider = _CountingProvider("gated", ModelUsage(input_tokens=1, output_tokens=1))
    ledger = _ledger()
    ledger.set_scope_limit(ScopeLimit("agent:spent", max_total_tokens=1), reason="test")
    ledger.reserve("previous", tokens=1, scopes=["agent:spent"])
    ledger.commit("previous", actual_tokens=1, usage_source="provider", scopes=["agent:spent"])

    with pytest.raises(BudgetExceededError) as refused:
        _router(provider, ledger).generate(_request("gated", metadata={"agent_id": "spent"}))
    assert provider.calls == 0
    assert refused.value.details["scope_key"] == "agent:spent"


def test_router_releases_reservation_when_provider_fails_before_usage() -> None:
    class _Down(_CountingProvider):
        def generate(self, request):  # type: ignore[override]
            self.calls += 1
            raise ProviderUnavailableError("down", provider=self.name)

    provider = _Down("down", ModelUsage())
    ledger = _ledger(max_tokens=10_000)
    with pytest.raises(ProviderUnavailableError):
        _router(provider, ledger).generate(_request("down"))
    snap = ledger.snapshot()
    assert snap.reserved_tokens == 0
    assert snap.released_requests == 1


# -------------------------------------------------------- concurrency (SQLite)


def test_concurrent_reservations_on_one_database_cannot_oversubscribe(tmp_path) -> None:
    path = str(tmp_path / "budget.db")
    setup = SqliteDatabase(path)
    apply_migrations(setup)
    limits = BudgetLimits(max_tokens=100, max_cost_usd=1000.0)
    admitted: list[str] = []
    refused: list[str] = []
    guard = threading.Lock()
    barrier = threading.Barrier(8)

    def attempt(index: int) -> None:
        ledger = BudgetLedger(limits, database=SqliteDatabase(path))
        barrier.wait()
        try:
            ledger.reserve(f"w{index}", tokens=30)
            with guard:
                admitted.append(f"w{index}")
        except BudgetExceededError:
            with guard:
                refused.append(f"w{index}")

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(admitted) == 3  # 3 * 30 = 90 <= 100; a fourth would reach 120
    assert len(refused) == 5
    check = BudgetLedger(limits, database=SqliteDatabase(path))
    assert check.snapshot().reserved_tokens == 90


def test_mock_provider_heuristic_counts_are_labelled_estimated() -> None:
    from agent_core.providers.mock import MockProvider as _Mock

    ledger = _ledger()
    registry = ProviderRegistry()
    registry.register(
        _Mock(name="mock"), ProviderConfig(name="mock", kind="mock", default_model="mock-fast")
    )
    router = ModelRouter(
        registry,
        default_provider="mock",
        default_model="mock-fast",
        budget_ledger=ledger,
        sleep=lambda _s: None,
    )
    result = router.generate(_request("mock"))
    assert result.response.usage.input_tokens > 0
    assert result.response.usage.usage_source == "estimated"
    assert ledger.report()["usage_sources"] == {"provider": 0, "estimated": 1, "unknown": 0}
