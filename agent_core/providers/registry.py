"""Provider registry with health and availability tracking.

The registry is the single place that knows which providers exist, what they
expose, and whether they are currently usable.  It contains no routing logic
(:mod:`agent_core.providers.router` owns selection) and no retry logic.

Availability is derived from three inputs:

1. configuration (``enabled`` flag, credentials present),
2. health tracking (consecutive failures vs. threshold and a cooldown window),
3. the injected clock (so cooldowns are deterministic in tests).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..clock import Clock, SystemClock, format_iso
from ..errors import ConfigError, ConflictError, ProviderNotFoundError
from .base import ModelCapabilities, ModelProvider, ModelSpec, ProviderHealth
from .config import ProviderConfig


@dataclass
class _HealthState:
    consecutive_failures: int = 0
    cooldown_until: datetime | None = None
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None
    last_error: str | None = None
    last_latency_ms: float | None = None


class ProviderRegistry:
    def __init__(self, *, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()
        self._providers: dict[str, ModelProvider] = {}
        self._configs: dict[str, ProviderConfig] = {}
        self._health: dict[str, _HealthState] = {}
        self._lock = threading.RLock()

    # -- registration --------------------------------------------------------
    def register(self, provider: ModelProvider, config: ProviderConfig) -> None:
        """Register a provider; the configuration is validated first."""
        config.validate()
        if getattr(provider, "name", None) != config.name:
            raise ConfigError(
                f"provider instance name {getattr(provider, 'name', None)!r} does not match "
                f"configuration name {config.name!r}"
            )
        with self._lock:
            if config.name in self._providers:
                raise ConflictError(
                    f"provider already registered: {config.name}",
                    details={"provider": config.name},
                )
            self._providers[config.name] = provider
            self._configs[config.name] = config
            self._health[config.name] = _HealthState()

    def has(self, name: str) -> bool:
        with self._lock:
            return name in self._providers

    def get(self, name: str) -> ModelProvider:
        with self._lock:
            provider = self._providers.get(name)
        if provider is None:
            raise ProviderNotFoundError(
                f"provider not registered: {name}", details={"provider": name}
            )
        return provider

    def config(self, name: str) -> ProviderConfig:
        with self._lock:
            config = self._configs.get(name)
        if config is None:
            raise ProviderNotFoundError(
                f"provider not registered: {name}", details={"provider": name}
            )
        return config

    def names(self) -> list[str]:
        with self._lock:
            return sorted(self._providers)

    def configs(self) -> list[ProviderConfig]:
        with self._lock:
            return [self._configs[n] for n in self.names()]

    def models(self, name: str) -> tuple[ModelSpec, ...]:
        return self.get(name).models()

    def capabilities(self, provider: str, model: str) -> ModelCapabilities | None:
        return self.get(provider).capabilities(model)

    # -- health / availability -----------------------------------------------
    def _requires_credentials(self, config: ProviderConfig) -> bool:
        return config.kind != "mock"

    def record_success(self, name: str, *, latency_ms: float | None = None) -> None:
        now = self._clock.now()
        with self._lock:
            state = self._health.setdefault(name, _HealthState())
            state.consecutive_failures = 0
            state.cooldown_until = None
            state.last_success_at = now
            state.last_error = None
            if latency_ms is not None:
                state.last_latency_ms = latency_ms

    def record_failure(self, name: str, *, error: str, cooldown: bool = False) -> None:
        now = self._clock.now()
        with self._lock:
            state = self._health.setdefault(name, _HealthState())
            state.consecutive_failures += 1
            state.last_failure_at = now
            state.last_error = error[:200]
            config = self._configs.get(name)
            if config is not None:
                threshold = config.failure_threshold
                if cooldown and state.consecutive_failures >= threshold:
                    state.cooldown_until = now + timedelta(seconds=config.cooldown_seconds)

    def health(self, name: str) -> ProviderHealth:
        config = self.config(name)
        now = self._clock.now()
        with self._lock:
            state = self._health.get(name, _HealthState())
            threshold = config.failure_threshold
            cooldown = (
                state.cooldown_until
                if state.cooldown_until is not None and state.cooldown_until > now
                else None
            )
            if not config.enabled:
                status = "disabled"
                available = False
                reason: str | None = "disabled_by_configuration"
            elif self._requires_credentials(config) and not config.has_credentials:
                status = "credentials_missing"
                available = False
                reason = "missing_credentials"
            elif cooldown is not None:
                status = "unavailable"
                available = False
                reason = "cooldown_after_failures"
            elif state.consecutive_failures >= threshold:
                status = "degraded"
                available = True
                reason = "failure_threshold_reached"
            elif state.consecutive_failures > 0:
                status = "degraded"
                available = True
                reason = None
            elif state.last_success_at is None:
                status = "unknown"
                available = True
                reason = None
            else:
                status = "healthy"
                available = True
                reason = None
            return ProviderHealth(
                provider=name,
                status=status,
                available=available,
                unavailable_reason=reason,
                consecutive_failures=state.consecutive_failures,
                failure_threshold=threshold,
                cooldown_until=format_iso(cooldown),
                last_success_at=format_iso(state.last_success_at),
                last_failure_at=format_iso(state.last_failure_at),
                last_error=state.last_error,
                last_latency_ms=state.last_latency_ms,
            )

    def is_available(self, name: str) -> bool:
        try:
            return self.health(name).available
        except ProviderNotFoundError:
            return False

    def health_snapshot(self) -> list[ProviderHealth]:
        return [self.health(name) for name in self.names()]

    def reset_health(self, name: str) -> None:
        """Clear failure state (operator action after fixing a provider)."""
        self.get(name)
        with self._lock:
            self._health[name] = _HealthState()


__all__ = ["ProviderRegistry"]
