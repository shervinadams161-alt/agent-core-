"""Adaptive per-model AIMD rate limiter and redacted API-key cooldown pool.

Designed to plug optionally into :class:`~agent_core.providers.router.ModelRouter`:

* **Thread-safe** per ``(provider, model)`` pacing using Additive-Increase /
  Multiplicative-Decrease (AIMD) semantics.
* **Honors numeric ``Retry-After``** hints (``error.retry_after_seconds`` or
  ``error.details["retry_after_seconds"]``) on ``429`` / ``503`` / rate-limit /
  unavailable errors.
* **Opt-in by default**: ``RateLimitPolicy(enabled=False)`` performs zero
  sleeps so mock providers and unit tests stay instantaneous.
* **Injectable ``clock`` and ``sleeper``** for deterministic testing without
  real wall-clock waits.
* **Redacted :class:`KeyCooldownPool`** for safe multi-key rotation without
  ever leaking raw secrets in ``repr()``, ``str()``, or snapshots.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..errors import ProviderError, ProviderRateLimitError, ProviderUnavailableError

_THROTTLE_CLASSIFICATIONS = frozenset({"rate_limit", "unavailable"})
_THROTTLE_CODES = frozenset({"provider_rate_limited", "provider_unavailable"})
_THROTTLE_HTTP_STATUSES = frozenset({429, 503})


def _redact_key(key: str, index: int) -> str:
    """Return a non-secret display label for an API key."""
    if len(key) > 6:
        return f"key#{index + 1}(...{key[-4:]})"
    return f"key#{index + 1}(***)"


def _positive_finite_float(value: object) -> float | None:
    if (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and value > 0
    ):
        return float(value)
    return None


def _extract_retry_after(
    error: BaseException | None, explicit: float | None = None
) -> float | None:
    """Extract a positive numeric Retry-After duration in seconds, if present."""
    candidates: list[object] = [explicit]
    if error is not None:
        candidates.append(getattr(error, "retry_after_seconds", None))
        details = getattr(error, "details", None)
        if isinstance(details, Mapping):
            candidates.append(details.get("retry_after_seconds"))
    for value in candidates:
        parsed = _positive_finite_float(value)
        if parsed is not None:
            return parsed
    return None


def is_throttle_error(error: BaseException) -> bool:
    """True when ``error`` signals rate limiting (429) or temporary overload (503)."""
    if isinstance(error, ProviderRateLimitError | ProviderUnavailableError):
        return True
    if isinstance(error, ProviderError):
        if getattr(error, "classification", None) in _THROTTLE_CLASSIFICATIONS:
            return True
        if getattr(error, "code", None) in _THROTTLE_CODES:
            return True
        status_attr = getattr(error, "upstream_status", None)
        if (
            isinstance(status_attr, int)
            and not isinstance(status_attr, bool)
            and status_attr in _THROTTLE_HTTP_STATUSES
        ):
            return True
        details = getattr(error, "details", None)
        if isinstance(details, Mapping):
            status = (
                details.get("status_code")
                or details.get("http_status")
                or details.get("upstream_status")
            )
            if isinstance(status, int) and not isinstance(status, bool):
                return status in _THROTTLE_HTTP_STATUSES
    return False


@dataclass(frozen=True, slots=True)
class RateLimitPolicy:
    """AIMD pacing configuration for :class:`AdaptiveModelRateLimiter`."""

    enabled: bool = False
    min_interval_seconds: float = 0.0
    max_interval_seconds: float = 30.0
    initial_backoff_seconds: float = 1.0
    backoff_multiplier: float = 2.0
    recovery_factor: float = 0.8
    success_streak_to_recover: int = 3
    max_retry_after_seconds: float = 60.0

    def validate(self) -> None:
        if self.min_interval_seconds < 0:
            raise ValueError("min_interval_seconds must be >= 0")
        if self.max_interval_seconds < self.min_interval_seconds:
            raise ValueError("max_interval_seconds must be >= min_interval_seconds")
        if self.initial_backoff_seconds < 0:
            raise ValueError("initial_backoff_seconds must be >= 0")
        if self.backoff_multiplier < 1.0:
            raise ValueError("backoff_multiplier must be >= 1.0")
        if not (0.0 < self.recovery_factor <= 1.0):
            raise ValueError("recovery_factor must be in (0.0, 1.0]")
        if self.success_streak_to_recover < 1:
            raise ValueError("success_streak_to_recover must be >= 1")
        if self.max_retry_after_seconds < 0:
            raise ValueError("max_retry_after_seconds must be >= 0")


@dataclass(slots=True)
class _ModelState:
    current_interval: float
    next_allowed_at: float = 0.0
    cooldown_until: float = 0.0
    success_streak: int = 0
    throttled_count: int = 0
    requests_acquired: int = 0
    total_wait_seconds: float = 0.0


class AdaptiveModelRateLimiter:
    """Thread-safe AIMD rate limiter keyed by ``(provider, model)``.

    The lock is never held while sleeping, so concurrent calls to unrelated
    models (or unrelated slots) do not block each other while waiting.
    """

    def __init__(
        self,
        policy: RateLimitPolicy | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        model_policies: Mapping[tuple[str, str], RateLimitPolicy] | None = None,
    ) -> None:
        self._default_policy = policy or RateLimitPolicy()
        self._default_policy.validate()
        self._model_policies: dict[tuple[str, str], RateLimitPolicy] = {}
        if model_policies:
            for key, override in model_policies.items():
                override.validate()
                self._model_policies[key] = override
        self._clock = clock
        self._sleeper = sleeper
        self._lock = threading.Lock()
        self._states: dict[tuple[str, str], _ModelState] = {}

    @property
    def policy(self) -> RateLimitPolicy:
        return self._default_policy

    def _policy_for(self, key: tuple[str, str]) -> RateLimitPolicy:
        return self._model_policies.get(key, self._default_policy)

    def _state_for_locked(self, key: tuple[str, str], policy: RateLimitPolicy) -> _ModelState:
        state = self._states.get(key)
        if state is None:
            state = _ModelState(current_interval=policy.min_interval_seconds)
            self._states[key] = state
        return state

    def acquire(self, provider: str, model: str) -> float:
        """Reserve the next execution slot for ``(provider, model)`` and wait if needed.

        Returns the duration slept (in seconds). When disabled, returns ``0.0``
        immediately without sleeping or reserving a slot.
        """
        key = (provider, model)
        policy = self._policy_for(key)
        if not policy.enabled:
            return 0.0

        with self._lock:
            now = self._clock()
            state = self._state_for_locked(key, policy)
            earliest = max(now, state.next_allowed_at, state.cooldown_until)
            wait_seconds = max(0.0, earliest - now)
            state.next_allowed_at = earliest + state.current_interval
            state.requests_acquired += 1
            state.total_wait_seconds += wait_seconds

        if wait_seconds > 0.0:
            self._sleeper(wait_seconds)
        return wait_seconds

    def record_success(self, provider: str, model: str) -> None:
        """Record a successful call and gradually recover toward baseline interval."""
        key = (provider, model)
        policy = self._policy_for(key)
        if not policy.enabled:
            return

        with self._lock:
            now = self._clock()
            state = self._state_for_locked(key, policy)
            if state.cooldown_until <= now:
                state.cooldown_until = 0.0
            state.success_streak += 1
            if state.success_streak >= policy.success_streak_to_recover:
                if state.current_interval > policy.min_interval_seconds:
                    recovered = state.current_interval * policy.recovery_factor
                    state.current_interval = max(policy.min_interval_seconds, recovered)
                state.success_streak = 0

    def record_throttle(
        self,
        provider: str,
        model: str,
        *,
        error: BaseException | None = None,
        retry_after_seconds: float | None = None,
    ) -> float:
        """Increase interval multiplicatively and apply cooldown for ``(provider, model)``.

        Returns the cooldown duration applied (in seconds), or ``0.0`` if disabled.
        """
        key = (provider, model)
        policy = self._policy_for(key)
        if not policy.enabled:
            return 0.0

        retry_after = _extract_retry_after(error, retry_after_seconds)
        with self._lock:
            now = self._clock()
            state = self._state_for_locked(key, policy)
            if state.current_interval <= 0.0:
                new_interval = max(policy.initial_backoff_seconds, policy.min_interval_seconds)
            else:
                new_interval = state.current_interval * policy.backoff_multiplier
            state.current_interval = min(new_interval, policy.max_interval_seconds)

            cooldown = state.current_interval
            if retry_after is not None:
                bounded_retry_after = min(retry_after, policy.max_retry_after_seconds)
                cooldown = max(cooldown, bounded_retry_after)

            state.cooldown_until = max(state.cooldown_until, now + cooldown)
            state.success_streak = 0
            state.throttled_count += 1
            return cooldown

    def record_error(self, provider: str, model: str, error: BaseException) -> float:
        """Apply backoff only if ``error`` is a rate-limit or unavailable error."""
        if not is_throttle_error(error):
            return 0.0
        return self.record_throttle(provider, model, error=error)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Return per-model observability metrics keyed by ``'provider/model'``."""
        with self._lock:
            now = self._clock()
            out: dict[str, dict[str, Any]] = {}
            for (provider, model), state in sorted(self._states.items()):
                policy = self._policy_for((provider, model))
                cooldown_rem = max(0.0, state.cooldown_until - now)
                out[f"{provider}/{model}"] = {
                    "provider": provider,
                    "model": model,
                    "enabled": policy.enabled,
                    "current_interval_seconds": round(state.current_interval, 6),
                    "cooldown_remaining_seconds": round(cooldown_rem, 6),
                    "success_streak": state.success_streak,
                    "throttled_count": state.throttled_count,
                    "requests_acquired": state.requests_acquired,
                    "total_wait_seconds": round(state.total_wait_seconds, 6),
                }
            return out


@dataclass(slots=True)
class _KeyEntry:
    secret: str = field(repr=False)
    label: str
    cooldown_until: float = 0.0
    cooldown_count: int = 0
    success_count: int = 0


class KeyCooldownPool:
    """Thread-safe round-robin API-key pool with per-key cooldown deadlines.

    Raw key values are never included in ``repr()``, ``str()``, or
    :meth:`snapshot`.
    """

    def __init__(
        self,
        keys: Sequence[str],
        *,
        clock: Callable[[], float] = time.monotonic,
        default_cooldown_seconds: float = 30.0,
    ) -> None:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in keys:
            k = raw.strip()
            if k and k not in seen:
                seen.add(k)
                cleaned.append(k)
        if not cleaned:
            raise ValueError("KeyCooldownPool requires at least one non-empty API key")
        if default_cooldown_seconds < 0:
            raise ValueError("default_cooldown_seconds must be >= 0")
        self._clock = clock
        self._default_cooldown_seconds = default_cooldown_seconds
        self._lock = threading.Lock()
        self._cursor = 0
        self._entries = [
            _KeyEntry(secret=k, label=_redact_key(k, idx)) for idx, k in enumerate(cleaned)
        ]

    def __len__(self) -> int:
        return len(self._entries)

    def __repr__(self) -> str:
        labels = ", ".join(e.label for e in self._entries)
        return f"KeyCooldownPool([{labels}])"

    __str__ = __repr__

    def _resolve_index_locked(self, key_or_index: int | str) -> int:
        if isinstance(key_or_index, int) and not isinstance(key_or_index, bool):
            if 0 <= key_or_index < len(self._entries):
                return key_or_index
            raise IndexError(f"key index out of range: {key_or_index}")
        for idx, entry in enumerate(self._entries):
            if entry.secret == key_or_index:
                return idx
        raise KeyError("unknown API key")

    def acquire(self) -> tuple[int, str] | None:
        """Return ``(index, secret)`` for the next available key, or ``None`` if all cool down."""
        with self._lock:
            now = self._clock()
            count = len(self._entries)
            for offset in range(count):
                idx = (self._cursor + offset) % count
                if self._entries[idx].cooldown_until <= now:
                    self._cursor = (idx + 1) % count
                    return idx, self._entries[idx].secret
            return None

    def mark_cooldown(
        self,
        key_or_index: int | str,
        *,
        seconds: float | None = None,
        retry_after_seconds: float | None = None,
    ) -> float:
        """Place a key on cooldown and advance the cursor past it."""
        with self._lock:
            idx = self._resolve_index_locked(key_or_index)
            parsed_retry_after = _positive_finite_float(retry_after_seconds)
            if seconds is not None and parsed_retry_after is not None:
                base = max(max(0.0, float(seconds)), parsed_retry_after)
            elif parsed_retry_after is not None:
                base = parsed_retry_after
            elif seconds is not None:
                base = max(0.0, float(seconds))
            else:
                base = self._default_cooldown_seconds
            now = self._clock()
            entry = self._entries[idx]
            entry.cooldown_until = max(entry.cooldown_until, now + base)
            entry.cooldown_count += 1
            if self._cursor == idx:
                self._cursor = (idx + 1) % len(self._entries)
            return base

    def redact(self, text: str) -> str:
        """Replace any API key held by this pool in ``text`` with ``[redacted]``."""
        if not text:
            return text
        with self._lock:
            secrets = sorted(
                (entry.secret for entry in self._entries if len(entry.secret) >= 4),
                key=len,
                reverse=True,
            )
        redacted = text
        for secret in secrets:
            if secret in redacted:
                redacted = redacted.replace(secret, "[redacted]")
        return redacted

    def mark_success(self, key_or_index: int | str) -> None:
        """Record a successful request with this key."""
        with self._lock:
            idx = self._resolve_index_locked(key_or_index)
            now = self._clock()
            entry = self._entries[idx]
            if entry.cooldown_until <= now:
                entry.cooldown_until = 0.0
            entry.success_count += 1

    def soonest_available_in(self) -> float:
        """Seconds until at least one key exits cooldown (``0.0`` if one is ready now)."""
        with self._lock:
            now = self._clock()
            return min(max(0.0, e.cooldown_until - now) for e in self._entries)

    def snapshot(self) -> list[dict[str, Any]]:
        """Return redacted per-key status suitable for logs and observability."""
        with self._lock:
            now = self._clock()
            return [
                {
                    "index": idx,
                    "label": entry.label,
                    "cooldown_remaining_seconds": round(max(0.0, entry.cooldown_until - now), 6),
                    "cooldown_count": entry.cooldown_count,
                    "success_count": entry.success_count,
                }
                for idx, entry in enumerate(self._entries)
            ]


__all__ = [
    "AdaptiveModelRateLimiter",
    "KeyCooldownPool",
    "RateLimitPolicy",
    "is_throttle_error",
]
