"""Provider intelligence: circuit breaker, pricing catalog, usage/budget ledger,
and performance tracking."""

from __future__ import annotations

import json
import math
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from ..errors import BudgetExceededError, CircuitOpenError
from ..persistence.database import SqliteDatabase


def _finite_non_negative(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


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

    def __post_init__(self) -> None:
        rates = (
            ("input_per_1k_usd", self.input_per_1k_usd),
            ("output_per_1k_usd", self.output_per_1k_usd),
            ("cached_input_per_1k_usd", self.cached_input_per_1k_usd),
        )
        for name, rate in rates:
            if rate is None:
                continue
            if not _finite_non_negative(rate):
                raise ValueError(f"{name} must be a finite non-negative number")
        if not isinstance(self.pricing_version, str) or not self.pricing_version.strip():
            raise ValueError("pricing_version must be a non-empty string")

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
    cost_status: str = "unknown"
    agent_id: str | None = None


@dataclass(frozen=True, slots=True)
class BudgetLimits:
    max_tokens: int = 100_000
    max_cost_usd: float = 10.0
    fail_on_unknown_pricing: bool = False

    def __post_init__(self) -> None:
        if (
            isinstance(self.max_tokens, bool)
            or not isinstance(self.max_tokens, int)
            or self.max_tokens < 0
        ):
            raise ValueError("max_tokens must be a non-negative integer")
        if not _finite_non_negative(self.max_cost_usd):
            raise ValueError("max_cost_usd must be a finite non-negative number")
        if not isinstance(self.fail_on_unknown_pricing, bool):
            raise ValueError("fail_on_unknown_pricing must be a boolean")


@dataclass(frozen=True, slots=True)
class BudgetSnapshot:
    used_tokens: int
    reserved_tokens: int
    used_cost_usd: float
    reserved_cost_usd: float
    remaining_tokens: int
    remaining_cost_usd: float
    unknown_cost_requests: int = 0
    estimated_cost_usd: float = 0.0
    reported_actual_cost_usd: float = 0.0
    uncertain_requests: int = 0
    active_reservations: int = 0

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable view of the ledger state."""
        return {
            "used_tokens": self.used_tokens,
            "reserved_tokens": self.reserved_tokens,
            "used_cost_usd": self.used_cost_usd,
            "reserved_cost_usd": self.reserved_cost_usd,
            "remaining_tokens": self.remaining_tokens,
            "remaining_cost_usd": self.remaining_cost_usd,
            "unknown_cost_requests": self.unknown_cost_requests,
            "estimated_cost_usd": self.estimated_cost_usd,
            "reported_actual_cost_usd": self.reported_actual_cost_usd,
            "uncertain_requests": self.uncertain_requests,
            "active_reservations": self.active_reservations,
        }


class BudgetLedger:
    """Thread-safe token and cost ledger, optionally persisted in SQLite.

    Reservations and settlements are keyed by request id. SQLite mode performs
    budget checks and state changes inside ``BEGIN IMMEDIATE`` transactions so
    independent ledger instances cannot oversubscribe the same budget.
    """

    def __init__(
        self,
        limits: BudgetLimits | None = None,
        *,
        database: SqliteDatabase | None = None,
    ) -> None:
        self._limits = limits or BudgetLimits()
        self._database = database
        self._lock = threading.RLock()
        self._used_tokens = 0
        self._reserved_tokens = 0
        self._used_cost = 0.0
        self._used_estimated_cost = 0.0
        self._used_actual_cost = 0.0
        self._reserved_cost = 0.0
        self._unknown_cost_requests = 0
        self._reservations: dict[str, tuple[int, float | None]] = {}
        self._uncertain_ids: set[str] = set()
        self._settled_ids: set[str] = set()
        self._usage_records: list[UsageRecord] = []

    @property
    def limits(self) -> BudgetLimits:
        return self._limits

    @staticmethod
    def _validate_id(reservation_id: str) -> None:
        if not isinstance(reservation_id, str) or not reservation_id.strip():
            raise ValueError("reservation_id must be a non-empty string")

    @staticmethod
    def _validate_tokens(tokens: int, *, field: str) -> int:
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
            raise ValueError(f"{field} must be a non-negative integer")
        return tokens

    @staticmethod
    def _validate_cost(cost_usd: float | None, *, field: str) -> float | None:
        if cost_usd is None:
            return None
        if not _finite_non_negative(cost_usd):
            raise ValueError(f"{field} must be a finite non-negative number")
        return float(cost_usd)

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()

    def reserve(
        self,
        reservation_id: str,
        *,
        tokens: int,
        cost_usd: float | None = 0.0,
        cost_known: bool = True,
    ) -> None:
        self._validate_id(reservation_id)
        tokens = self._validate_tokens(tokens, field="tokens")
        estimated_cost = self._validate_cost(cost_usd, field="cost_usd")
        if not isinstance(cost_known, bool):
            raise ValueError("cost_known must be a boolean")
        if not cost_known:
            estimated_cost = None
        elif estimated_cost is None:
            cost_known = False
        if not cost_known and self._limits.fail_on_unknown_pricing:
            raise BudgetExceededError(
                "Pricing unavailable and fail_on_unknown_pricing is enabled",
                details={"reason": "unknown_pricing"},
            )

        if self._database is not None:
            self._reserve_persisted(reservation_id, tokens, estimated_cost)
            return
        with self._lock:
            if reservation_id in self._settled_ids:
                return
            current = self._reservations.get(reservation_id)
            if current is not None:
                if current != (tokens, estimated_cost):
                    raise ValueError("reservation_id was reused with different budget values")
                return
            if self._used_tokens + self._reserved_tokens + tokens > self._limits.max_tokens:
                raise BudgetExceededError(
                    "Token budget exceeded", details={"reason": "token_budget"}
                )
            reserve_cost = estimated_cost or 0.0
            if (
                estimated_cost is not None
                and self._used_cost + self._reserved_cost + reserve_cost > self._limits.max_cost_usd
            ):
                raise BudgetExceededError("Cost budget exceeded", details={"reason": "cost_budget"})
            self._reserved_tokens += tokens
            self._reserved_cost += reserve_cost
            self._reservations[reservation_id] = (tokens, estimated_cost)

    def _reserve_persisted(
        self, reservation_id: str, tokens: int, estimated_cost: float | None
    ) -> None:
        assert self._database is not None
        with self._database.transaction() as connection:
            existing = connection.execute(
                "SELECT state, reserved_tokens, estimated_cost_usd "
                "FROM provider_budget_ledger WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if existing is not None and existing["state"] != "released":
                if existing["state"] in {"reserved", "uncertain"} and (
                    int(existing["reserved_tokens"]) != tokens
                    or (
                        float(existing["estimated_cost_usd"])
                        if existing["estimated_cost_usd"] is not None
                        else None
                    )
                    != estimated_cost
                ):
                    raise ValueError("reservation_id was reused with different budget values")
                return
            totals = connection.execute(
                """
                SELECT
                    COALESCE(
                        SUM(CASE WHEN state = 'settled' THEN actual_tokens ELSE 0 END), 0
                    ) AS used_tokens,
                    COALESCE(
                        SUM(CASE WHEN state IN ('reserved', 'uncertain')
                            THEN reserved_tokens ELSE 0 END), 0
                    ) AS reserved_tokens,
                    COALESCE(
                        SUM(CASE WHEN state = 'settled' THEN
                            COALESCE(actual_cost_usd, estimated_cost_usd, 0) ELSE 0 END), 0
                    ) AS used_cost,
                    COALESCE(
                        SUM(CASE WHEN state IN ('reserved', 'uncertain') THEN
                            COALESCE(estimated_cost_usd, 0) ELSE 0 END), 0
                    ) AS reserved_cost
                FROM provider_budget_ledger
                """
            ).fetchone()
            used_tokens = int(totals["used_tokens"])
            reserved_tokens = int(totals["reserved_tokens"])
            used_cost = float(totals["used_cost"])
            reserved_cost = float(totals["reserved_cost"])
            if used_tokens + reserved_tokens + tokens > self._limits.max_tokens:
                raise BudgetExceededError(
                    "Token budget exceeded", details={"reason": "token_budget"}
                )
            if (
                estimated_cost is not None
                and used_cost + reserved_cost + estimated_cost > self._limits.max_cost_usd
            ):
                raise BudgetExceededError("Cost budget exceeded", details={"reason": "cost_budget"})
            now = self._now()
            connection.execute(
                """
                INSERT INTO provider_budget_ledger (
                    reservation_id, state, reserved_tokens, estimated_cost_usd,
                    actual_tokens, actual_cost_usd, usage_json, created_at, updated_at
                ) VALUES (?, 'reserved', ?, ?, NULL, NULL, NULL, ?, ?)
                ON CONFLICT(reservation_id) DO UPDATE SET
                    state = 'reserved', reserved_tokens = excluded.reserved_tokens,
                    estimated_cost_usd = excluded.estimated_cost_usd,
                    actual_tokens = NULL, actual_cost_usd = NULL, usage_json = NULL,
                    updated_at = excluded.updated_at
                """,
                (reservation_id, tokens, estimated_cost, now, now),
            )

    def commit(
        self,
        reservation_id: str,
        *,
        actual_tokens: int,
        actual_cost_usd: float | None = None,
        estimated_cost_usd: float | None = None,
        cost_known: bool | None = None,
        usage_record: UsageRecord | None = None,
    ) -> None:
        self._validate_id(reservation_id)
        actual_tokens = self._validate_tokens(actual_tokens, field="actual_tokens")
        actual_cost = self._validate_cost(actual_cost_usd, field="actual_cost_usd")
        estimated_cost = self._validate_cost(estimated_cost_usd, field="estimated_cost_usd")
        if cost_known is not None and not isinstance(cost_known, bool):
            raise ValueError("cost_known must be a boolean or None")
        if cost_known is False:
            actual_cost = None
        accounted_cost = actual_cost if actual_cost is not None else estimated_cost

        if self._database is not None:
            self._commit_persisted(
                reservation_id,
                actual_tokens,
                actual_cost,
                estimated_cost,
                usage_record,
            )
            return
        with self._lock:
            if reservation_id in self._settled_ids:
                return
            _, reserved_estimate = self._reservations.pop(reservation_id, (0, None))
            self._uncertain_ids.discard(reservation_id)
            if estimated_cost is None:
                estimated_cost = reserved_estimate
            accounted_cost = actual_cost if actual_cost is not None else estimated_cost
            self._reserved_tokens = sum(tokens for tokens, _ in self._reservations.values())
            self._reserved_cost = sum(cost or 0.0 for _, cost in self._reservations.values())
            self._used_tokens += actual_tokens
            if actual_cost is not None:
                self._used_actual_cost += actual_cost
            if estimated_cost is not None:
                self._used_estimated_cost += estimated_cost
            if accounted_cost is None:
                self._unknown_cost_requests += 1
            else:
                self._used_cost += accounted_cost
            self._settled_ids.add(reservation_id)
            if usage_record is not None:
                self._usage_records.append(usage_record)

    def _commit_persisted(
        self,
        reservation_id: str,
        actual_tokens: int,
        actual_cost: float | None,
        estimated_cost: float | None,
        usage_record: UsageRecord | None,
    ) -> None:
        assert self._database is not None
        with self._database.transaction() as connection:
            existing = connection.execute(
                "SELECT state, estimated_cost_usd FROM provider_budget_ledger "
                "WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if existing is not None and existing["state"] == "settled":
                return
            reserved_estimate = (
                float(existing["estimated_cost_usd"])
                if existing is not None and existing["estimated_cost_usd"] is not None
                else None
            )
            settled_estimate = estimated_cost if estimated_cost is not None else reserved_estimate
            now = self._now()
            usage_json = json.dumps(asdict(usage_record), sort_keys=True) if usage_record else None
            connection.execute(
                """
                INSERT INTO provider_budget_ledger (
                    reservation_id, state, reserved_tokens, estimated_cost_usd,
                    actual_tokens, actual_cost_usd, usage_json, created_at, updated_at
                ) VALUES (?, 'settled', 0, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(reservation_id) DO UPDATE SET
                    state = 'settled', reserved_tokens = excluded.reserved_tokens,
                    estimated_cost_usd = excluded.estimated_cost_usd,
                    actual_tokens = excluded.actual_tokens,
                    actual_cost_usd = excluded.actual_cost_usd,
                    usage_json = excluded.usage_json, updated_at = excluded.updated_at
                """,
                (
                    reservation_id,
                    settled_estimate,
                    actual_tokens,
                    actual_cost,
                    usage_json,
                    now,
                    now,
                ),
            )

    def mark_uncertain(self, reservation_id: str) -> None:
        """Keep a reservation charged when a streamed call ends without final usage."""
        self._validate_id(reservation_id)
        if self._database is not None:
            with self._database.transaction() as connection:
                connection.execute(
                    """
                    UPDATE provider_budget_ledger SET state = 'uncertain', updated_at = ?
                    WHERE reservation_id = ? AND state = 'reserved'
                    """,
                    (self._now(), reservation_id),
                )
            return
        with self._lock:
            if reservation_id in self._reservations:
                self._uncertain_ids.add(reservation_id)

    def release(self, reservation_id: str) -> None:
        self._validate_id(reservation_id)
        if self._database is not None:
            with self._database.transaction() as connection:
                connection.execute(
                    """
                    UPDATE provider_budget_ledger SET state = 'released', updated_at = ?
                    WHERE reservation_id = ? AND state IN ('reserved', 'uncertain')
                    """,
                    (self._now(), reservation_id),
                )
            return
        with self._lock:
            self._reservations.pop(reservation_id, None)
            self._uncertain_ids.discard(reservation_id)
            self._reserved_tokens = sum(tokens for tokens, _ in self._reservations.values())
            self._reserved_cost = sum(cost or 0.0 for _, cost in self._reservations.values())

    def usage_records(self) -> tuple[UsageRecord, ...]:
        if self._database is not None:
            rows = self._database.query_all(
                "SELECT usage_json FROM provider_budget_ledger "
                "WHERE state = 'settled' AND usage_json IS NOT NULL ORDER BY created_at, rowid"
            )
            return tuple(UsageRecord(**json.loads(row["usage_json"])) for row in rows)
        with self._lock:
            return tuple(self._usage_records)

    def reset(self) -> int:
        """Clear all ledger state (usage, reservations, settlements).

        Returns the number of records removed (persisted rows or in-memory
        entries).  The configured limits are unchanged.  This is an operator
        action (``POST /v1/budget/reset``): it erases the accounting history,
        so it exists for budget rollover or after an incident, never
        automatically.
        """
        if self._database is not None:
            with self._database.transaction() as connection:
                row = connection.execute(
                    "SELECT COUNT(*) AS n FROM provider_budget_ledger"
                ).fetchone()
                removed = int(row["n"]) if row is not None else 0
                connection.execute("DELETE FROM provider_budget_ledger")
            return removed
        with self._lock:
            removed = (
                len(self._reservations)
                + len(self._uncertain_ids)
                + len(self._settled_ids)
                + len(self._usage_records)
            )
            self._reservations.clear()
            self._uncertain_ids.clear()
            self._settled_ids.clear()
            self._usage_records.clear()
            self._used_tokens = 0
            self._reserved_tokens = 0
            self._used_cost = 0.0
            self._used_estimated_cost = 0.0
            self._used_actual_cost = 0.0
            self._reserved_cost = 0.0
            self._unknown_cost_requests = 0
            return removed

    def snapshot(self) -> BudgetSnapshot:
        if self._database is not None:
            totals = self._database.query_one(
                """
                SELECT
                    COALESCE(
                        SUM(CASE WHEN state = 'settled' THEN actual_tokens ELSE 0 END), 0
                    ) AS used_tokens,
                    COALESCE(
                        SUM(CASE WHEN state IN ('reserved', 'uncertain')
                            THEN reserved_tokens ELSE 0 END), 0
                    ) AS reserved_tokens,
                    COALESCE(
                        SUM(CASE WHEN state = 'settled' THEN
                            COALESCE(actual_cost_usd, estimated_cost_usd, 0) ELSE 0 END), 0
                    ) AS used_cost,
                    COALESCE(
                        SUM(CASE WHEN state IN ('reserved', 'uncertain') THEN
                            COALESCE(estimated_cost_usd, 0) ELSE 0 END), 0
                    ) AS reserved_cost,
                    COALESCE(
                        SUM(CASE WHEN state = 'settled' THEN
                            COALESCE(estimated_cost_usd, 0) ELSE 0 END), 0
                    ) AS estimated_cost,
                    COALESCE(
                        SUM(CASE WHEN state = 'settled' THEN
                            COALESCE(actual_cost_usd, 0) ELSE 0 END), 0
                    ) AS actual_cost,
                    COALESCE(
                        SUM(CASE WHEN state = 'settled' AND actual_cost_usd IS NULL
                            AND estimated_cost_usd IS NULL THEN 1 ELSE 0 END), 0
                    ) AS unknown_cost_requests,
                    COALESCE(
                        SUM(CASE WHEN state = 'uncertain' THEN 1 ELSE 0 END), 0
                    ) AS uncertain_requests,
                    COALESCE(
                        SUM(CASE WHEN state IN ('reserved', 'uncertain') THEN 1 ELSE 0 END), 0
                    ) AS active_reservations
                FROM provider_budget_ledger
                """
            )
            assert totals is not None
            return self._snapshot(
                used_tokens=int(totals["used_tokens"]),
                reserved_tokens=int(totals["reserved_tokens"]),
                used_cost=float(totals["used_cost"]),
                reserved_cost=float(totals["reserved_cost"]),
                estimated_cost=float(totals["estimated_cost"]),
                actual_cost=float(totals["actual_cost"]),
                unknown_cost_requests=int(totals["unknown_cost_requests"]),
                uncertain_requests=int(totals["uncertain_requests"]),
                active_reservations=int(totals["active_reservations"]),
            )
        with self._lock:
            reserved_tokens = sum(tokens for tokens, _ in self._reservations.values())
            reserved_cost = sum(cost or 0.0 for _, cost in self._reservations.values())
            self._reserved_tokens = reserved_tokens
            self._reserved_cost = reserved_cost
            return self._snapshot(
                used_tokens=self._used_tokens,
                reserved_tokens=reserved_tokens,
                used_cost=self._used_cost,
                reserved_cost=reserved_cost,
                estimated_cost=self._used_estimated_cost,
                actual_cost=self._used_actual_cost,
                unknown_cost_requests=self._unknown_cost_requests,
                uncertain_requests=len(self._uncertain_ids),
                active_reservations=len(self._reservations),
            )

    def _snapshot(
        self,
        *,
        used_tokens: int,
        reserved_tokens: int,
        used_cost: float,
        reserved_cost: float,
        estimated_cost: float,
        actual_cost: float,
        unknown_cost_requests: int,
        uncertain_requests: int,
        active_reservations: int,
    ) -> BudgetSnapshot:
        return BudgetSnapshot(
            used_tokens=used_tokens,
            reserved_tokens=reserved_tokens,
            used_cost_usd=round(used_cost, 6),
            reserved_cost_usd=round(reserved_cost, 6),
            remaining_tokens=max(0, self._limits.max_tokens - used_tokens - reserved_tokens),
            remaining_cost_usd=round(
                max(0.0, self._limits.max_cost_usd - used_cost - reserved_cost), 6
            ),
            unknown_cost_requests=unknown_cost_requests,
            estimated_cost_usd=round(estimated_cost, 6),
            reported_actual_cost_usd=round(actual_cost, 6),
            uncertain_requests=uncertain_requests,
            active_reservations=active_reservations,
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
