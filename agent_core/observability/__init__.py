"""Structured logs and execution tracing.

* :class:`JsonLogger` writes one JSON object per line to a stream.
* :class:`Tracer` creates trace contexts (``trace_id``) and records spans with
  durations, forming an in-memory execution trace per request/task.
"""

from .logging import JsonLogger, LogLevel, get_logger, new_logger
from .tracing import Span, TraceContext, Tracer

__all__ = [
    "JsonLogger",
    "LogLevel",
    "Span",
    "TraceContext",
    "Tracer",
    "get_logger",
    "new_logger",
]
