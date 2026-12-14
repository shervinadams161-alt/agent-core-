"""Minimal structured JSON logging (stdlib only).

Every record is a single line: ``{"ts", "level", "logger", "message", "fields"}``.

Redaction is centralized in :mod:`agent_core.observability.redaction`: fields
whose *name* looks like a credential are removed, and credential-shaped
*values* (plus every registered secret) are replaced wherever they appear —
in the message as well as in the fields.  The request id bound to the current
context (:mod:`agent_core.observability.context`) is attached automatically.
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import UTC, datetime
from enum import IntEnum
from typing import Any, TextIO

from .context import current_request_id
from .redaction import redact_fields, redact_text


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
        merged: dict[str, Any] = {**self._bound, **fields}
        request_id = current_request_id()
        if request_id is not None:
            merged.setdefault("request_id", request_id)
        record = {
            "ts": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "level": level.name,
            "logger": self.name,
            "message": redact_text(message),
            "fields": redact_fields(merged),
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
