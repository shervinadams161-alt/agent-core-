"""Provider intelligence: circuit breaker, pricing catalog, usage/budget ledger, and performance tracking."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Callable

from ..errors import BudgetExceededError, CircuitOpenError


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """Thread-safe circuit breaker per provider."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        recovery_timeout_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = max(1, failure_threshold)
        self._recovery_s = max(0.1, recovery_timeout_s)
        self._clock = clock
        self._lock = threading.RLock()
        self._states: dict[str, CircuitState] = {}
        self._failures: dict[str, int] = {}
        self._opened_at: dict[str, float] = {}

    def state(self, provider_id: str) -> CircuitState:
        with self._lock:
            st = self._states.get(provider_id, CircuitState.CLOSED)
            if st == CircuitState.OPEN:
                elapsed = self._clock() - self._opened_at.get(provider_id, 0.0)
                if elapsed >= self._recovery_s:
                    self._states[provider_id] = CircuitState.HALF_OPEN
                    return CircuitState.HALF_OPEN
            return st

    def allow_request(self, provider_id: str) -> bool:
        return self.state(provider_id) != CircuitState.OPEN

    def ensure_allowed(self, provider_id: str) -> None:
        if not self.allow_request(provider_id):
            raise CircuitOpenError(f"Circuit breaker is open for provider {provider_id!r}")

    def record_success(self, provider_id: str) -> None:
        with self._lock:
            self._failures[provider_id] = 0
            self._states[provider_id] = CircuitState.CLOSED

    def record_failure(self, provider_id: str) -> CircuitState:
        with self._lock:
            count = self._failures.get(provider_id, 0) + 1
            self._failures[provider_id] = count
            if count >= self._threshold:
                self._states[provider_id] = CircuitState.OPEN
                self._opened_at[provider_id] = self._clock()
            return self._states.get(provider_id, CircuitState.CLOSED)


@dataclass(frozen=True, slots=True)
class ModelPricing:
    """Per-model token pricing rates in USD per 1,000 tokens."""

    input_per_1k_usd: float
    output_per_1k_usd: float
    cached_input_per_1k_usd: float | None = None
    pricing_version: str = "v1"

    def calculate_cost(
        self,
        *,
        input_tokens: int,
        output_tokens: int,
        cached_input_tokens: int = 0,
    ) -> float:
        non_cached = max(0, input_tokens - max(0, cached_input_tokens))
        cached = max(0, cached_input_tokens)
        cached_rate = (
            self.cached_input_per_1k_usd
            if self.cached_input_per_1k_usd is not None
            else self.input_per_1k_usd
        )
        cost = (
            (non_cached / 1000.0) * self.input_per_1k_usd
            + (cached / 1000.0) * cached_rate
            + (max(0, output_tokens) / 1000.0) * self.output_per_1k_usd
        )
        return round(cost, 8)


class PricingCatalog:
    """Configurable per-provider/model pricing table without universal hardcoded rates."""

    def __init__(self, entries: dict[str, ModelPricing] | None = None) -> None:
        self._lock = threading.RLock()
        self._entries: dict[str, ModelPricing] = dict(entries or {})

    def set_pricing(self, key: str, pricing: ModelPricing) -> None:
        """Register pricing under ``'provider:model'`` or ``'model'``."""
        with self._lock:
            self._entries[key] = pricing

    def get_pricing(self, provider: str, model: str) -> ModelPricing | None:
        with self._lock:
            return self._entries.get(f"{provider}:{model}") or self._entries.get(model)

    def calculate_cost(
        self,
        provider: str,
        model: str,
        *,
        input_tokens: int,
        output_tokens: int,
        cached_input_tokens: int = 0,
        fallback_capabilities: Any | None = None,
    ) -> tuple[float | None, str | None]:
        """Return ``(cost_usd, pricing_version)`` or ``(None, None)`` when pricing is unknown."""
        pricing = self.get_pricing(provider, model)
        if pricing is not None:
            return (
                pricing.calculate_cost(
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_input_tokens=cached_input_tokens,
                ),
                pricing.pricing_version,
            )
        if fallback_capabilities is not None:
            in_rate = getattr(fallback_capabilities, "input_cost_per_1k_tokens", None)
            out_rate = getattr(fallback_capabilities, "output_cost_per_1k_tokens", None)
            if in_rate is not None and out_rate is not None:
                cap_pricing = ModelPricing(
                    input_per_1k_usd=float(in_rate),
                    output_per_1k_usd=float(out_rate),
                    pricing_version="model_spec",
                )
                return (
                    cap_pricing.calculate_cost(
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        cached_input_tokens=cached_input_tokens,
                    ),
                    cap_pricing.pricing_version,
                )
        return None, None


@dataclass(frozen=True, slots=True)
class UsageRecord:
    request_id: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int
    total_tokens: int
    pricing_version: str | None
    estimated_cost_usd: float | None
    actual_cost_usd: float | None
    cost_known: bool


@dataclass(frozen=True, slots=True)
class BudgetLimits:
    max_tokens: int = 100_000
    max_cost_usd: float = 10.0
    fail_on_unknown_pricing: bool = False


@dataclass(frozen=True, slots=True)
class BudgetSnapshot:
    used_tokens: int
    reserved_tokens: int
    used_cost_usd: float
    reserved_cost_usd: float
    remaining_tokens: int
    remaining_cost_usd: float
    unknown_cost_requests: int = 0


class BudgetLedger:
    """Thread-safe token and cost budget reservation, reconciliation & settlement ledger."""

    def __init__(self, limits: BudgetLimits | None = None) -> None:
        self._limits = limits or BudgetLimits()
        self._lock = threading.RLock()
        self._used_tokens = 0
        self._reserved_tokens = 0
        self._used_cost = 0.0
        self._reserved_cost = 0.0
        self._unknown_cost_requests = 0
        self._reservations: dict[str, tuple[int, float]] = {}
        self._settled_ids: set[str] = set()
        self._usage_records: list[UsageRecord] = []

    def reserve(
        self,
        reservation_id: str,
        *,
        tokens: int,
        cost_usd: float | None = 0.0,
        cost_known: bool = True,
    ) -> None:
        with self._lock:
            if reservation_id in self._settled_ids or reservation_id in self._reservations:
                return
            if not cost_known and self._limits.fail_on_unknown_pricing:
                raise BudgetExceededError("Pricing unavailable and fail_on_unknown_pricing is enabled")
            est_cost = float(cost_usd or 0.0) if cost_known else 0.0
            if self._used_tokens + self._reserved_tokens + tokens > self._limits.max_tokens:
                raise BudgetExceededError("Token budget exceeded")
            if cost_known and (self._used_cost + self._reserved_cost + est_cost > self._limits.max_cost_usd):
                raise BudgetExceededError("Cost budget exceeded")
            self._reserved_tokens += tokens
            self._reserved_cost += est_cost
            self._reservations[reservation_id] = (tokens, est_cost)

    def commit(
        self,
        reservation_id: str,
        *,
        actual_tokens: int,
        actual_cost_usd: float | None = 0.0,
        cost_known: bool = True,
        usage_record: UsageRecord | None = None,
    ) -> None:
        with self._lock:
            if reservation_id in self._settled_ids:
                return
            res_tok, res_cost = self._reservations.pop(reservation_id, (0, 0.0))
            self._reserved_tokens = max(0, self._reserved_tokens - res_tok)
            self._reserved_cost = max(0.0, self._reserved_cost - res_cost)
            self._used_tokens += max(0, actual_tokens)
            if cost_known and actual_cost_usd is not None:
                self._used_cost += max(0.0, float(actual_cost_usd))
            else:
                self._unknown_cost_requests += 1
            self._settled_ids.add(reservation_id)
            if usage_record is not None:
                self._usage_records.append(usage_record)

    def release(self, reservation_id: str) -> None:
        with self._lock:
            res_tok, res_cost = self._reservations.pop(reservation_id, (0, 0.0))
            self._reserved_tokens = max(0, self._reserved_tokens - res_tok)
            self._reserved_cost = max(0.0, self._reserved_cost - res_cost)

    def usage_records(self) -> tuple[UsageRecord, ...]:
        with self._lock:
            return tuple(self._usage_records)

    def snapshot(self) -> BudgetSnapshot:
        with self._lock:
            return BudgetSnapshot(
                used_tokens=self._used_tokens,
                reserved_tokens=self._reserved_tokens,
                used_cost_usd=round(self._used_cost, 6),
                reserved_cost_usd=round(self._reserved_cost, 6),
                remaining_tokens=max(0, self._limits.max_tokens - self._used_tokens - self._reserved_tokens),
                remaining_cost_usd=round(
                    max(0.0, self._limits.max_cost_usd - self._used_cost - self._reserved_cost), 6
                ),
                unknown_cost_requests=self._unknown_cost_requests,
            )


@dataclass
class _PerfStats:
    total_calls: int = 0
    success_calls: int = 0
    total_latency_ms: float = 0.0


class ProviderPerformanceTracker:
    """Tracks provider/model latency and success rates for routing decisions."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stats: dict[str, _PerfStats] = {}

    def record(self, key: str, *, succeeded: bool, latency_ms: float) -> None:
        with self._lock:
            st = self._stats.setdefault(key, _PerfStats())
            st.total_calls += 1
            if succeeded:
                st.success_calls += 1
            st.total_latency_ms += max(0.0, latency_ms)

    def success_rate(self, key: str) -> float:
        with self._lock:
            st = self._stats.get(key)
            if st is None or st.total_calls == 0:
                return 1.0
            return st.success_calls / st.total_calls

    def avg_latency_ms(self, key: str) -> float:
        with self._lock:
            st = self._stats.get(key)
            if st is None or st.total_calls == 0:
                return 0.0
            return st.total_latency_ms / st.total_calls
