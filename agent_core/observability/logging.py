"""Minimal structured JSON logging (stdlib only).

Every record is a single line: ``{"ts", "level", "logger", "message", "fields"}``.
Secrets are never passed in; the HTTP layer also redacts known-sensitive keys.
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import UTC, datetime
from enum import IntEnum
from typing import Any, TextIO


class LogLevel(IntEnum):
    DEBUG = 10
    INFO = 20
    WARNING = 30
    ERROR = 40

    @classmethod
    def from_name(cls, name: str) -> LogLevel:
        try:
            return cls[name.upper()]
        except KeyError as exc:
            raise ValueError(f"unknown log level: {name!r}") from exc


_SENSITIVE_KEYS = frozenset(
    {
        "token",
        "authorization",
        "api_token",
        "operator_key",
        "x-operator-key",
        "password",
        "secret",
        "approval_token",
    }
)


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: ("[redacted]" if str(k).lower() in _SENSITIVE_KEYS else _redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


class JsonLogger:
    def __init__(
        self,
        name: str = "agent_core",
        *,
        level: LogLevel = LogLevel.INFO,
        stream: TextIO | None = None,
    ) -> None:
        self.name = name
        self.level = level
        self._stream = stream or sys.stderr
        self._lock = threading.Lock()
        self._bound: dict[str, Any] = {}

    def bind(self, **fields: Any) -> JsonLogger:
        """Return a child logger that adds ``fields`` to every record."""
        child = JsonLogger(self.name, level=self.level, stream=self._stream)
        child._bound = {**self._bound, **fields}
        return child

    def _emit(self, level: LogLevel, message: str, **fields: Any) -> None:
        if level < self.level:
            return
        record = {
            "ts": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "level": level.name,
            "logger": self.name,
            "message": message,
            "fields": _redact({**self._bound, **fields}),
        }
        line = json.dumps(record, default=str, separators=(",", ":"))
        with self._lock:
            self._stream.write(line + "\n")
            self._stream.flush()

    def debug(self, message: str, **fields: Any) -> None:
        self._emit(LogLevel.DEBUG, message, **fields)

    def info(self, message: str, **fields: Any) -> None:
        self._emit(LogLevel.INFO, message, **fields)

    def warning(self, message: str, **fields: Any) -> None:
        self._emit(LogLevel.WARNING, message, **fields)

    def error(self, message: str, **fields: Any) -> None:
        self._emit(LogLevel.ERROR, message, **fields)


_configured_level = LogLevel.INFO


def configure_logging(level: LogLevel) -> None:
    """Set the global default level used by :func:`new_logger`."""
    global _configured_level
    _configured_level = level


def new_logger(name: str = "agent_core") -> JsonLogger:
    return JsonLogger(name, level=_configured_level)


def get_logger(name: str = "agent_core") -> JsonLogger:
    return new_logger(name)
