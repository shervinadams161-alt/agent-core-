"""Provider-independent observability export pipeline with OTel-compatible formatting.

Features:
- Provider-independent protocols for trace, metric, and audit event exporters.
- OpenTelemetry-compatible JSON payload formatters with bounded metric labels
  and centralized secret/bearer-token/prompt redaction (reusing
  :mod:`agent_core.observability.redaction`).
- Reliable bounded-buffer export pipeline with safe retries, timeout
  enforcement, backpressure handling, telemetry loss counters, graceful
  shutdown, and strict failure isolation (export errors never break runtime
  execution).
- Deterministic :class:`LocalCollectorSimulator` for offline verification.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .redaction import REDACTED, redact_fields, redact_text

_ALLOWED_METRIC_LABELS = frozenset(
    {
        "status",
        "outcome",
        "event",
        "kind",
        "state",
        "reason",
        "provider",
        "model",
        "role",
        "window",
        "component",
    }
)

_PROMPT_KEYS = frozenset(
    {"prompt", "system_prompt", "user_prompt", "messages", "input_text", "model_input"}
)
_PRIVATE_PERSONAL_KEYS = frozenset(
    {"email", "phone", "telephone", "address", "ip_address", "user_name", "full_name"}
)


def _redact_payload(obj: Any) -> Any:
    """Redact secrets, bearer tokens, and prompt text from exported telemetry."""
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if ks.lower() in _PROMPT_KEYS or ks.lower() in _PRIVATE_PERSONAL_KEYS:
                out[ks] = REDACTED
            else:
                out[ks] = _redact_payload(v)
        return redact_fields(out)
    if isinstance(obj, list | tuple):
        return [_redact_payload(i) for i in obj]
    return obj


def _bound_labels(labels: Mapping[str, Any] | None) -> dict[str, str]:
    """Keep only bounded-cardinality metric labels."""
    if not labels:
        return {}
    out: dict[str, str] = {}
    for k, v in labels.items():
        ks = str(k).lower()
        if ks in _ALLOWED_METRIC_LABELS:
            out[ks] = redact_text(str(v))[:64]
    return out


def format_otlp_span(
    *,
    trace_id: str,
    span_id: int | str,
    name: str,
    started_at_unix: float,
    duration_ms: float,
    attributes: Mapping[str, Any] | None = None,
    service_name: str = "agent-core",
) -> dict[str, Any]:
    """Format a span into an OpenTelemetry-compatible JSON record."""
    if (
        not trace_id
        or not name
        or not math.isfinite(started_at_unix)
        or not math.isfinite(duration_ms)
    ):
        raise ValueError("span identity and finite timestamps are required")
    if duration_ms < 0:
        raise ValueError("duration_ms must be non-negative")
    start_ns = int(started_at_unix * 1_000_000_000)
    end_ns = start_ns + int(duration_ms * 1_000_000)
    safe_attrs = _redact_payload(dict(attributes or {}))
    return {
        "resource": {"attributes": {"service.name": redact_text(service_name)[:128]}},
        "traceId": redact_text(str(trace_id))[:128],
        "spanId": str(span_id),
        "name": redact_text(str(name)),
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(end_ns),
        "attributes": safe_attrs,
    }


def format_otlp_metric(
    *,
    name: str,
    value: float,
    metric_type: str = "counter",
    labels: Mapping[str, Any] | None = None,
    timestamp_unix: float | None = None,
    service_name: str = "agent-core",
) -> dict[str, Any]:
    """Format a metric point into an OpenTelemetry-compatible JSON record."""
    ts = time.time() if timestamp_unix is None else timestamp_unix
    if not name or not math.isfinite(value) or not math.isfinite(ts):
        raise ValueError("metric name, value, and timestamp must be finite/non-empty")
    if metric_type not in {"counter", "gauge", "histogram", "updowncounter"}:
        raise ValueError("unsupported metric type")
    return {
        "resource": {"attributes": {"service.name": redact_text(service_name)[:128]}},
        "name": redact_text(str(name))[:128],
        "type": metric_type,
        "value": float(value),
        "labels": _bound_labels(labels),
        "timeUnixNano": str(int(ts * 1_000_000_000)),
    }


def format_audit_export(
    *,
    category: str,
    action: str,
    timestamp_unix: float | None = None,
    trace_id: str | None = None,
    attributes: Mapping[str, Any] | None = None,
    service_name: str = "agent-core",
) -> dict[str, Any]:
    """Format a structured audit event for external export with redaction."""
    ts = time.time() if timestamp_unix is None else timestamp_unix
    payload = _redact_payload(dict(attributes or {}))
    if not math.isfinite(ts):
        raise ValueError("audit timestamp must be finite")
    return {
        "service": redact_text(service_name)[:128],
        "category": redact_text(str(category))[:128],
        "action": redact_text(str(action))[:128],
        "trace_id": redact_text(str(trace_id))[:128] if trace_id else None,
        "timestamp_unix": ts,
        "attributes": payload,
    }


@runtime_checkable
class TelemetryExporter(Protocol):
    """Provider-independent exporter for OTel-compatible telemetry batches."""

    def export_spans(self, spans: list[dict[str, Any]], *, timeout_seconds: float) -> None: ...

    def export_metrics(self, metrics: list[dict[str, Any]], *, timeout_seconds: float) -> None: ...

    def export_events(self, events: list[dict[str, Any]], *, timeout_seconds: float) -> None: ...


class LocalCollectorSimulator:
    """Deterministic in-memory collector simulator for offline verification."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.spans: list[dict[str, Any]] = []
        self.metrics: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.fail_count: int = 0
        self.latency_seconds: float = 0.0
        self.attempts: int = 0

    def _maybe_fail_or_delay(self, timeout_seconds: float) -> None:
        self.attempts += 1
        if self.latency_seconds > timeout_seconds:
            raise TimeoutError("collector export timed out")
        if self.fail_count > 0:
            self.fail_count -= 1
            raise RuntimeError("simulated collector failure")

    def export_spans(self, spans: list[dict[str, Any]], *, timeout_seconds: float) -> None:
        with self._lock:
            self._maybe_fail_or_delay(timeout_seconds)
            self.spans.extend(spans)

    def export_metrics(self, metrics: list[dict[str, Any]], *, timeout_seconds: float) -> None:
        with self._lock:
            self._maybe_fail_or_delay(timeout_seconds)
            self.metrics.extend(metrics)

    def export_events(self, events: list[dict[str, Any]], *, timeout_seconds: float) -> None:
        with self._lock:
            self._maybe_fail_or_delay(timeout_seconds)
            self.events.extend(events)


@dataclass(slots=True)
class ExportStats:
    exported_spans: int = 0
    exported_metrics: int = 0
    exported_events: int = 0
    dropped_spans: int = 0
    dropped_metrics: int = 0
    dropped_events: int = 0
    failed_batches: int = 0
    retried_batches: int = 0
    last_error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "exported_spans": self.exported_spans,
            "exported_metrics": self.exported_metrics,
            "exported_events": self.exported_events,
            "dropped_spans": self.dropped_spans,
            "dropped_metrics": self.dropped_metrics,
            "dropped_events": self.dropped_events,
            "failed_batches": self.failed_batches,
            "retried_batches": self.retried_batches,
            "last_error": self.last_error,
        }


class ObservabilityExportPipeline:
    """Bounded, retrying, failure-isolated telemetry export pipeline."""

    def __init__(
        self,
        exporter: TelemetryExporter,
        *,
        max_buffer_size: int = 1000,
        max_retries: int = 2,
        timeout_seconds: float = 2.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        service_name: str = "agent-core",
    ) -> None:
        self._exporter = exporter
        self._max_buffer = max(1, int(max_buffer_size))
        self._max_retries = max(0, int(max_retries))
        self._timeout = max(0.01, float(timeout_seconds))
        self._sleep = sleep_fn
        self._service_name = service_name
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._export_gate = threading.Lock()
        self._wake = threading.Event()
        self._worker: threading.Thread | None = None
        self._metrics_provider: Callable[[], Mapping[str, Any]] | None = None
        self._metrics_interval = 15.0
        self._spans: deque[dict[str, Any]] = deque()
        self._metrics: deque[dict[str, Any]] = deque()
        self._events: deque[dict[str, Any]] = deque()
        self._stats = ExportStats()
        self._closed = False

    def enqueue_span(self, span: dict[str, Any]) -> bool:
        try:
            safe_span = _redact_payload(span)
        except Exception:
            with self._lock:
                self._stats.dropped_spans += 1
            return False
        with self._lock:
            if self._closed or len(self._spans) >= self._max_buffer:
                self._stats.dropped_spans += 1
                return False
            self._spans.append(safe_span)
            self._wake.set()
            return True

    def enqueue_metric(self, metric: dict[str, Any]) -> bool:
        try:
            safe_metric = _redact_payload(metric)
        except Exception:
            with self._lock:
                self._stats.dropped_metrics += 1
            return False
        with self._lock:
            if self._closed or len(self._metrics) >= self._max_buffer:
                self._stats.dropped_metrics += 1
                return False
            self._metrics.append(safe_metric)
            self._wake.set()
            return True

    def enqueue_event(self, event: dict[str, Any]) -> bool:
        try:
            safe_event = _redact_payload(event)
        except Exception:
            with self._lock:
                self._stats.dropped_events += 1
            return False
        with self._lock:
            if self._closed or len(self._events) >= self._max_buffer:
                self._stats.dropped_events += 1
                return False
            self._events.append(safe_event)
            self._wake.set()
            return True

    def _send_with_retry(
        self,
        fn: Callable[[list[dict[str, Any]]], None],
        batch: list[dict[str, Any]],
    ) -> bool:
        if not batch:
            return True
        attempt = 0
        while True:
            try:
                if not self._export_gate.acquire(blocking=False):
                    raise TimeoutError("a previous exporter call is still blocked")
                result: list[BaseException] = []

                def invoke(errors: list[BaseException] = result) -> None:
                    try:
                        fn(batch)
                    except BaseException as exc:
                        errors.append(exc)
                    finally:
                        self._export_gate.release()

                call = threading.Thread(
                    target=invoke,
                    name="agent-core-telemetry-export",
                    daemon=True,
                )
                call.start()
                call.join(self._timeout)
                if call.is_alive():
                    raise TimeoutError("telemetry exporter exceeded timeout")
                if result:
                    raise result[0]
                return True
            except Exception as exc:
                self._stats.last_error = redact_text(str(exc))[:200]
                if attempt >= self._max_retries:
                    self._stats.failed_batches += 1
                    return False
                attempt += 1
                self._stats.retried_batches += 1
                self._sleep(min(0.05 * (2 ** (attempt - 1)), 0.5))

    def _flush_once(self) -> ExportStats:
        """Flush buffered telemetry with strict failure isolation."""
        with self._lock:
            spans = list(self._spans)
            metrics = list(self._metrics)
            events = list(self._events)
            self._spans.clear()
            self._metrics.clear()
            self._events.clear()

        if spans:
            if self._send_with_retry(
                lambda b: self._exporter.export_spans(b, timeout_seconds=self._timeout), spans
            ):
                self._stats.exported_spans += len(spans)
            else:
                self._stats.dropped_spans += len(spans)

        if metrics:
            if self._send_with_retry(
                lambda b: self._exporter.export_metrics(b, timeout_seconds=self._timeout), metrics
            ):
                self._stats.exported_metrics += len(metrics)
            else:
                self._stats.dropped_metrics += len(metrics)

        if events:
            if self._send_with_retry(
                lambda b: self._exporter.export_events(b, timeout_seconds=self._timeout), events
            ):
                self._stats.exported_events += len(events)
            else:
                self._stats.dropped_events += len(events)

        return self.stats()

    def flush(self) -> ExportStats:
        """Serialize batch flushes so counters and exporter calls remain coherent."""
        with self._flush_lock:
            return self._flush_once()

    def start(
        self,
        *,
        interval_seconds: float = 0.5,
        metrics_provider: Callable[[], Mapping[str, Any]] | None = None,
        metrics_interval_seconds: float = 15.0,
    ) -> None:
        """Start background drain and optional bounded metrics snapshots."""
        if interval_seconds <= 0 or metrics_interval_seconds <= 0:
            raise ValueError("worker intervals must be positive")
        with self._lock:
            if self._closed or self._worker is not None:
                return
            self._metrics_provider = metrics_provider
            self._metrics_interval = metrics_interval_seconds
            self._worker = threading.Thread(
                target=self._run,
                args=(interval_seconds,),
                name="agent-core-observability-export",
                daemon=True,
            )
            self._worker.start()

    def _run(self, interval_seconds: float) -> None:
        next_metrics = time.monotonic() + self._metrics_interval
        while True:
            self._wake.wait(interval_seconds)
            self._wake.clear()
            with self._lock:
                closed = self._closed
                pending = bool(self._spans or self._metrics or self._events)
                provider = self._metrics_provider
            if provider is not None and time.monotonic() >= next_metrics:
                try:
                    self._enqueue_metric_snapshot(provider())
                except Exception:
                    with self._lock:
                        self._stats.dropped_metrics += 1
                next_metrics = time.monotonic() + self._metrics_interval
                pending = True
            if pending:
                # Background export is best effort; never crash an application worker.
                with suppress(Exception):
                    self.flush()
            if closed:
                return

    def _enqueue_metric_snapshot(self, snapshot: Mapping[str, Any]) -> None:
        timestamp = time.time()
        for metric_type, field_name in (("counter", "counters"), ("gauge", "gauges")):
            for point in snapshot.get(field_name, ()):
                self.enqueue_metric(
                    format_otlp_metric(
                        name=str(point["name"]),
                        value=float(point["value"]),
                        metric_type=metric_type,
                        labels=point.get("labels", {}),
                        timestamp_unix=timestamp,
                    )
                )
        for point in snapshot.get("histograms", ()):
            base = str(point["name"])
            labels = point.get("labels", {})
            self.enqueue_metric(
                format_otlp_metric(
                    name=f"{base}_count",
                    value=float(point["count"]),
                    metric_type="counter",
                    labels=labels,
                    timestamp_unix=timestamp,
                )
            )
            self.enqueue_metric(
                format_otlp_metric(
                    name=f"{base}_sum",
                    value=float(point["sum"]),
                    metric_type="counter",
                    labels=labels,
                    timestamp_unix=timestamp,
                )
            )

    def stats(self) -> ExportStats:
        with self._lock:
            return ExportStats(
                exported_spans=self._stats.exported_spans,
                exported_metrics=self._stats.exported_metrics,
                exported_events=self._stats.exported_events,
                dropped_spans=self._stats.dropped_spans,
                dropped_metrics=self._stats.dropped_metrics,
                dropped_events=self._stats.dropped_events,
                failed_batches=self._stats.failed_batches,
                retried_batches=self._stats.retried_batches,
                last_error=self._stats.last_error,
            )

    def shutdown(self) -> ExportStats:
        """Stop accepting items, drain what remains, and join worker within timeout."""
        with self._lock:
            already_closed = self._closed
            self._closed = True
            worker = self._worker
        if already_closed:
            return self.stats()
        self._wake.set()
        stats = self.flush()
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=self._timeout + 0.25)
        return stats


__all__ = [
    "ExportStats",
    "LocalCollectorSimulator",
    "ObservabilityExportPipeline",
    "TelemetryExporter",
    "format_audit_export",
    "format_otlp_metric",
    "format_otlp_span",
]
