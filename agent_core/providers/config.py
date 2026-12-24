"""Provider configuration models, environment loading and validation.

Configuration is typed data; credentials are read from the environment by
:func:`provider_configs_from_env` and passed in as ``ProviderConfig.api_key``.
The key is never included in dictionaries, logs, or error messages
(``to_public_dict`` reduces it to a boolean).

Environment variables (all optional; safe defaults apply):

* ``AGENT_CORE_MODEL_PROVIDER`` — default provider name (e.g. ``mock``)
* ``AGENT_CORE_MODEL`` — default model name (e.g. ``mock-fast``)
* ``AGENT_CORE_PROVIDER_FALLBACKS`` — comma-separated ``provider:model`` list
  tried in order when the selected provider/model cannot serve a request
  (explicit fallback; empty by default = no substitution)
* ``AGENT_CORE_MODEL_TIMEOUT_SECONDS`` — per-request timeout (default 30)
* ``AGENT_CORE_MODEL_MAX_RETRIES`` — retries per provider call (default 2)
* ``AGENT_CORE_MODEL_RETRY_BASE_DELAY_SECONDS`` (default 0.25)
* ``AGENT_CORE_MODEL_STREAMING`` — ``true``/``false`` (default false)
* ``AGENT_CORE_MODEL_MAX_OUTPUT_TOKENS`` — default output cap (default 1024)
* ``AGENT_CORE_CONTEXT_MAX_TOKENS`` — prompt budget (default 8000)
* ``AGENT_CORE_CONTEXT_TRUNCATION`` — ``drop_oldest`` | ``drop_oldest_user`` | ``error``
  (default ``drop_oldest``)
* ``AGENT_CORE_MOCK_PROVIDERS`` — provider names to register as mock providers
  (default ``mock`` when no other provider is configured)
* ``AGENT_CORE_ANTHROPIC_API_KEY`` — Anthropic API key (never logged)
* ``AGENT_CORE_ANTHROPIC_BASE_URL`` (default ``https://api.anthropic.com``)
* ``AGENT_CORE_ANTHROPIC_MODELS`` — comma-separated model overrides exposed
  by the Anthropic provider (default: the built-in model catalogue)
* ``AGENT_CORE_ANTHROPIC_ENABLED`` — ``false`` to register the provider disabled
* ``GEMINI_API_KEY`` — Google AI Studio Gemini API key (never logged). Also
  accepted as ``AGENT_CORE_GEMINI_API_KEY``.
* ``AGENT_CORE_GEMINI_BASE_URL`` (default ``https://generativelanguage.googleapis.com``)
* ``AGENT_CORE_GEMINI_MODELS`` — comma-separated model overrides exposed by
  the Gemini provider (default: the built-in model catalogue)
* ``AGENT_CORE_GEMINI_ENABLED`` — ``false`` to register the Gemini provider
  disabled
* ``AGENT_CORE_GEMINI_THINKING_LEVEL`` — optional ``minimal``/``low``/
  ``medium``/``high``/``xhigh`` sent as ``thinkingConfig.thinkingLevel``
* ``AGENT_CORE_ANTHROPIC_SKIP_KEY_VALIDATION`` / ``AGENT_CORE_GEMINI_SKIP_KEY_VALIDATION``
  — ``true`` to accept a key that is not in the provider's native format
  (a compatible proxy that issues its own keys)

Validation happens at configuration time (:meth:`ProviderConfig.validate`), so
a misconfigured provider fails loudly at startup with a ``ConfigError`` instead
of at the first model call.  A key that is present but cannot be in the
provider's format is such a misconfiguration: it is rejected at startup unless
the matching ``*_SKIP_KEY_VALIDATION`` variable opts out explicitly.  The error
never contains the key or any part of it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..errors import ConfigError
from .gemini import THINKING_LEVELS as GEMINI_THINKING_LEVELS

SUPPORTED_PROVIDER_KINDS = frozenset({"mock", "anthropic", "gemini"})

#: Native credential shapes, checked at startup.  These are format checks, not
#: authenticity checks: a well-formed key can still be revoked or wrong.
ANTHROPIC_KEY_RE = re.compile(r"^sk-ant-[A-Za-z0-9_\-]{16,}$")
GEMINI_KEY_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^AIza[0-9A-Za-z_\-]{30,}$"),  # Google AI Studio API key
    re.compile(r"^AQ\.[0-9A-Za-z_\-]{20,}$"),  # Google authorization (auth) key
)
#: Environment variable that opts a provider out of the format check.
SKIP_KEY_VALIDATION_ENV = {
    "anthropic": "AGENT_CORE_ANTHROPIC_SKIP_KEY_VALIDATION",
    "gemini": "AGENT_CORE_GEMINI_SKIP_KEY_VALIDATION",
}


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay_seconds: float = 0.25
    max_delay_seconds: float = 4.0

    def validate(self) -> None:
        if self.max_attempts < 1 or self.max_attempts > 10:
            raise ConfigError("retry max_attempts must be between 1 and 10")
        if self.base_delay_seconds < 0 or self.base_delay_seconds > 60:
            raise ConfigError("retry base_delay_seconds must be between 0 and 60")
        if self.max_delay_seconds < self.base_delay_seconds or self.max_delay_seconds > 300:
            raise ConfigError("retry max_delay_seconds must be >= base_delay_seconds and <= 300")

    def delay_for(self, attempt: int) -> float:
        """Exponential backoff bounded by ``max_delay_seconds``."""
        if attempt <= 0:
            return 0.0
        return float(min(self.max_delay_seconds, self.base_delay_seconds * (2 ** (attempt - 1))))

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "max_attempts": self.max_attempts,
            "base_delay_seconds": self.base_delay_seconds,
            "max_delay_seconds": self.max_delay_seconds,
        }


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """Declarative configuration for one provider instance."""

    name: str
    kind: str = "mock"
    api_key: str | None = None
    api_keys: tuple[str, ...] = ()
    base_url: str | None = None
    timeout_seconds: float = 30.0
    max_output_tokens: int = 1024
    default_model: str | None = None
    enabled: bool = True
    max_retries: int = 2
    retry_base_delay_seconds: float = 0.25
    retry_max_delay_seconds: float = 4.0
    failure_threshold: int = 3
    cooldown_seconds: float = 30.0
    priority: int = 100
    extra: dict[str, Any] = field(default_factory=dict)
    #: True when a compatible proxy issues keys in a non-native format.
    skip_key_validation: bool = False

    def validate(self) -> None:
        if not self.name or not self.name.strip():
            raise ConfigError("provider name must be non-empty")
        if self.kind not in SUPPORTED_PROVIDER_KINDS:
            raise ConfigError(
                f"unsupported provider kind: {self.kind!r}",
                details={"allowed": sorted(SUPPORTED_PROVIDER_KINDS)},
            )
        if self.kind != "mock" and not self.base_url:
            raise ConfigError(f"provider {self.name!r} ({self.kind}) requires base_url")
        if self.base_url is not None and not (
            self.base_url.startswith("https://") or self.base_url.startswith("http://")
        ):
            raise ConfigError(f"provider {self.name!r} base_url must be an http(s) URL")
        if self.timeout_seconds <= 0 or self.timeout_seconds > 600:
            raise ConfigError("provider timeout_seconds must be in (0, 600]")
        if self.max_output_tokens < 1 or self.max_output_tokens > 32000:
            raise ConfigError("provider max_output_tokens must be between 1 and 32000")
        if self.max_retries < 0 or self.max_retries > 10:
            raise ConfigError("provider max_retries must be between 0 and 10")
        if self.failure_threshold < 1 or self.failure_threshold > 100:
            raise ConfigError("provider failure_threshold must be between 1 and 100")
        if self.cooldown_seconds < 0 or self.cooldown_seconds > 3600:
            raise ConfigError("provider cooldown_seconds must be between 0 and 3600")
        if self.kind == "gemini" and "thinking_level" in self.extra:
            level = self.extra.get("thinking_level")
            if level is not None and str(level).strip().lower() not in GEMINI_THINKING_LEVELS:
                raise ConfigError(
                    "gemini thinking_level must be one of minimal, low, medium, high, xhigh",
                    details={"field": "thinking_level"},
                )
        RetryPolicy(
            max_attempts=self.max_retries + 1,
            base_delay_seconds=self.retry_base_delay_seconds,
            max_delay_seconds=self.retry_max_delay_seconds,
        ).validate()
        self._validate_api_key()

    def _validate_single_key(self, key: str, *, field_name: str) -> None:
        if self.kind == "anthropic":
            matches = bool(ANTHROPIC_KEY_RE.match(key))
            expected = "sk-ant-…"
        else:
            matches = any(pattern.match(key) for pattern in GEMINI_KEY_RES)
            expected = "AIza… or AQ.…"
        if matches:
            return
        skip_env = SKIP_KEY_VALIDATION_ENV[self.kind]
        raise ConfigError(
            f"provider {self.name!r} ({self.kind}) API key is not in the {self.kind} format "
            f"(expected {expected}); set {skip_env}=true for a compatible proxy that issues "
            "its own keys",
            details={
                "provider": self.name,
                "kind": self.kind,
                "field": field_name,
                "skip_validation": skip_env,
            },
        )

    def _validate_api_key(self) -> None:
        """Reject a credential that cannot be in this provider kind's format.

        Only the *format* is checked, and only when a key is present.  A
        missing key is not a startup error: the provider registers as
        unavailable (``credentials_missing``) and every call fails explicitly.
        Compatible proxies opt out with ``skip_key_validation``.  Neither the
        message nor ``details`` ever contains the key or a part of it.
        """
        if self.kind == "mock" or self.skip_key_validation:
            return
        if self.api_key:
            self._validate_single_key(
                self.api_key, field_name=f"AGENT_CORE_{self.kind.upper()}_API_KEY"
            )
        for candidate in self.api_keys:
            cleaned = candidate.strip() if isinstance(candidate, str) else ""
            if not cleaned:
                continue
            field_name = (
                "GEMINI_API_KEYS"
                if self.kind == "gemini"
                else f"AGENT_CORE_{self.kind.upper()}_API_KEY"
            )
            self._validate_single_key(cleaned, field_name=field_name)

    def retry_policy(self) -> RetryPolicy:
        return RetryPolicy(
            max_attempts=self.max_retries + 1,
            base_delay_seconds=self.retry_base_delay_seconds,
            max_delay_seconds=self.retry_max_delay_seconds,
        )

    @property
    def effective_api_keys(self) -> tuple[str, ...]:
        """Ordered, deduplicated non-empty API keys combining ``api_key`` and ``api_keys``."""
        ordered: list[str] = []
        seen: set[str] = set()
        for raw in (self.api_key, *self.api_keys):
            if isinstance(raw, str):
                cleaned = raw.strip()
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    ordered.append(cleaned)
        return tuple(ordered)

    @property
    def has_credentials(self) -> bool:
        return bool(self.effective_api_keys)

    def to_public_dict(self) -> dict[str, Any]:
        """Configuration snapshot safe for logs and API output (no credentials)."""
        return {
            "name": self.name,
            "kind": self.kind,
            "base_url": self.base_url,
            "timeout_seconds": self.timeout_seconds,
            "max_output_tokens": self.max_output_tokens,
            "default_model": self.default_model,
            "enabled": self.enabled,
            "max_retries": self.max_retries,
            "failure_threshold": self.failure_threshold,
            "cooldown_seconds": self.cooldown_seconds,
            "priority": self.priority,
            "api_key_configured": self.has_credentials,
            "api_key_count": len(self.effective_api_keys),
            "key_validation_skipped": self.skip_key_validation,
        }


def validate_provider_config(config: ProviderConfig) -> ProviderConfig:
    """Validate and return the config (raising :class:`ConfigError`)."""
    config.validate()
    return config


def _env_str(env: Mapping[str, str], key: str, default: str | None = None) -> str | None:
    value = env.get(key)
    if value is None:
        return default
    value = value.strip()
    return value or default


def _env_float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be a number", details={"field": key}) from exc


def _env_int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer", details={"field": key}) from exc


def _env_keys(env: Mapping[str, str], *var_names: str) -> tuple[str, ...]:
    """Parse comma/newline-separated API keys across env vars, deduplicating in order."""
    keys: list[str] = []
    seen: set[str] = set()
    for var_name in var_names:
        raw = env.get(var_name)
        if not raw:
            continue
        for piece in re.split(r"[,\n]+", raw):
            cleaned = piece.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                keys.append(cleaned)
    return tuple(keys)


def _env_bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{key} must be a boolean (true/false)", details={"field": key})


def parse_fallback_pairs(raw: str | None) -> tuple[tuple[str, str], ...]:
    """Parse ``provider:model,provider2:model2`` into validated pairs."""
    if not raw or not raw.strip():
        return ()
    pairs: list[tuple[str, str]] = []
    for item in raw.split(","):
        piece = item.strip()
        if not piece:
            continue
        if ":" not in piece:
            raise ConfigError(
                "AGENT_CORE_PROVIDER_FALLBACKS entries must be 'provider:model'",
                details={"entry": piece},
            )
        provider, model = piece.split(":", 1)
        provider, model = provider.strip(), model.strip()
        if not provider or not model:
            raise ConfigError(
                "AGENT_CORE_PROVIDER_FALLBACKS entries must be 'provider:model'",
                details={"entry": piece},
            )
        if (provider, model) not in pairs:
            pairs.append((provider, model))
    return tuple(pairs)


def provider_configs_from_env(
    env: Mapping[str, str],
    *,
    include_mock_default: bool = True,
) -> list[ProviderConfig]:
    """Build provider configurations from environment variables.

    * If ``AGENT_CORE_ANTHROPIC_API_KEY`` is present, an ``anthropic`` provider
      is configured (enabled unless ``AGENT_CORE_ANTHROPIC_ENABLED=false``).
    * If ``GEMINI_API_KEY`` (or ``AGENT_CORE_GEMINI_API_KEY``) or
      ``GEMINI_API_KEYS`` is present, a ``gemini`` provider is configured
      (enabled unless ``AGENT_CORE_GEMINI_ENABLED=false``). Multiple keys in
      ``GEMINI_API_KEYS`` (or alongside ``GEMINI_API_KEY``) are attached to
      the provider configuration for :class:`KeyCooldownPool` rotation while
      keeping single ``GEMINI_API_KEY`` behavior 100% backwards compatible.
    * ``AGENT_CORE_MOCK_PROVIDERS`` (comma separated) registers mock providers
      under those names.
    * When neither is configured and ``include_mock_default`` is true, a
      single ``mock`` provider is registered so the runtime works offline.

    Every returned configuration is validated; invalid values raise
    :class:`ConfigError` with the offending field in ``details``.
    """
    configs: list[ProviderConfig] = []
    timeout = _env_float(env, "AGENT_CORE_MODEL_TIMEOUT_SECONDS", 30.0)
    max_output = _env_int(env, "AGENT_CORE_MODEL_MAX_OUTPUT_TOKENS", 1024)
    max_retries = _env_int(env, "AGENT_CORE_MODEL_MAX_RETRIES", 2)
    retry_base = _env_float(env, "AGENT_CORE_MODEL_RETRY_BASE_DELAY_SECONDS", 0.25)
    default_provider = _env_str(env, "AGENT_CORE_MODEL_PROVIDER")
    default_model = _env_str(env, "AGENT_CORE_MODEL")

    api_key = _env_str(env, "AGENT_CORE_ANTHROPIC_API_KEY")
    if api_key:
        anthropic_models = _env_str(env, "AGENT_CORE_ANTHROPIC_MODELS")
        extra: dict[str, Any] = {}
        if anthropic_models:
            extra["models"] = [m.strip() for m in anthropic_models.split(",") if m.strip()]
        cfg = ProviderConfig(
            name="anthropic",
            kind="anthropic",
            api_key=api_key,
            base_url=_env_str(env, "AGENT_CORE_ANTHROPIC_BASE_URL", "https://api.anthropic.com"),
            timeout_seconds=timeout,
            max_output_tokens=max_output,
            default_model=default_model if default_provider in (None, "anthropic") else None,
            enabled=_env_bool(env, "AGENT_CORE_ANTHROPIC_ENABLED", True),
            max_retries=max_retries,
            retry_base_delay_seconds=retry_base,
            extra=extra,
            skip_key_validation=_env_bool(env, SKIP_KEY_VALIDATION_ENV["anthropic"], False),
        )
        cfg.validate()
        configs.append(cfg)

    gemini_single = _env_str(env, "GEMINI_API_KEY") or _env_str(env, "AGENT_CORE_GEMINI_API_KEY")
    gemini_multi = _env_keys(env, "GEMINI_API_KEYS")
    gemini_keys_list: list[str] = []
    seen_gemini_keys: set[str] = set()
    for candidate in ((gemini_single,) if gemini_single else ()) + gemini_multi:
        if candidate and candidate not in seen_gemini_keys:
            seen_gemini_keys.add(candidate)
            gemini_keys_list.append(candidate)
    gemini_key = gemini_keys_list[0] if gemini_keys_list else None
    gemini_api_keys = tuple(gemini_keys_list) if len(gemini_keys_list) >= 2 else ()
    if gemini_key:
        gemini_models = _env_str(env, "AGENT_CORE_GEMINI_MODELS")
        gemini_extra: dict[str, Any] = {}
        if gemini_models:
            gemini_extra["models"] = [m.strip() for m in gemini_models.split(",") if m.strip()]
        thinking_level = _env_str(env, "AGENT_CORE_GEMINI_THINKING_LEVEL")
        if thinking_level:
            gemini_extra["thinking_level"] = thinking_level.lower()
        gcfg = ProviderConfig(
            name="gemini",
            kind="gemini",
            api_key=gemini_key,
            api_keys=gemini_api_keys,
            base_url=_env_str(
                env, "AGENT_CORE_GEMINI_BASE_URL", "https://generativelanguage.googleapis.com"
            ),
            timeout_seconds=timeout,
            max_output_tokens=max_output,
            default_model=default_model if default_provider in (None, "gemini") else None,
            enabled=_env_bool(env, "AGENT_CORE_GEMINI_ENABLED", True),
            max_retries=max_retries,
            retry_base_delay_seconds=retry_base,
            extra=gemini_extra,
            skip_key_validation=_env_bool(env, SKIP_KEY_VALIDATION_ENV["gemini"], False),
        )
        gcfg.validate()
        configs.append(gcfg)

    mock_names_raw = _env_str(env, "AGENT_CORE_MOCK_PROVIDERS")
    mock_names: list[str] = []
    if mock_names_raw:
        mock_names = [n.strip() for n in mock_names_raw.split(",") if n.strip()]
    elif not configs and include_mock_default:
        mock_names = ["mock"]

    for name in mock_names:
        cfg = ProviderConfig(
            name=name,
            kind="mock",
            timeout_seconds=timeout,
            max_output_tokens=max_output,
            default_model=default_model if default_provider in (None, name) else None,
            max_retries=max_retries,
            retry_base_delay_seconds=retry_base,
        )
        cfg.validate()
        configs.append(cfg)
    return configs


__all__ = [
    "ANTHROPIC_KEY_RE",
    "GEMINI_KEY_RES",
    "SKIP_KEY_VALIDATION_ENV",
    "SUPPORTED_PROVIDER_KINDS",
    "ProviderConfig",
    "RetryPolicy",
    "parse_fallback_pairs",
    "provider_configs_from_env",
    "validate_provider_config",
]
