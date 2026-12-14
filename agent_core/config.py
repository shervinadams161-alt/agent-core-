"""Configuration (Scope K).

Conservative local defaults: no network access, no credentials, bounded
queues/history/memory, strict tool authorization, and finite timeouts.
Configuration is validated eagerly; unsafe or malformed values fail fast.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field

from agent_core.errors import ConfigurationError

_MAX_WORKERS = 32
_MAX_QUEUE = 10_000
_MAX_TASK_HISTORY = 100_000
_MAX_AGENT_HISTORY = 100_000
_MAX_AGENT_HISTORY_CHARS = 100_000_000
_MAX_MEMORY_ENTRIES = 100_000
_MAX_TIMEOUT = 600.0


@dataclass(frozen=True)
class AgentConfig:
    """Immutable runtime configuration."""

    max_workers: int = 4
    max_queue_size: int = 1000
    max_task_history: int = 10_000
    max_agent_history: int = 1000
    max_agent_history_chars: int = 1_000_000
    default_timeout: float = 30.0
    max_memory_entries: int = 10_000
    # Local/offline use is unauthenticated by default. Enable this before
    # exposing any API adapter outside the process boundary.
    require_api_key: bool = False
    api_key: str = field(default="", repr=False)
    strict_tool_permissions: bool = True

    def __post_init__(self) -> None:
        for name, value, maximum in (
            ("max_workers", self.max_workers, _MAX_WORKERS),
            ("max_queue_size", self.max_queue_size, _MAX_QUEUE),
            ("max_task_history", self.max_task_history, _MAX_TASK_HISTORY),
            ("max_agent_history", self.max_agent_history, _MAX_AGENT_HISTORY),
            ("max_agent_history_chars", self.max_agent_history_chars, _MAX_AGENT_HISTORY_CHARS),
            ("max_memory_entries", self.max_memory_entries, _MAX_MEMORY_ENTRIES),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= maximum):
                raise ConfigurationError(f"{name} must be an integer in [1, {maximum}]")
        try:
            finite_timeout = math.isfinite(float(self.default_timeout))
        except (OverflowError, TypeError, ValueError):
            finite_timeout = False
        if (
            isinstance(self.default_timeout, bool)
            or not isinstance(self.default_timeout, (int, float))
            or not finite_timeout
            or not (0 < self.default_timeout <= _MAX_TIMEOUT)
        ):
            raise ConfigurationError(f"default_timeout must be finite and in (0, {_MAX_TIMEOUT}]")
        for name in ("require_api_key", "strict_tool_permissions"):
            if not isinstance(getattr(self, name), bool):
                raise ConfigurationError(f"{name} must be a boolean")
        if not isinstance(self.api_key, str):
            raise ConfigurationError("api_key must be a string")
        if len(self.api_key) > 4096:
            raise ConfigurationError("api_key exceeds maximum length 4096")
        if self.require_api_key and not self.api_key:
            raise ConfigurationError("api_key is required when require_api_key=True")

    @classmethod
    def from_env(cls, prefix: str = "AGENT_CORE_") -> "AgentConfig":
        """Build config from whitelisted environment keys.

        Invalid values raise ConfigurationError; they are never silently
        replaced by weaker defaults. Unknown keys are ignored.
        """

        def _int(name: str, default: int) -> int:
            raw = os.environ.get(prefix + name)
            if raw is None or raw == "":
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise ConfigurationError(f"{prefix}{name} must be an integer") from exc

        def _float(name: str, default: float) -> float:
            raw = os.environ.get(prefix + name)
            if raw is None or raw == "":
                return default
            try:
                return float(raw)
            except ValueError as exc:
                raise ConfigurationError(f"{prefix}{name} must be a number") from exc

        def _bool(name: str, default: bool) -> bool:
            raw = os.environ.get(prefix + name)
            if raw is None or raw == "":
                return default
            lowered = raw.strip().lower()
            if lowered in ("1", "true", "yes", "on"):
                return True
            if lowered in ("0", "false", "no", "off"):
                return False
            raise ConfigurationError(f"{prefix}{name} must be a boolean")

        return cls(
            max_workers=_int("MAX_WORKERS", 4),
            max_queue_size=_int("MAX_QUEUE_SIZE", 1000),
            max_task_history=_int("MAX_TASK_HISTORY", 10_000),
            max_agent_history=_int("MAX_AGENT_HISTORY", 1000),
            max_agent_history_chars=_int("MAX_AGENT_HISTORY_CHARS", 1_000_000),
            default_timeout=_float("DEFAULT_TIMEOUT", 30.0),
            max_memory_entries=_int("MAX_MEMORY_ENTRIES", 10_000),
            require_api_key=_bool("REQUIRE_API_KEY", False),
            api_key=os.environ.get(prefix + "API_KEY", ""),
            strict_tool_permissions=_bool("STRICT_TOOL_PERMISSIONS", True),
        )
