"""Typed configuration loaded from environment variables (no secrets in code).

Every value has a safe default.  ``api_token`` and ``operator_key`` are read
from the environment only and are never logged; the API refuses to bind a
non-loopback address unless a token is configured.
"""

from __future__ import annotations

import ipaddress
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace


@dataclass(frozen=True, slots=True)
class Settings:
    db_path: str = "var/agent_core.db"
    api_host: str = "127.0.0.1"
    api_port: int = 8430
    api_token: str | None = None
    operator_key: str | None = None
    log_level: str = "INFO"
    max_body_bytes: int = 262144
    approval_ttl_seconds: int = 900

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        source = os.environ if env is None else env
        return cls(
            db_path=source.get("AGENT_CORE_DB_PATH", "var/agent_core.db"),
            api_host=source.get("AGENT_CORE_API_HOST", "127.0.0.1"),
            api_port=int(source.get("AGENT_CORE_API_PORT", "8430")),
            api_token=(source.get("AGENT_CORE_API_TOKEN") or None),
            operator_key=(source.get("AGENT_CORE_OPERATOR_KEY") or None),
            log_level=source.get("AGENT_CORE_LOG_LEVEL", "INFO").upper(),
            max_body_bytes=int(source.get("AGENT_CORE_MAX_BODY_BYTES", "262144")),
            approval_ttl_seconds=int(source.get("AGENT_CORE_APPROVAL_TTL_SECONDS", "900")),
        )

    def with_overrides(self, **changes: object) -> Settings:
        return replace(self, **changes)  # type: ignore[arg-type]

    @property
    def is_loopback(self) -> bool:
        try:
            return ipaddress.ip_address(self.api_host).is_loopback
        except ValueError:
            return self.api_host in ("localhost",)

    def validate_for_bind(self) -> None:
        from .errors import ConfigError

        if not self.is_loopback and not self.api_token:
            raise ConfigError(
                "refusing to bind a non-loopback address without AGENT_CORE_API_TOKEN configured"
            )
        if self.max_body_bytes < 1024:
            raise ConfigError("AGENT_CORE_MAX_BODY_BYTES must be >= 1024")
        if not (0 <= self.api_port < 65536):
            raise ConfigError("AGENT_CORE_API_PORT must be 0..65535 (0 = ephemeral port)")
        if not (1 <= self.approval_ttl_seconds <= 86400):
            raise ConfigError("AGENT_CORE_APPROVAL_TTL_SECONDS must be 1..86400")

    def to_public_dict(self) -> dict[str, object]:
        """Config snapshot safe to return over HTTP: secrets reduced to presence flags."""
        return {
            "db_path": self.db_path,
            "api_host": self.api_host,
            "api_port": self.api_port,
            "api_token_configured": bool(self.api_token),
            "operator_key_configured": bool(self.operator_key),
            "log_level": self.log_level,
            "max_body_bytes": self.max_body_bytes,
            "approval_ttl_seconds": self.approval_ttl_seconds,
        }
