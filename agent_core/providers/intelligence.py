"""Provider intelligence: circuit breaker, pricing catalog, usage/budget ledger,
and performance tracking."""

from __future__ import annotations

import json
import math
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from ..errors import BudgetExceededError, CircuitOpenError, ValidationError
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


COST_QUANTUM = Decimal("0.00000001")
_THOUSAND = Decimal(1000)
_MILLION_TO_THOUSAND = Decimal(1000)
SCOPE_KINDS = frozenset(
    {"supervisor", "coordination", "mission", "agent", "task", "role", "provider"}
)
_SCOPE_ID_RE = re.compile(r"^[A-Za-z0-9_.\-@]{1,200}$")
USAGE_SOURCES = frozenset({"provider", "estimated", "unknown"})
_USAGE_COUNTER = {"provider": "provider", "estimated": "estimated"}
PRICING_STATUSES = frozenset({"current", "stale", "model_spec", "provider_reported", "unknown"})
_MONEY_ERROR = "must be a finite non-negative number"


def to_decimal(value: object, *, field: str) -> Decimal:
    """Convert a money or rate input to an exact Decimal.

    Floats go through ``repr`` so ``0.1`` stays ``0.1``.  NaN, infinities, bools and
    negative values are rejected.
    """
    if isinstance(value, bool):
        raise ValueError(f"{field} {_MONEY_ERROR}")
    try:
        if isinstance(value, Decimal):
            result = value
        elif isinstance(value, int):
            result = Decimal(value)
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError(field)
            result = Decimal(repr(value))
        elif isinstance(value, str):
            result = Decimal(value.strip())
        else:
            raise ValueError(field)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} {_MONEY_ERROR}") from exc
    if not result.is_finite() or result < 0:
        raise ValueError(f"{field} {_MONEY_ERROR}")
    return result


def quantize_cost(value: Decimal, rounding: str = ROUND_HALF_UP) -> Decimal:
    return value.quantize(COST_QUANTUM, rounding=rounding)


def money_str(value: Decimal) -> str:
    """Fixed-point decimal string with eight places (never scientific notation)."""
    return format(quantize_cost(value), "f")


def scope_key(kind: str, identifier: str) -> str:
    """Build a budget scope key such as ``agent:research-1``."""
    if kind not in SCOPE_KINDS:
        raise ValueError(f"unknown budget scope kind {kind!r}")
    if not isinstance(identifier, str) or not _SCOPE_ID_RE.match(identifier):
        raise ValueError(f"invalid budget scope identifier {identifier!r}")
    return f"{kind}:{identifier}"


def split_scope_key(key: str) -> tuple[str, str]:
    kind, sep, identifier = str(key).partition(":")
    if not sep or kind not in SCOPE_KINDS or not _SCOPE_ID_RE.match(identifier):
        raise ValueError(f"invalid budget scope key {key!r}")
    return kind, identifier


def _is_token_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@dataclass(frozen=True, slots=True)
class ModelPricing:
    """Per-model token rates in USD per 1,000 tokens, as exact decimals.

    ``effective_from`` (ISO date or datetime) versions the record.  Numbers given as
    floats are converted through ``repr``; nothing is stored as a binary float.
    """

    input_per_1k_usd: Decimal
    output_per_1k_usd: Decimal
    cached_input_per_1k_usd: Decimal | None = None
    pricing_version: str = "v1"
    effective_from: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "input_per_1k_usd", to_decimal(self.input_per_1k_usd, field="input_per_1k_usd")
        )
        object.__setattr__(
            self,
            "output_per_1k_usd",
            to_decimal(self.output_per_1k_usd, field="output_per_1k_usd"),
        )
        if self.cached_input_per_1k_usd is not None:
            object.__setattr__(
                self,
                "cached_input_per_1k_usd",
                to_decimal(self.cached_input_per_1k_usd, field="cached_input_per_1k_usd"),
            )
        if not isinstance(self.pricing_version, str) or not self.pricing_version.strip():
            raise ValueError("pricing_version must be a non-empty string")
        if self.effective_from is not None:
            _parse_effective(self.effective_from)

    def calculate_cost_decimal(
        self,
        *,
        input_tokens: int,
        output_tokens: int,
        cached_input_tokens: int = 0,
    ) -> Decimal:
        """Exact cost in USD, rounded half-up to 1e-8.

        ``input_tokens`` includes cached tokens (provider convention).  Cached tokens
        are priced at the cached rate when one exists, otherwise at the input rate.
        """
        for name, value in (
            ("input_tokens", input_tokens),
            ("output_tokens", output_tokens),
            ("cached_input_tokens", cached_input_tokens),
        ):
            if not _is_token_count(value):
                raise ValueError(f"{name} must be a non-negative integer")
        cached = min(cached_input_tokens, input_tokens)
        non_cached = input_tokens - cached
        cached_rate = (
            self.cached_input_per_1k_usd
            if self.cached_input_per_1k_usd is not None
            else self.input_per_1k_usd
        )
        cost = (
            Decimal(non_cached) * self.input_per_1k_usd
            + Decimal(cached) * cached_rate
            + Decimal(output_tokens) * self.output_per_1k_usd
        ) / _THOUSAND
        return quantize_cost(cost)

    def calculate_cost(
        self,
        *,
        input_tokens: int,
        output_tokens: int,
        cached_input_tokens: int = 0,
    ) -> float:
        return float(
            self.calculate_cost_decimal(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_input_tokens=cached_input_tokens,
            )
        )


def _per_1m_to_per_1k(rate_per_1m: str) -> Decimal:
    """Convert a USD per 1M tokens rate into exact USD per 1,000 tokens."""
    return Decimal(rate_per_1m) / _MILLION_TO_THOUSAND


def _parse_effective(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("effective_from must be an ISO-8601 date or datetime") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


DEFAULT_GEMINI_PRICING_VERSION = "gemini-2026-12"
DEFAULT_GEMINI_PRICING_EFFECTIVE_FROM = "2026-12-01"

#: Verified default Gemini USD token rates (per 1M tokens, stored as exact
#: per-1k Decimals) from official Google AI Studio documentation as of Dec 2026.
#: Override any entry via ``PricingCatalog(entries=...)`` or ``set_pricing()``.
DEFAULT_GEMINI_PRICING: dict[str, ModelPricing] = {
    "gemini-4-carbon": ModelPricing(
        input_per_1k_usd=_per_1m_to_per_1k("4.00"),
        output_per_1k_usd=_per_1m_to_per_1k("20.00"),
        cached_input_per_1k_usd=_per_1m_to_per_1k("0.20"),
        pricing_version=DEFAULT_GEMINI_PRICING_VERSION,
        effective_from=DEFAULT_GEMINI_PRICING_EFFECTIVE_FROM,
    ),
    "gemini-4-neon": ModelPricing(
        input_per_1k_usd=_per_1m_to_per_1k("3.00"),
        output_per_1k_usd=_per_1m_to_per_1k("15.00"),
        pricing_version=DEFAULT_GEMINI_PRICING_VERSION,
        effective_from=DEFAULT_GEMINI_PRICING_EFFECTIVE_FROM,
    ),
    "gemini-4-hydrogen": ModelPricing(
        input_per_1k_usd=_per_1m_to_per_1k("1.50"),
        output_per_1k_usd=_per_1m_to_per_1k("7.50"),
        pricing_version=DEFAULT_GEMINI_PRICING_VERSION,
        effective_from=DEFAULT_GEMINI_PRICING_EFFECTIVE_FROM,
    ),
    "gemini-helium": ModelPricing(
        input_per_1k_usd=_per_1m_to_per_1k("1.50"),
        output_per_1k_usd=_per_1m_to_per_1k("7.50"),
        pricing_version=DEFAULT_GEMINI_PRICING_VERSION,
        effective_from=DEFAULT_GEMINI_PRICING_EFFECTIVE_FROM,
    ),
    "gemini-3.5-flash-lite": ModelPricing(
        input_per_1k_usd=_per_1m_to_per_1k("0.30"),
        output_per_1k_usd=_per_1m_to_per_1k("2.50"),
        pricing_version=DEFAULT_GEMINI_PRICING_VERSION,
        effective_from=DEFAULT_GEMINI_PRICING_EFFECTIVE_FROM,
    ),
}


@dataclass(frozen=True, slots=True)
class PriceQuote:
    """The outcome of pricing one call.  ``cost_usd`` is None when pricing is unknown."""

    cost_usd: Decimal | None
    pricing_version: str | None
    pricing_status: str  # current | stale | model_spec | unknown
    source: str  # catalog | model_spec | none

    def __post_init__(self) -> None:
        if self.pricing_status not in PRICING_STATUSES:
            raise ValueError(f"unknown pricing status {self.pricing_status!r}")

    @property
    def known(self) -> bool:
        return self.cost_usd is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "cost_usd": str(self.cost_usd) if self.cost_usd is not None else None,
            "pricing_version": self.pricing_version,
            "pricing_status": self.pricing_status,
            "source": self.source,
        }


class PricingCatalog:
    """Versioned per-provider/model pricing.

    Entries are keyed ``'provider:model'`` or ``'model'``.  Several versions may be
    registered under one key.  The version in effect is the newest one whose
    ``effective_from`` is not after the call time.  A version older than
    ``max_age_days`` is reported as ``stale``.  Nothing is guessed: with no matching
    entry the cost is unknown.

    By default, :data:`DEFAULT_GEMINI_PRICING` is seeded into every new catalog
    and may be overridden per model (or per ``provider:model`` key) via
    ``entries`` or :meth:`set_pricing`.  Pass ``include_defaults=False`` to start
    with an empty catalog.
    """

    def __init__(
        self,
        entries: dict[str, ModelPricing] | None = None,
        *,
        max_age_days: float | None = None,
        clock: Callable[[], datetime] | None = None,
        include_defaults: bool = True,
    ) -> None:
        if max_age_days is not None and not (max_age_days > 0):
            raise ValueError("max_age_days must be positive")
        self._lock = threading.RLock()
        self._entries: dict[str, list[ModelPricing]] = {}
        self._max_age_days = max_age_days
        self._clock = clock or (lambda: datetime.now(UTC))
        if include_defaults:
            for key, pricing in DEFAULT_GEMINI_PRICING.items():
                self.set_pricing(key, pricing)
        for key, pricing in (entries or {}).items():
            self.set_pricing(key, pricing)

    def set_pricing(self, key: str, pricing: ModelPricing) -> None:
        """Replace every version under ``key`` with ``pricing``."""
        with self._lock:
            self._entries[key] = [pricing]

    def add_pricing_version(self, key: str, pricing: ModelPricing) -> None:
        """Register another dated version under ``key`` (old versions are kept)."""
        with self._lock:
            self._entries.setdefault(key, []).append(pricing)

    def _select(self, key: str, at: datetime) -> ModelPricing | None:
        versions = self._entries.get(key)
        if not versions:
            return None
        eligible: list[tuple[datetime, ModelPricing]] = []
        undated: list[ModelPricing] = []
        for version in versions:
            if version.effective_from is None:
                undated.append(version)
            else:
                effective = _parse_effective(version.effective_from)
                if effective <= at:
                    eligible.append((effective, version))
        if eligible:
            return max(eligible, key=lambda item: item[0])[1]
        if undated:
            return undated[-1]
        return None

    def get_pricing(
        self, provider: str, model: str, *, at: datetime | None = None
    ) -> ModelPricing | None:
        when = at or self._clock()
        cleaned_model = model[len("models/") :] if model.startswith("models/") else model
        with self._lock:
            return (
                self._select(f"{provider}:{model}", when)
                or (
                    self._select(f"{provider}:{cleaned_model}", when)
                    if cleaned_model != model
                    else None
                )
                or self._select(model, when)
                or (self._select(cleaned_model, when) if cleaned_model != model else None)
            )

    def price(
        self,
        provider: str,
        model: str,
        *,
        input_tokens: int,
        output_tokens: int,
        cached_input_tokens: int = 0,
        fallback_capabilities: Any | None = None,
        at: datetime | None = None,
    ) -> PriceQuote:
        when = at or self._clock()
        pricing = self.get_pricing(provider, model, at=when)
        if pricing is not None:
            status = "current"
            if self._max_age_days is not None and pricing.effective_from is not None:
                age = when - _parse_effective(pricing.effective_from)
                if age.total_seconds() > self._max_age_days * 86400:
                    status = "stale"
            cost = pricing.calculate_cost_decimal(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_input_tokens=cached_input_tokens,
            )
            return PriceQuote(cost, pricing.pricing_version, status, "catalog")
        if fallback_capabilities is not None:
            in_rate = getattr(fallback_capabilities, "input_cost_per_1k_tokens", None)
            out_rate = getattr(fallback_capabilities, "output_cost_per_1k_tokens", None)
            if in_rate is not None and out_rate is not None:
                spec_pricing = ModelPricing(
                    input_per_1k_usd=in_rate,
                    output_per_1k_usd=out_rate,
                    pricing_version="model_spec",
                )
                cost = spec_pricing.calculate_cost_decimal(
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_input_tokens=cached_input_tokens,
                )
                return PriceQuote(cost, "model_spec", "model_spec", "model_spec")
        return PriceQuote(None, None, "unknown", "none")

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
        """Legacy float interface: ``(cost_usd, pricing_version)`` or ``(None, None)``."""
        quote = self.price(
            provider,
            model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cached_input_tokens,
            fallback_capabilities=fallback_capabilities,
        )
        if quote.cost_usd is None:
            return None, None
        return float(quote.cost_usd), quote.pricing_version


@dataclass(frozen=True, slots=True)
class UsageRecord:
    """One settled provider call, as kept in the usage history.

    ``usage_source`` says where the token counts came from: ``provider`` (reported by
    the provider), ``estimated`` (computed locally because the provider reported
    nothing), or ``unknown``.  Decimal cost strings are exact; the float fields are
    for display only.
    """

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
    usage_source: str = "unknown"
    pricing_status: str = "unknown"
    scopes: tuple[str, ...] = ()
    estimated_cost_decimal: str | None = None
    actual_cost_decimal: str | None = None
    split_known: bool = True


@dataclass(frozen=True, slots=True)
class BudgetLimits:
    """Global (provider-wide) limits.  Per-scope limits are :class:`ScopeLimit`."""

    max_tokens: int = 100_000
    max_cost_usd: float = 10.0
    fail_on_unknown_pricing: bool = False
    warn_fraction: float = 0.8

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
        _check_warn_fraction(self.warn_fraction)


def _check_warn_fraction(value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not (0 < float(value) <= 1):
        raise ValueError("warn_fraction must be in (0, 1]")


@dataclass(frozen=True, slots=True)
class ScopeLimit:
    """Hard limits for one budget scope.  Any unset dimension is not limited.

    Limits apply to the scope's reservations plus settled usage.  Input and output
    limits count provider-reported splits.  A call whose split is unknown counts its
    total against both (conservative), so a split limit can never be overspent.
    """

    scope_key: str
    max_total_tokens: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    max_cost_usd: Decimal | None = None
    warn_fraction: float = 0.8

    def __post_init__(self) -> None:
        split_scope_key(self.scope_key)
        for name in ("max_total_tokens", "max_input_tokens", "max_output_tokens"):
            value = getattr(self, name)
            if value is not None and not _is_token_count(value):
                raise ValueError(f"{name} must be a non-negative integer or None")
        if self.max_cost_usd is not None:
            object.__setattr__(
                self,
                "max_cost_usd",
                quantize_cost(to_decimal(self.max_cost_usd, field="max_cost_usd")),
            )
        _check_warn_fraction(self.warn_fraction)
        if all(
            value is None
            for value in (
                self.max_total_tokens,
                self.max_input_tokens,
                self.max_output_tokens,
                self.max_cost_usd,
            )
        ):
            raise ValueError("a scope limit must bound at least one dimension")

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope_key": self.scope_key,
            "max_total_tokens": self.max_total_tokens,
            "max_input_tokens": self.max_input_tokens,
            "max_output_tokens": self.max_output_tokens,
            "max_cost_usd": money_str(self.max_cost_usd) if self.max_cost_usd is not None else None,
            "warn_fraction": self.warn_fraction,
        }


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
    used_input_tokens: int = 0
    used_output_tokens: int = 0
    reserved_input_tokens: int = 0
    reserved_output_tokens: int = 0
    cached_input_tokens: int = 0
    settled_requests: int = 0
    released_requests: int = 0
    overrun_requests: int = 0
    provider_reported_requests: int = 0
    estimated_usage_requests: int = 0
    unknown_usage_requests: int = 0
    used_cost_decimal: str = "0"
    reserved_cost_decimal: str = "0"
    remaining_cost_decimal: str = "0"

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable view of the ledger state (keys kept from earlier releases)."""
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
            "used_input_tokens": self.used_input_tokens,
            "used_output_tokens": self.used_output_tokens,
            "reserved_input_tokens": self.reserved_input_tokens,
            "reserved_output_tokens": self.reserved_output_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "settled_requests": self.settled_requests,
            "released_requests": self.released_requests,
            "overrun_requests": self.overrun_requests,
            "provider_reported_requests": self.provider_reported_requests,
            "estimated_usage_requests": self.estimated_usage_requests,
            "unknown_usage_requests": self.unknown_usage_requests,
            "used_cost_decimal": self.used_cost_decimal,
            "reserved_cost_decimal": self.reserved_cost_decimal,
            "remaining_cost_decimal": self.remaining_cost_decimal,
        }


# --------------------------------------------------------------------- ledger

_LEDGER_COLUMNS = """
    l.reservation_id, l.state, l.reserved_tokens, l.reserved_input_tokens,
    l.reserved_output_tokens, l.reserved_split_known, l.reserved_cost_text,
    l.estimated_cost_usd, l.actual_tokens, l.actual_input_tokens,
    l.actual_output_tokens, l.actual_cost_text, l.actual_cost_usd,
    l.estimated_cost_text, l.cached_input_tokens, l.usage_source, l.overrun,
    l.cost_known, l.provider, l.model, l.usage_json
"""


def _decimal_or_none(text: Any, legacy_real: Any) -> Decimal | None:
    if text is not None:
        return Decimal(str(text))
    if legacy_real is not None:
        return to_decimal(float(legacy_real), field="legacy_cost")
    return None


@dataclass
class _Acc:
    """Accumulated charges for one population (global or one scope)."""

    tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: Decimal = Decimal("0")
    unknown_cost: int = 0

    def add(self, total: int, in_charge: int, out_charge: int, cost: Decimal | None) -> None:
        self.tokens += total
        self.input_tokens += in_charge
        self.output_tokens += out_charge
        if cost is None:
            self.unknown_cost += 1
        else:
            self.cost += cost


@dataclass(frozen=True, slots=True)
class _Limit:
    """One limit to enforce: the global limit or a scope limit."""

    name: str
    max_total_tokens: int | None
    max_input_tokens: int | None
    max_output_tokens: int | None
    max_cost: Decimal | None
    warn_fraction: float


class BudgetLedger:
    """Durable, scoped token and cost ledger.

    Every reservation is recorded in one SQLite table and tagged with budget
    scopes (agent, task, role, supervisor, coordination, mission, provider).  A
    reservation is admitted only if it fits the global limits and every scope
    limit it carries, all checked and written in one ``BEGIN IMMEDIATE``
    transaction.  Two ledger instances on one database therefore cannot
    oversubscribe a budget.

    Without a database the ledger uses a private in-memory SQLite database, so
    both modes share one implementation.

    Lifecycle of one provider call::

        reserve()  -> state 'reserved' (estimated, before the call)
        commit()   -> state 'settled'  (provider-reported or estimated actuals)
        release()  -> state 'released' (the call failed before any usage)
        mark_uncertain() -> 'uncertain' (usage unknown); stays charged until settled
                            or released by an operator

    A duplicate ``commit`` with the same values is a no-op.  A duplicate with
    different values is ignored and recorded in the audit log.
    """

    def __init__(
        self,
        limits: BudgetLimits | None = None,
        *,
        database: SqliteDatabase | None = None,
    ) -> None:
        from ..persistence.migrations import apply_migrations

        self._limits = limits or BudgetLimits()
        if database is None:
            database = SqliteDatabase(":memory:")
            apply_migrations(database)
        self._database = database
        self._lock = threading.RLock()

    @property
    def limits(self) -> BudgetLimits:
        return self._limits

    @property
    def database(self) -> SqliteDatabase:
        return self._database

    # ----------------------------------------------------------- validation
    @staticmethod
    def _validate_id(reservation_id: str) -> None:
        if not isinstance(reservation_id, str) or not reservation_id.strip():
            raise ValueError("reservation_id must be a non-empty string")

    @staticmethod
    def _validate_tokens(tokens: int, *, field: str) -> int:
        if not _is_token_count(tokens):
            raise ValueError(f"{field} must be a non-negative integer")
        return tokens

    @staticmethod
    def _money(value: object, *, field: str) -> Decimal | None:
        if value is None:
            return None
        return quantize_cost(to_decimal(value, field=field))

    @staticmethod
    def _normalise_scopes(scopes: Sequence[str] | None) -> tuple[str, ...]:
        keys: list[str] = []
        for key in scopes or ():
            split_scope_key(key)
            if key not in keys:
                keys.append(key)
        return tuple(sorted(keys))

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()

    # ------------------------------------------------------------ accounting
    @staticmethod
    def _row_accounting(row: Any) -> tuple[_Acc, _Acc]:
        """Return ``(settled_part, active_part)`` contributions of one ledger row."""
        used = _Acc()
        reserved = _Acc()
        if row["state"] == "settled":
            total = int(row["actual_tokens"] or 0)
            if row["actual_input_tokens"] is not None and row["actual_output_tokens"] is not None:
                in_c, out_c = int(row["actual_input_tokens"]), int(row["actual_output_tokens"])
            else:
                in_c, out_c = total, total
            cost = _decimal_or_none(row["actual_cost_text"], row["actual_cost_usd"])
            if cost is None:
                cost = _decimal_or_none(row["estimated_cost_text"], row["estimated_cost_usd"])
            used.add(total, in_c, out_c, cost)
        elif row["state"] in ("reserved", "uncertain"):
            total = int(row["reserved_tokens"])
            if row["reserved_split_known"]:
                in_c = int(row["reserved_input_tokens"])
                out_c = int(row["reserved_output_tokens"])
            else:
                in_c, out_c = total, total
            cost = _decimal_or_none(row["reserved_cost_text"], row["estimated_cost_usd"])
            reserved.add(total, in_c, out_c, cost)
        return used, reserved

    def _accumulate(self, conn: Any, scope: str | None) -> tuple[_Acc, _Acc, dict[str, int]]:
        if scope is None:
            rows = conn.execute(
                f"SELECT {_LEDGER_COLUMNS} FROM provider_budget_ledger l"
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {_LEDGER_COLUMNS} FROM provider_budget_ledger l "
                "JOIN provider_budget_scopes s ON s.reservation_id = l.reservation_id "
                "WHERE s.scope_key = ?",
                (scope,),
            ).fetchall()
        used = _Acc()
        reserved = _Acc()
        counts = {
            "active": 0,
            "uncertain": 0,
            "settled": 0,
            "released": 0,
            "overrun": 0,
            "cached": 0,
            "provider": 0,
            "estimated": 0,
            "unknown_usage": 0,
        }
        for row in rows:
            u, r = self._row_accounting(row)
            used.tokens += u.tokens
            used.input_tokens += u.input_tokens
            used.output_tokens += u.output_tokens
            used.cost += u.cost
            used.unknown_cost += u.unknown_cost
            reserved.tokens += r.tokens
            reserved.input_tokens += r.input_tokens
            reserved.output_tokens += r.output_tokens
            reserved.cost += r.cost
            reserved.unknown_cost += r.unknown_cost
            state = row["state"]
            if state in ("reserved", "uncertain"):
                counts["active"] += 1
                if state == "uncertain":
                    counts["uncertain"] += 1
            elif state == "settled":
                counts["settled"] += 1
                counts["cached"] += int(row["cached_input_tokens"] or 0)
                if row["overrun"]:
                    counts["overrun"] += 1
                source = row["usage_source"] or "unknown"
                counts[_USAGE_COUNTER.get(source, "unknown_usage")] += 1
            elif state == "released":
                counts["released"] += 1
        return used, reserved, counts

    def _limits_for(self, conn: Any, scopes: Sequence[str]) -> list[_Limit]:
        limits = [
            _Limit(
                name="global",
                max_total_tokens=self._limits.max_tokens,
                max_input_tokens=None,
                max_output_tokens=None,
                max_cost=quantize_cost(to_decimal(self._limits.max_cost_usd, field="max_cost_usd")),
                warn_fraction=self._limits.warn_fraction,
            )
        ]
        for key in scopes:
            row = conn.execute(
                "SELECT * FROM budget_scope_limits WHERE scope_key = ?", (key,)
            ).fetchone()
            if row is None:
                continue
            limits.append(
                _Limit(
                    name=key,
                    max_total_tokens=row["max_total_tokens"],
                    max_input_tokens=row["max_input_tokens"],
                    max_output_tokens=row["max_output_tokens"],
                    max_cost=Decimal(row["max_cost_text"]) if row["max_cost_text"] else None,
                    warn_fraction=float(row["warn_fraction"]),
                )
            )
        return limits

    def _check_limits(
        self,
        conn: Any,
        scopes: Sequence[str],
        req: tuple[int, int, int, Decimal | None],
        *,
        cost_known: bool,
    ) -> list[dict[str, Any]]:
        """Admit or refuse a request against every applicable limit.  Returns warnings."""
        warnings: list[dict[str, Any]] = []
        total, in_c, out_c, cost = req
        for limit in self._limits_for(conn, scopes):
            if limit.name == "global":
                used, reserved, _ = self._accumulate(conn, None)
            else:
                used, reserved, _ = self._accumulate(conn, limit.name)
            checks: list[tuple[str, str, int, int, int]] = []
            if limit.max_total_tokens is not None:
                checks.append(
                    (
                        "total_tokens",
                        "token_budget" if limit.name == "global" else "scope_total_tokens",
                        limit.max_total_tokens,
                        used.tokens + reserved.tokens,
                        total,
                    )
                )
            if limit.max_input_tokens is not None:
                checks.append(
                    (
                        "input_tokens",
                        "scope_input_tokens",
                        limit.max_input_tokens,
                        used.input_tokens + reserved.input_tokens,
                        in_c,
                    )
                )
            if limit.max_output_tokens is not None:
                checks.append(
                    (
                        "output_tokens",
                        "scope_output_tokens",
                        limit.max_output_tokens,
                        used.output_tokens + reserved.output_tokens,
                        out_c,
                    )
                )
            for dimension, reason, cap, committed, requested in checks:
                after = committed + requested
                if after > cap:
                    raise BudgetExceededError(
                        f"{dimension} budget exceeded for {limit.name}",
                        details={
                            "reason": reason,
                            "scope_key": limit.name,
                            "dimension": dimension,
                            "limit": cap,
                            "used": committed,
                            "requested": requested,
                            "remaining": max(0, cap - committed),
                        },
                    )
                if cap and after / cap >= limit.warn_fraction:
                    warnings.append(
                        self._warning(limit.name, dimension, cap, after, limit.warn_fraction)
                    )
            if cost_known and limit.max_cost is not None and cost is not None:
                committed_cost = used.cost + reserved.cost
                after_cost = committed_cost + cost
                if after_cost > limit.max_cost:
                    reason = "cost_budget" if limit.name == "global" else "scope_cost"
                    raise BudgetExceededError(
                        f"cost budget exceeded for {limit.name}",
                        details={
                            "reason": reason,
                            "scope_key": limit.name,
                            "dimension": "cost_usd",
                            "limit": str(limit.max_cost),
                            "used": str(committed_cost),
                            "requested": str(cost),
                            "remaining": str(max(Decimal("0"), limit.max_cost - committed_cost)),
                        },
                    )
                if limit.max_cost and after_cost / limit.max_cost >= Decimal(
                    str(limit.warn_fraction)
                ):
                    warnings.append(
                        self._warning(
                            limit.name,
                            "cost_usd",
                            str(limit.max_cost),
                            str(after_cost),
                            limit.warn_fraction,
                        )
                    )
        return warnings

    @staticmethod
    def _warning(
        scope: str, dimension: str, limit: object, projected: object, fraction: float
    ) -> dict[str, Any]:
        return {
            "scope_key": scope,
            "dimension": dimension,
            "limit": limit,
            "projected": projected,
            "warn_fraction": fraction,
        }

    def _audit(
        self,
        conn: Any,
        action: str,
        *,
        scope: str | None,
        actor: str,
        reason: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO budget_audit (at, action, scope_key, actor, reason, detail_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                self._now(),
                action,
                scope,
                actor,
                reason,
                json.dumps(detail or {}, sort_keys=True, default=str),
            ),
        )

    # -------------------------------------------------------------- reserve
    def reserve(
        self,
        reservation_id: str,
        *,
        tokens: int,
        cost_usd: object = Decimal("0"),
        cost_known: bool = True,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        scopes: Sequence[str] = (),
        provider: str | None = None,
        model: str | None = None,
    ) -> tuple[dict[str, Any], ...]:
        """Reserve an estimate before a provider call.

        Raises :class:`BudgetExceededError` (with structured ``details``) when any
        applicable limit would be exceeded.  Returns the warnings for limits that are
        near their cap.  Re-reserving the same id with the same values is a no-op;
        different values raise ``ValueError``.
        """
        self._validate_id(reservation_id)
        total = self._validate_tokens(tokens, field="tokens")
        split_known = input_tokens is not None or output_tokens is not None
        in_c = self._validate_tokens(input_tokens or 0, field="input_tokens")
        out_c = self._validate_tokens(output_tokens or 0, field="output_tokens")
        if split_known:
            if in_c + out_c != total:
                raise ValueError("input_tokens + output_tokens must equal tokens")
        else:
            # Unknown split: charge the whole estimate against both split limits.
            in_c = out_c = total
        cost = self._money(cost_usd, field="cost_usd")
        if not isinstance(cost_known, bool):
            raise ValueError("cost_known must be a boolean")
        if not cost_known or cost is None:
            cost = None
        if cost is None and self._limits.fail_on_unknown_pricing:
            raise BudgetExceededError(
                "Pricing unavailable and fail_on_unknown_pricing is enabled",
                details={"reason": "unknown_pricing"},
            )
        keys = self._normalise_scopes(scopes)
        now = self._now()
        with self._database.transaction() as conn:
            existing = conn.execute(
                "SELECT state, reserved_tokens, reserved_input_tokens, reserved_output_tokens, "
                "reserved_split_known, reserved_cost_text FROM provider_budget_ledger "
                "WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if existing is not None and existing["state"] in ("settled",):
                return ()
            if existing is not None and existing["state"] in ("reserved", "uncertain"):
                same = (
                    int(existing["reserved_tokens"]) == total
                    and int(existing["reserved_input_tokens"]) == in_c
                    and int(existing["reserved_output_tokens"]) == out_c
                    and bool(existing["reserved_split_known"]) == split_known
                    and existing["reserved_cost_text"] == (str(cost) if cost is not None else None)
                )
                if not same:
                    raise ValueError("reservation_id was reused with different budget values")
                return ()
            warnings = self._check_limits(
                conn, keys, (total, in_c, out_c, cost), cost_known=cost is not None
            )
            conn.execute(
                """
                INSERT INTO provider_budget_ledger (
                    reservation_id, state, reserved_tokens, reserved_input_tokens,
                    reserved_output_tokens, reserved_split_known, reserved_cost_text,
                    estimated_cost_usd, actual_tokens, actual_cost_usd, usage_json,
                    cost_known, provider, model, created_at, updated_at
                ) VALUES (?, 'reserved', ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?, ?)
                ON CONFLICT(reservation_id) DO UPDATE SET
                    state = 'reserved',
                    reserved_tokens = excluded.reserved_tokens,
                    reserved_input_tokens = excluded.reserved_input_tokens,
                    reserved_output_tokens = excluded.reserved_output_tokens,
                    reserved_split_known = excluded.reserved_split_known,
                    reserved_cost_text = excluded.reserved_cost_text,
                    estimated_cost_usd = excluded.estimated_cost_usd,
                    actual_tokens = NULL, actual_input_tokens = NULL,
                    actual_output_tokens = NULL, actual_cost_usd = NULL,
                    actual_cost_text = NULL, estimated_cost_text = NULL,
                    usage_json = NULL, usage_source = NULL, overrun = 0,
                    cost_known = excluded.cost_known,
                    provider = excluded.provider, model = excluded.model,
                    updated_at = excluded.updated_at
                """,
                (
                    reservation_id,
                    total,
                    in_c,
                    out_c,
                    1 if split_known else 0,
                    str(cost) if cost is not None else None,
                    float(cost) if cost is not None else None,
                    1 if cost is not None else 0,
                    provider,
                    model,
                    now,
                    now,
                ),
            )
            self._replace_scopes(conn, reservation_id, keys)
        return tuple(warnings)

    @staticmethod
    def _replace_scopes(conn: Any, reservation_id: str, keys: Sequence[str]) -> None:
        conn.execute(
            "DELETE FROM provider_budget_scopes WHERE reservation_id = ?", (reservation_id,)
        )
        for key in keys:
            conn.execute(
                "INSERT INTO provider_budget_scopes (reservation_id, scope_key) VALUES (?, ?)",
                (reservation_id, key),
            )

    # --------------------------------------------------------------- commit
    def commit(
        self,
        reservation_id: str,
        *,
        actual_tokens: int,
        actual_cost_usd: object = None,
        estimated_cost_usd: object = None,
        cost_known: bool | None = None,
        usage_record: UsageRecord | None = None,
        actual_input_tokens: int | None = None,
        actual_output_tokens: int | None = None,
        cached_input_tokens: int = 0,
        usage_source: str = "unknown",
        pricing_version: str | None = None,
        pricing_status: str = "unknown",
        scopes: Sequence[str] = (),
        provider: str | None = None,
        model: str | None = None,
    ) -> None:
        """Settle a reservation with actual usage (reconciliation).

        ``actual_cost_usd`` (provider-reported) takes precedence over
        ``estimated_cost_usd``.  Idempotent: settling an already-settled id again
        changes nothing.  If the call ran over its reservation the excess is kept
        and the reservation is flagged ``overrun``; provider usage is authoritative
        and the call cannot be undone, so the next reservation is what gets refused.
        """
        self._validate_id(reservation_id)
        actual = self._validate_tokens(actual_tokens, field="actual_tokens")
        a_in: int | None = None
        a_out: int | None = None
        if actual_input_tokens is not None or actual_output_tokens is not None:
            a_in = self._validate_tokens(actual_input_tokens or 0, field="actual_input_tokens")
            a_out = self._validate_tokens(actual_output_tokens or 0, field="actual_output_tokens")
            if a_in + a_out != actual:
                raise ValueError("actual_input_tokens + actual_output_tokens must equal actual")
        cached = self._validate_tokens(cached_input_tokens, field="cached_input_tokens")
        if usage_source not in USAGE_SOURCES:
            raise ValueError(f"usage_source must be one of {sorted(USAGE_SOURCES)}")
        if pricing_status not in PRICING_STATUSES:
            raise ValueError(f"pricing_status must be one of {sorted(PRICING_STATUSES)}")
        if cost_known is not None and not isinstance(cost_known, bool):
            raise ValueError("cost_known must be a boolean or None")
        actual_cost = self._money(actual_cost_usd, field="actual_cost_usd")
        estimated = self._money(estimated_cost_usd, field="estimated_cost_usd")
        if cost_known is False:
            actual_cost = None
        keys = self._normalise_scopes(scopes)
        now = self._now()
        with self._database.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM provider_budget_ledger WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if row is not None and row["state"] == "settled":
                new_values = (actual, str(actual_cost), str(estimated))
                old_values = (
                    int(row["actual_tokens"] or 0),
                    row["actual_cost_text"],
                    row["estimated_cost_text"],
                )
                if new_values != (old_values[0], str(old_values[1]), str(old_values[2])):
                    self._audit(
                        conn,
                        "duplicate_settlement_ignored",
                        scope=None,
                        actor="ledger",
                        reason="reservation already settled with different values",
                        detail={
                            "reservation_id": reservation_id,
                            "kept_tokens": old_values[0],
                            "ignored_tokens": actual,
                        },
                    )
                return
            reserved_cost = (
                _decimal_or_none(row["reserved_cost_text"], row["estimated_cost_usd"])
                if row is not None
                else None
            )
            settled_estimate = estimated if estimated is not None else reserved_cost
            accounted = actual_cost if actual_cost is not None else settled_estimate
            overrun = False
            if row is not None:
                reserved_total = int(row["reserved_tokens"])
                overrun = actual > reserved_total or (
                    accounted is not None
                    and reserved_cost is not None
                    and accounted > reserved_cost
                )
            if usage_record is not None and usage_record.scopes and not keys:
                keys = self._normalise_scopes(usage_record.scopes)
            if row is None:
                conn.execute(
                    """
                    INSERT INTO provider_budget_ledger (
                        reservation_id, state, reserved_tokens, reserved_input_tokens,
                        reserved_output_tokens, reserved_split_known, estimated_cost_usd,
                        estimated_cost_text, actual_tokens, actual_input_tokens,
                        actual_output_tokens, actual_cost_usd, actual_cost_text,
                        cached_input_tokens, usage_source, pricing_version, pricing_status,
                        overrun, cost_known, provider, model, usage_json, created_at,
                        updated_at
                    ) VALUES (?, 'settled', 0, 0, 0, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                              ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        reservation_id,
                        float(settled_estimate) if settled_estimate is not None else None,
                        str(settled_estimate) if settled_estimate is not None else None,
                        actual,
                        a_in,
                        a_out,
                        float(actual_cost) if actual_cost is not None else None,
                        str(actual_cost) if actual_cost is not None else None,
                        cached,
                        usage_source,
                        pricing_version,
                        pricing_status,
                        1 if overrun else 0,
                        1 if accounted is not None else 0,
                        provider,
                        model,
                        self._usage_json(usage_record),
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE provider_budget_ledger SET
                        state = 'settled',
                        estimated_cost_usd = ?, estimated_cost_text = ?,
                        actual_tokens = ?, actual_input_tokens = ?, actual_output_tokens = ?,
                        actual_cost_usd = ?, actual_cost_text = ?,
                        cached_input_tokens = ?, usage_source = ?, pricing_version = ?,
                        pricing_status = ?, overrun = ?, cost_known = ?,
                        provider = COALESCE(?, provider), model = COALESCE(?, model),
                        usage_json = ?, updated_at = ?
                    WHERE reservation_id = ?
                    """,
                    (
                        float(settled_estimate) if settled_estimate is not None else None,
                        str(settled_estimate) if settled_estimate is not None else None,
                        actual,
                        a_in,
                        a_out,
                        float(actual_cost) if actual_cost is not None else None,
                        str(actual_cost) if actual_cost is not None else None,
                        cached,
                        usage_source,
                        pricing_version,
                        pricing_status,
                        1 if overrun else 0,
                        1 if accounted is not None else 0,
                        provider,
                        model,
                        self._usage_json(usage_record),
                        now,
                        reservation_id,
                    ),
                )
            if keys or row is None:
                self._replace_scopes(conn, reservation_id, keys)
            if overrun:
                self._audit(
                    conn,
                    "overrun_recorded",
                    scope=None,
                    actor="ledger",
                    reason="provider usage exceeded the reservation",
                    detail={
                        "reservation_id": reservation_id,
                        "reserved_tokens": int(row["reserved_tokens"]) if row else 0,
                        "actual_tokens": actual,
                    },
                )

    @staticmethod
    def _usage_json(usage_record: UsageRecord | None) -> str | None:
        if usage_record is None:
            return None
        data = asdict(usage_record)
        data["scopes"] = list(usage_record.scopes)
        return json.dumps(data, sort_keys=True)

    def mark_uncertain(self, reservation_id: str) -> None:
        """Keep a reservation charged when usage is unknown after a provider call."""
        self._validate_id(reservation_id)
        with self._database.transaction() as conn:
            conn.execute(
                """
                UPDATE provider_budget_ledger SET state = 'uncertain', updated_at = ?
                WHERE reservation_id = ? AND state = 'reserved'
                """,
                (self._now(), reservation_id),
            )

    def quarantine_stale_reservations(self, *, older_than_seconds: float) -> int:
        """Convert ``reserved`` rows left by a dead process to ``uncertain``.

        A reservation with no settle or release may belong to a provider call that
        completed. It therefore stays charged (``uncertain`` still counts against the
        budget) and is never released automatically. Returns the number changed.
        """
        if older_than_seconds <= 0:
            raise ValueError("older_than_seconds must be positive")
        cutoff = datetime.now(UTC).timestamp() - older_than_seconds
        now = self._now()
        changed = 0
        with self._database.transaction() as conn:
            rows = conn.execute(
                "SELECT reservation_id, created_at FROM provider_budget_ledger "
                "WHERE state = 'reserved'"
            ).fetchall()
            for row in rows:
                created = datetime.fromisoformat(str(row["created_at"]))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=UTC)
                if created.timestamp() > cutoff:
                    continue
                conn.execute(
                    "UPDATE provider_budget_ledger SET state = 'uncertain', updated_at = ? "
                    "WHERE reservation_id = ? AND state = 'reserved'",
                    (now, row["reservation_id"]),
                )
                changed += 1
        return changed

    def release(self, reservation_id: str) -> None:
        """Release a reservation whose call failed before any usage was incurred."""
        self._validate_id(reservation_id)
        with self._database.transaction() as conn:
            conn.execute(
                """
                UPDATE provider_budget_ledger SET state = 'released', updated_at = ?
                WHERE reservation_id = ? AND state IN ('reserved', 'uncertain')
                """,
                (self._now(), reservation_id),
            )

    def usage_records(self) -> tuple[UsageRecord, ...]:
        rows = self._database.query_all(
            "SELECT usage_json FROM provider_budget_ledger "
            "WHERE state = 'settled' AND usage_json IS NOT NULL ORDER BY created_at, rowid"
        )
        records: list[UsageRecord] = []
        for row in rows:
            data = json.loads(row["usage_json"])
            data["scopes"] = tuple(data.get("scopes") or ())
            records.append(UsageRecord(**data))
        return tuple(records)

    # ------------------------------------------------------------ limits
    def set_scope_limit(
        self, limit: ScopeLimit, *, actor: str = "operator", reason: str = ""
    ) -> ScopeLimit:
        """Create or replace the limit for one scope.  Audited."""
        if not reason.strip():
            raise ValueError("a reason is required to change a budget limit")
        with self._database.transaction() as conn:
            before = conn.execute(
                "SELECT * FROM budget_scope_limits WHERE scope_key = ?", (limit.scope_key,)
            ).fetchone()
            conn.execute(
                """
                INSERT INTO budget_scope_limits (
                    scope_key, max_total_tokens, max_input_tokens, max_output_tokens,
                    max_cost_text, warn_fraction, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    max_total_tokens = excluded.max_total_tokens,
                    max_input_tokens = excluded.max_input_tokens,
                    max_output_tokens = excluded.max_output_tokens,
                    max_cost_text = excluded.max_cost_text,
                    warn_fraction = excluded.warn_fraction,
                    updated_at = excluded.updated_at
                """,
                (
                    limit.scope_key,
                    limit.max_total_tokens,
                    limit.max_input_tokens,
                    limit.max_output_tokens,
                    str(limit.max_cost_usd) if limit.max_cost_usd is not None else None,
                    limit.warn_fraction,
                    self._now(),
                ),
            )
            self._audit(
                conn,
                "limit_set",
                scope=limit.scope_key,
                actor=actor,
                reason=reason,
                detail={
                    "before": self._limit_row_dict(before),
                    "after": limit.to_dict(),
                },
            )
        return limit

    def remove_scope_limit(self, key: str, *, actor: str = "operator", reason: str = "") -> bool:
        split_scope_key(key)
        if not reason.strip():
            raise ValueError("a reason is required to remove a budget limit")
        with self._database.transaction() as conn:
            before = conn.execute(
                "SELECT * FROM budget_scope_limits WHERE scope_key = ?", (key,)
            ).fetchone()
            if before is None:
                return False
            conn.execute("DELETE FROM budget_scope_limits WHERE scope_key = ?", (key,))
            self._audit(
                conn,
                "limit_removed",
                scope=key,
                actor=actor,
                reason=reason,
                detail={"before": self._limit_row_dict(before)},
            )
            return True

    @staticmethod
    def _limit_row_dict(row: Any) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "max_total_tokens": row["max_total_tokens"],
            "max_input_tokens": row["max_input_tokens"],
            "max_output_tokens": row["max_output_tokens"],
            "max_cost_usd": row["max_cost_text"],
            "warn_fraction": row["warn_fraction"],
        }

    def get_scope_limit(self, key: str) -> ScopeLimit | None:
        split_scope_key(key)
        row = self._database.query_one(
            "SELECT * FROM budget_scope_limits WHERE scope_key = ?", (key,)
        )
        if row is None:
            return None
        return self._limit_from_row(row)

    @staticmethod
    def _limit_from_row(row: Any) -> ScopeLimit:
        return ScopeLimit(
            scope_key=row["scope_key"],
            max_total_tokens=row["max_total_tokens"],
            max_input_tokens=row["max_input_tokens"],
            max_output_tokens=row["max_output_tokens"],
            max_cost_usd=Decimal(row["max_cost_text"]) if row["max_cost_text"] else None,
            warn_fraction=float(row["warn_fraction"]),
        )

    def scope_limits(self) -> tuple[ScopeLimit, ...]:
        rows = self._database.query_all("SELECT * FROM budget_scope_limits ORDER BY scope_key")
        return tuple(self._limit_from_row(row) for row in rows)

    def reallocate(
        self,
        from_key: str,
        to_key: str,
        *,
        tokens: int = 0,
        cost_usd: object = None,
        actor: str = "operator",
        reason: str = "",
    ) -> tuple[ScopeLimit, ScopeLimit]:
        """Move allowance from one scope limit to another, atomically and audited.

        The source limit may not drop below what it already committed (settled plus
        reserved).  Both limits must bound the dimension being moved.
        """
        split_scope_key(from_key)
        split_scope_key(to_key)
        if from_key == to_key:
            raise ValueError("reallocation needs two different scopes")
        if not reason.strip():
            raise ValueError("a reason is required to reallocate budget")
        move_tokens = self._validate_tokens(tokens, field="tokens")
        move_cost = self._money(cost_usd, field="cost_usd") or Decimal("0")
        if move_tokens == 0 and move_cost == 0:
            raise ValueError("reallocation must move tokens or cost")
        with self._database.transaction() as conn:
            src = conn.execute(
                "SELECT * FROM budget_scope_limits WHERE scope_key = ?", (from_key,)
            ).fetchone()
            dst = conn.execute(
                "SELECT * FROM budget_scope_limits WHERE scope_key = ?", (to_key,)
            ).fetchone()
            if src is None or dst is None:
                raise ValidationError("both scopes need a limit before budget can move")
            used, reserved, _ = self._accumulate(conn, from_key)
            src_total = src["max_total_tokens"]
            dst_total = dst["max_total_tokens"]
            new_src_tokens = new_dst_tokens = None
            if move_tokens:
                if src_total is None or dst_total is None:
                    raise ValidationError("token reallocation needs a total token limit on both")
                new_src_tokens = src_total - move_tokens
                if new_src_tokens < used.tokens + reserved.tokens:
                    raise BudgetExceededError(
                        "reallocation would drop below committed usage",
                        details={
                            "reason": "reallocation_below_committed",
                            "scope_key": from_key,
                            "dimension": "total_tokens",
                            "committed": used.tokens + reserved.tokens,
                        },
                    )
                new_dst_tokens = dst_total + move_tokens
            new_src_cost = new_dst_cost = None
            src_cost = Decimal(src["max_cost_text"]) if src["max_cost_text"] else None
            dst_cost = Decimal(dst["max_cost_text"]) if dst["max_cost_text"] else None
            if move_cost:
                if src_cost is None or dst_cost is None:
                    raise ValidationError("cost reallocation needs a cost limit on both")
                new_src_cost = src_cost - move_cost
                if new_src_cost < used.cost + reserved.cost:
                    raise BudgetExceededError(
                        "reallocation would drop below committed usage",
                        details={
                            "reason": "reallocation_below_committed",
                            "scope_key": from_key,
                            "dimension": "cost_usd",
                            "committed": str(used.cost + reserved.cost),
                        },
                    )
                new_dst_cost = dst_cost + move_cost
            now = self._now()
            conn.execute(
                """
                UPDATE budget_scope_limits SET max_total_tokens = ?, max_cost_text = ?,
                    updated_at = ? WHERE scope_key = ?
                """,
                (
                    new_src_tokens if new_src_tokens is not None else src_total,
                    str(new_src_cost) if new_src_cost is not None else src["max_cost_text"],
                    now,
                    from_key,
                ),
            )
            conn.execute(
                """
                UPDATE budget_scope_limits SET max_total_tokens = ?, max_cost_text = ?,
                    updated_at = ? WHERE scope_key = ?
                """,
                (
                    new_dst_tokens if new_dst_tokens is not None else dst_total,
                    str(new_dst_cost) if new_dst_cost is not None else dst["max_cost_text"],
                    now,
                    to_key,
                ),
            )
            self._audit(
                conn,
                "reallocate",
                scope=from_key,
                actor=actor,
                reason=reason,
                detail={
                    "to": to_key,
                    "tokens": move_tokens,
                    "cost_usd": str(move_cost),
                    "from_before": self._limit_row_dict(src),
                    "to_before": self._limit_row_dict(dst),
                },
            )
            new_src = conn.execute(
                "SELECT * FROM budget_scope_limits WHERE scope_key = ?", (from_key,)
            ).fetchone()
            new_dst = conn.execute(
                "SELECT * FROM budget_scope_limits WHERE scope_key = ?", (to_key,)
            ).fetchone()
            return self._limit_from_row(new_src), self._limit_from_row(new_dst)

    def check_admission(self, scope_keys: Sequence[str]) -> dict[str, Any] | None:
        """Read-only pre-check: is any applicable limit already exhausted?

        Advisory only.  The atomic check in :meth:`reserve` is the authority.  Returns a
        structured explanation for the first exhausted dimension, or ``None``.
        """
        keys = self._normalise_scopes(scope_keys)
        with self._database.transaction() as conn:
            for limit in self._limits_for(conn, keys):
                used, reserved, _ = self._accumulate(
                    conn, None if limit.name == "global" else limit.name
                )
                checks: list[tuple[str, int, int]] = []
                if limit.max_total_tokens is not None:
                    checks.append(
                        ("total_tokens", limit.max_total_tokens, used.tokens + reserved.tokens)
                    )
                if limit.max_input_tokens is not None:
                    checks.append(
                        (
                            "input_tokens",
                            limit.max_input_tokens,
                            used.input_tokens + reserved.input_tokens,
                        )
                    )
                if limit.max_output_tokens is not None:
                    checks.append(
                        (
                            "output_tokens",
                            limit.max_output_tokens,
                            used.output_tokens + reserved.output_tokens,
                        )
                    )
                for dimension, cap, committed in checks:
                    if committed >= cap:
                        return {
                            "scope_key": limit.name,
                            "dimension": dimension,
                            "limit": cap,
                            "used": committed,
                            "remaining": 0,
                        }
                if limit.max_cost is not None:
                    committed_cost = used.cost + reserved.cost
                    if committed_cost >= limit.max_cost:
                        return {
                            "scope_key": limit.name,
                            "dimension": "cost_usd",
                            "limit": str(limit.max_cost),
                            "used": str(committed_cost),
                            "remaining": "0",
                        }
        return None

    # ----------------------------------------------------------- reporting
    def reset(self) -> int:
        """Erase usage, reservations and settlements.  Limits and audit history stay.

        Returns the number of ledger rows removed.  This is an operator action
        (``POST /v1/budget/reset``) and is audited.
        """
        with self._database.transaction() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM provider_budget_ledger").fetchone()
            removed = int(row["n"]) if row is not None else 0
            conn.execute("DELETE FROM provider_budget_ledger")
            conn.execute("DELETE FROM provider_budget_scopes")
            self._audit(
                conn,
                "reset",
                scope=None,
                actor="operator",
                reason="ledger reset",
                detail={"removed_rows": removed},
            )
        return removed

    def audit_log(self, limit: int = 200) -> tuple[dict[str, Any], ...]:
        rows = self._database.query_all(
            "SELECT id, at, action, scope_key, actor, reason, detail_json FROM budget_audit "
            "ORDER BY id DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        return tuple(
            {
                "id": row["id"],
                "at": row["at"],
                "action": row["action"],
                "scope_key": row["scope_key"],
                "actor": row["actor"],
                "reason": row["reason"],
                "detail": json.loads(row["detail_json"]),
            }
            for row in rows
        )

    def snapshot(self) -> BudgetSnapshot:
        with self._database.transaction() as conn:
            used, reserved, counts = self._accumulate(conn, None)
            return self._snapshot_from(used, reserved, counts)

    def _snapshot_from(self, used: _Acc, reserved: _Acc, counts: dict[str, int]) -> BudgetSnapshot:
        max_cost = Decimal(str(self._limits.max_cost_usd))
        remaining_cost = max(Decimal("0"), max_cost - used.cost - reserved.cost)
        estimated_total, actual_total = self._settled_cost_sums()
        return BudgetSnapshot(
            used_tokens=used.tokens,
            reserved_tokens=reserved.tokens,
            used_cost_usd=round(float(used.cost), 6),
            reserved_cost_usd=round(float(reserved.cost), 6),
            remaining_tokens=max(0, self._limits.max_tokens - used.tokens - reserved.tokens),
            remaining_cost_usd=round(float(remaining_cost), 6),
            unknown_cost_requests=used.unknown_cost,
            estimated_cost_usd=round(float(estimated_total), 6),
            reported_actual_cost_usd=round(float(actual_total), 6),
            uncertain_requests=counts["uncertain"],
            active_reservations=counts["active"],
            used_input_tokens=used.input_tokens,
            used_output_tokens=used.output_tokens,
            reserved_input_tokens=reserved.input_tokens,
            reserved_output_tokens=reserved.output_tokens,
            cached_input_tokens=counts["cached"],
            settled_requests=counts["settled"],
            released_requests=counts["released"],
            overrun_requests=counts["overrun"],
            provider_reported_requests=counts["provider"],
            estimated_usage_requests=counts["estimated"],
            unknown_usage_requests=counts["unknown_usage"],
            used_cost_decimal=money_str(used.cost),
            reserved_cost_decimal=money_str(reserved.cost),
            remaining_cost_decimal=money_str(remaining_cost),
        )

    def _settled_cost_sums(self) -> tuple[Decimal, Decimal]:
        estimated = Decimal("0")
        actual = Decimal("0")
        rows = self._database.query_all(
            "SELECT estimated_cost_usd, estimated_cost_text, actual_cost_usd, actual_cost_text "
            "FROM provider_budget_ledger WHERE state = 'settled'"
        )
        for row in rows:
            est = _decimal_or_none(row["estimated_cost_text"], row["estimated_cost_usd"])
            act = _decimal_or_none(row["actual_cost_text"], row["actual_cost_usd"])
            if est is not None:
                estimated += est
            if act is not None:
                actual += act
        return estimated, actual

    def report(self, scope_keys: Sequence[str] = ()) -> dict[str, Any]:
        """Structured usage and cost report: global, per scope, per provider/model.

        Estimated and provider-reported usage are counted separately.  Pricing
        status and failed or cancelled reservations are included.  Scope keys
        default to every scope that has a limit or any recorded usage.
        """
        with self._database.transaction() as conn:
            used, reserved, counts = self._accumulate(conn, None)
            snapshot = self._snapshot_from(used, reserved, counts)
            known = set(self._normalise_scopes(scope_keys))
            if not scope_keys:
                for row in conn.execute(
                    "SELECT scope_key FROM provider_budget_scopes "
                    "UNION SELECT scope_key FROM budget_scope_limits"
                ).fetchall():
                    known.add(row["scope_key"])
            scope_entries = []
            for key in sorted(known):
                limit_row = conn.execute(
                    "SELECT * FROM budget_scope_limits WHERE scope_key = ?", (key,)
                ).fetchone()
                s_used, s_reserved, s_counts = self._accumulate(conn, key)
                scope_entries.append(
                    self._scope_entry(key, limit_row, s_used, s_reserved, s_counts)
                )
            breakdown = self._breakdown(conn)
        warnings = [
            {"scope_key": e["scope_key"], "warning": e["warning"]}
            for e in scope_entries
            if e["warning"] is not None
        ]
        return {
            "global": {
                "limit": {
                    "max_total_tokens": self._limits.max_tokens,
                    "max_cost_usd": str(
                        quantize_cost(to_decimal(self._limits.max_cost_usd, field="max_cost_usd"))
                    ),
                },
                "snapshot": snapshot.to_dict(),
            },
            "scopes": scope_entries,
            "by_provider_model": breakdown,
            "warnings": warnings,
            "failed_or_cancelled": {
                "released": counts["released"],
                "uncertain": counts["uncertain"],
            },
            "usage_sources": {
                "provider": counts["provider"],
                "estimated": counts["estimated"],
                "unknown": counts["unknown_usage"],
            },
        }

    def _scope_entry(
        self,
        key: str,
        limit_row: Any,
        used: _Acc,
        reserved: _Acc,
        counts: dict[str, int],
    ) -> dict[str, Any]:
        kind, identifier = split_scope_key(key)
        limit = self._limit_from_row(limit_row) if limit_row is not None else None
        committed_tokens = used.tokens + reserved.tokens
        committed_cost = used.cost + reserved.cost
        remaining: dict[str, Any] = {}
        warning: dict[str, Any] | None = None
        exhausted = False
        if limit is not None:
            if limit.max_total_tokens is not None:
                remaining["total_tokens"] = max(0, limit.max_total_tokens - committed_tokens)
                exhausted = exhausted or committed_tokens >= limit.max_total_tokens
                cap = limit.max_total_tokens
                if cap and committed_tokens / cap >= limit.warn_fraction:
                    warning = {"dimension": "total_tokens", "fraction": limit.warn_fraction}
            if limit.max_input_tokens is not None:
                committed_in = used.input_tokens + reserved.input_tokens
                remaining["input_tokens"] = max(0, limit.max_input_tokens - committed_in)
                exhausted = exhausted or committed_in >= limit.max_input_tokens
            if limit.max_output_tokens is not None:
                committed_out = used.output_tokens + reserved.output_tokens
                remaining["output_tokens"] = max(0, limit.max_output_tokens - committed_out)
                exhausted = exhausted or committed_out >= limit.max_output_tokens
            if limit.max_cost_usd is not None:
                remaining["cost_usd"] = str(
                    quantize_cost(max(Decimal("0"), limit.max_cost_usd - committed_cost))
                )
                exhausted = exhausted or committed_cost >= limit.max_cost_usd
        return {
            "scope_key": key,
            "kind": kind,
            "id": identifier,
            "limit": limit.to_dict() if limit is not None else None,
            "used": {
                "total_tokens": used.tokens,
                "input_tokens": used.input_tokens,
                "output_tokens": used.output_tokens,
                "cost_usd": money_str(used.cost),
            },
            "reserved": {
                "total_tokens": reserved.tokens,
                "input_tokens": reserved.input_tokens,
                "output_tokens": reserved.output_tokens,
                "cost_usd": money_str(reserved.cost),
            },
            "remaining": remaining,
            "exhausted": exhausted,
            "warning": warning,
            "active_reservations": counts["active"],
            "settled_requests": counts["settled"],
            "released_requests": counts["released"],
            "cached_input_tokens": counts["cached"],
        }

    @staticmethod
    def _breakdown(conn: Any) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT provider, model, actual_tokens, actual_input_tokens, actual_output_tokens, "
            "cached_input_tokens, actual_cost_text, actual_cost_usd, estimated_cost_text, "
            "estimated_cost_usd, cost_known, usage_source, pricing_status, pricing_version "
            "FROM provider_budget_ledger WHERE state = 'settled' "
            "ORDER BY provider, model, pricing_version"
        ).fetchall()
        groups: dict[tuple[str, str, str | None], dict[str, Any]] = {}
        for row in rows:
            key = (row["provider"] or "unknown", row["model"] or "unknown", row["pricing_version"])
            group = groups.setdefault(
                key,
                {
                    "provider": key[0],
                    "model": key[1],
                    "pricing_version": key[2],
                    "requests": 0,
                    "total_tokens": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cached_input_tokens": 0,
                    "actual_cost": Decimal("0"),
                    "estimated_cost": Decimal("0"),
                    "unknown_cost_requests": 0,
                    "usage_sources": {"provider": 0, "estimated": 0, "unknown": 0},
                    "pricing_status": row["pricing_status"] or "unknown",
                },
            )
            group["requests"] += 1
            group["total_tokens"] += int(row["actual_tokens"] or 0)
            group["cached_input_tokens"] += int(row["cached_input_tokens"] or 0)
            if row["actual_input_tokens"] is not None:
                group["input_tokens"] += int(row["actual_input_tokens"])
                group["output_tokens"] += int(row["actual_output_tokens"] or 0)
            actual = _decimal_or_none(row["actual_cost_text"], row["actual_cost_usd"])
            estimated = _decimal_or_none(row["estimated_cost_text"], row["estimated_cost_usd"])
            if actual is not None:
                group["actual_cost"] += actual
            if estimated is not None:
                group["estimated_cost"] += estimated
            if actual is None and estimated is None:
                group["unknown_cost_requests"] += 1
            source = row["usage_source"] or "unknown"
            group["usage_sources"][source if source in USAGE_SOURCES else "unknown"] += 1
        result = []
        for group in groups.values():
            group["actual_cost"] = money_str(group["actual_cost"])
            group["estimated_cost"] = money_str(group["estimated_cost"])
            result.append(group)
        return result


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


__all__ = [
    "COST_QUANTUM",
    "DEFAULT_GEMINI_PRICING",
    "DEFAULT_GEMINI_PRICING_EFFECTIVE_FROM",
    "DEFAULT_GEMINI_PRICING_VERSION",
    "PRICING_STATUSES",
    "SCOPE_KINDS",
    "USAGE_SOURCES",
    "BudgetLedger",
    "BudgetLimits",
    "BudgetSnapshot",
    "CircuitBreaker",
    "CircuitState",
    "ModelPricing",
    "PriceQuote",
    "PricingCatalog",
    "ProviderPerformanceTracker",
    "ScopeLimit",
    "UsageRecord",
    "money_str",
    "quantize_cost",
    "scope_key",
    "split_scope_key",
    "to_decimal",
]
