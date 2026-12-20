"""Execution tracing with trace contexts and timed spans.

Spans are kept in memory only (bounded by ``max_spans``) because Phase 1 has
no external collector.  ``Tracer.snapshot()`` returns recent traces for the
API's ``/v1/traces`` endpoint and for tests.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from ..clock import format_iso, utcnow
from ..ids import trace_id as new_trace_id


@dataclass(frozen=True, slots=True)
class Span:
    trace_id: str
    span_id: int
    name: str
    started_at: float
    duration_ms: float
    attributes: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "name": self.name,
            "started_at_unix": self.started_at,
            "duration_ms": round(self.duration_ms, 3),
            "attributes": self.attributes,
        }


class TraceContext:
    """A single trace; spans recorded through it share one trace_id."""

    def __init__(self, tracer: Tracer, trace_id: str) -> None:
        self._tracer = tracer
        self.trace_id = trace_id

    def span(self, name: str, **attributes: Any) -> SpanRecorder:
        return SpanRecorder(self._tracer, self.trace_id, name, attributes)


class SpanRecorder:
    def __init__(
        self, tracer: Tracer, trace_id: str, name: str, attributes: dict[str, Any]
    ) -> None:
        self._tracer = tracer
        self._trace_id = trace_id
        self._name = name
        self._attributes = dict(attributes)
        self._started = 0.0

    def __enter__(self) -> SpanRecorder:
        self._started = time.perf_counter()
        return self

    def set(self, **attributes: Any) -> SpanRecorder:
        self._attributes.update(attributes)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        duration_ms = (time.perf_counter() - self._started) * 1000.0
        if exc is not None:
            self._attributes.setdefault("error", type(exc).__name__)
        self._tracer.record(
            Span(
                trace_id=self._trace_id,
                span_id=self._tracer.next_span_id(),
                name=self._name,
                started_at=time.time(),
                duration_ms=duration_ms,
                attributes=self._attributes,
            )
        )


class Tracer:
    def __init__(self, *, max_spans: int = 5000) -> None:
        self._lock = threading.Lock()
        self._spans: deque[Span] = deque(maxlen=max_spans)
        self._span_seq = 0
        self._export_callback: Any = None

    def set_export_callback(self, callback: Any) -> None:
        """Install a best-effort observer; callback failures never affect execution."""
        with self._lock:
            self._export_callback = callback

    def start_trace(self, trace_id: str | None = None) -> TraceContext:
        return TraceContext(self, trace_id or new_trace_id())

    def next_span_id(self) -> int:
        with self._lock:
            self._span_seq += 1
            return self._span_seq

    def record(self, span: Span) -> None:
        with self._lock:
            self._spans.append(span)
            callback = self._export_callback
        if callback is not None:
            try:
                callback(span)
            except Exception:
                # Export is an optional side channel and must not break execution.
                return

    def spans_for(self, trace_id: str) -> list[Span]:
        with self._lock:
            return [s for s in self._spans if s.trace_id == trace_id]

    def recent(self, limit: int = 100, *, offset: int = 0) -> list[Span]:
        """Up to ``limit`` spans, oldest → newest, ending ``offset`` spans
        before the newest one (offset 0 is the most recent window)."""
        with self._lock:
            spans = list(self._spans)
        end = max(0, len(spans) - max(0, offset))
        start = max(0, end - max(0, limit))
        return spans[start:end]

    def export(self, limit: int = 200, *, offset: int = 0) -> list[dict[str, Any]]:
        recorded_at = format_iso(utcnow())
        return [
            {**s.to_dict(), "recorded_at": recorded_at} for s in self.recent(limit, offset=offset)
        ]
