"""In-process metrics (counters, gauges, histograms) with Prometheus exposition.

The registry is deliberately small and stdlib-only: it holds numeric series in
memory, grouped by metric name and a bounded set of labels, and renders them
either as JSON (:meth:`MetricsRegistry.snapshot`) or in the Prometheus text
exposition format (:meth:`MetricsRegistry.render_prometheus`).

What is *not* here: domain statistics (tasks by status, tool outcomes, token
usage, errors by code).  Those are derived from the database at scrape time by
:mod:`agent_core.observability.statistics`, so they survive a restart and can
never drift from the persisted state.  This registry holds only what the
database cannot know: HTTP request counts and latencies, rate-limit rejections
and process uptime.

Labels must come from bounded sets (method, route template, status, error
code).  Never label a series with an id, a path with parameters or free text.
"""

from __future__ import annotations

import math
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..clock import Clock, SystemClock, format_iso

#: Latency buckets in seconds (Prometheus defaults).
DEFAULT_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_NAME_RE = re.compile(r"[^a-zA-Z_:][^a-zA-Z0-9_:]*")
_LABEL_NAME_RE = re.compile(r"[^a-zA-Z_][^a-zA-Z0-9_]*")

LabelKey = tuple[tuple[str, str], ...]
SeriesKey = tuple[str, LabelKey]


def _label_key(labels: Mapping[str, object]) -> LabelKey:
    return tuple(sorted((str(name), str(value)) for name, value in labels.items()))


def _sanitize_name(name: str) -> str:
    return _NAME_RE.sub("_", name)


def _sanitize_label(name: str) -> str:
    return _LABEL_NAME_RE.sub("_", name)


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def format_number(value: float) -> str:
    """Render a float the way Prometheus expects (``3``, ``0.25``, ``+Inf``)."""
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return repr(float(value))


def render_samples(samples: Iterable[PrometheusSample]) -> str:
    """Render samples as Prometheus text, one ``# HELP``/``# TYPE`` per family."""
    lines: list[str] = []
    seen: set[str] = set()
    for sample in samples:
        family = _sanitize_name(sample.family or sample.name)
        if family not in seen:
            seen.add(family)
            if sample.help:
                lines.append(f"# HELP {family} {_escape_label_value(sample.help)}")
            lines.append(f"# TYPE {family} {sample.family_type}")
        labels = dict(sample.labels)
        if labels:
            rendered = ",".join(
                f'{_sanitize_label(str(key))}="{_escape_label_value(str(value))}"'
                for key, value in sorted(labels.items())
            )
            lines.append(
                f"{_sanitize_name(sample.name)}{{{rendered}}} {format_number(sample.value)}"
            )
        else:
            lines.append(f"{_sanitize_name(sample.name)} {format_number(sample.value)}")
    return "\n".join(lines) + ("\n" if lines else "")


@dataclass(frozen=True, slots=True)
class PrometheusSample:
    """One exported sample; ``family`` groups ``_bucket``/``_sum``/``_count``."""

    name: str
    value: float
    labels: Mapping[str, str] = field(default_factory=dict)
    family: str | None = None
    family_type: str = "gauge"  # counter | gauge | histogram | untyped
    help: str = ""


class Counter:
    """Monotonic counter."""

    __slots__ = ("_lock", "_value")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._value = 0.0

    def inc(self, amount: float = 1.0) -> None:
        if amount < 0:
            raise ValueError("a counter cannot decrease")
        with self._lock:
            self._value += amount

    @property
    def value(self) -> float:
        with self._lock:
            return self._value


class Gauge:
    """Value that can go up and down."""

    __slots__ = ("_lock", "_value")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._value = 0.0

    def set(self, value: float) -> None:
        with self._lock:
            self._value = float(value)

    @property
    def value(self) -> float:
        with self._lock:
            return self._value


class Histogram:
    """Cumulative histogram with fixed upper bounds (seconds by convention)."""

    __slots__ = ("_bounds", "_counts", "_lock", "_sum", "_total")

    def __init__(self, buckets: tuple[float, ...] = DEFAULT_BUCKETS) -> None:
        self._bounds = tuple(sorted(float(bound) for bound in buckets))
        self._counts = [0] * (len(self._bounds) + 1)  # last slot = +Inf
        self._sum = 0.0
        self._total = 0
        self._lock = threading.Lock()

    @property
    def bounds(self) -> tuple[float, ...]:
        return self._bounds

    def observe(self, value: float) -> None:
        amount = float(value)
        with self._lock:
            self._total += 1
            if math.isfinite(amount):
                self._sum += amount
            for index, bound in enumerate(self._bounds):
                if amount <= bound:
                    self._counts[index] += 1
            self._counts[-1] += 1  # +Inf bucket counts every observation

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counts = list(self._counts)
            total = self._total
            total_sum = self._sum
        buckets = {format_number(bound): counts[i] for i, bound in enumerate(self._bounds)}
        buckets["+Inf"] = counts[-1]
        return {"buckets": buckets, "sum": total_sum, "count": total}


class MetricsRegistry:
    """Thread-safe collection of in-process metric series."""

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock or SystemClock()
        self._monotonic = monotonic
        self._started_at = self._clock.now()
        self._started_monotonic = self._monotonic()
        self._lock = threading.Lock()
        self._counters: dict[SeriesKey, Counter] = {}
        self._gauges: dict[SeriesKey, Gauge] = {}
        self._histograms: dict[SeriesKey, Histogram] = {}

    # -- identity -----------------------------------------------------------
    @property
    def started_at(self) -> datetime:
        return self._started_at

    def uptime_seconds(self) -> float:
        return max(0.0, self._monotonic() - self._started_monotonic)

    # -- series access ------------------------------------------------------
    def counter(self, name: str, **labels: object) -> Counter:
        key = (name, _label_key(labels))
        with self._lock:
            series = self._counters.get(key)
            if series is None:
                series = self._counters[key] = Counter()
            return series

    def gauge(self, name: str, **labels: object) -> Gauge:
        key = (name, _label_key(labels))
        with self._lock:
            series = self._gauges.get(key)
            if series is None:
                series = self._gauges[key] = Gauge()
            return series

    def histogram(self, name: str, **labels: object) -> Histogram:
        key = (name, _label_key(labels))
        with self._lock:
            series = self._histograms.get(key)
            if series is None:
                series = self._histograms[key] = Histogram()
            return series

    def increment(self, name: str, amount: float = 1.0, **labels: object) -> None:
        self.counter(name, **labels).inc(amount)

    def set_gauge(self, name: str, value: float, **labels: object) -> None:
        self.gauge(name, **labels).set(value)

    def observe(self, name: str, value: float, **labels: object) -> None:
        self.histogram(name, **labels).observe(value)

    # -- export -------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        """All series as JSON-friendly data, sorted by name and labels."""
        with self._lock:
            counters = dict(self._counters)
            gauges = dict(self._gauges)
            histograms = dict(self._histograms)
        return {
            "started_at": format_iso(self._started_at),
            "uptime_seconds": round(self.uptime_seconds(), 3),
            "counters": [
                {"name": name, "labels": dict(labels), "value": series.value}
                for (name, labels), series in sorted(counters.items())
            ],
            "gauges": [
                {"name": name, "labels": dict(labels), "value": series.value}
                for (name, labels), series in sorted(gauges.items())
            ],
            "histograms": [
                {"name": name, "labels": dict(labels), **series.snapshot()}
                for (name, labels), series in sorted(histograms.items())
            ],
        }

    def prometheus_samples(self) -> list[PrometheusSample]:
        """The registry's series (plus process uptime) as Prometheus samples."""
        with self._lock:
            counters = dict(self._counters)
            gauges = dict(self._gauges)
            histograms = dict(self._histograms)
        samples: list[PrometheusSample] = [
            PrometheusSample(
                name="agent_core_process_start_time_seconds",
                value=self._started_at.timestamp(),
                family_type="gauge",
                help="Unix time the process metrics registry was created.",
            ),
            PrometheusSample(
                name="agent_core_process_uptime_seconds",
                value=self.uptime_seconds(),
                family_type="gauge",
                help="Seconds since the process metrics registry was created.",
            ),
        ]
        for (name, labels), counter_series in sorted(counters.items()):
            samples.append(
                PrometheusSample(
                    name=name,
                    value=counter_series.value,
                    labels=dict(labels),
                    family_type="counter",
                    help="In-process counter (resets when the process restarts).",
                )
            )
        for (name, labels), gauge_series in sorted(gauges.items()):
            samples.append(
                PrometheusSample(
                    name=name,
                    value=gauge_series.value,
                    labels=dict(labels),
                    family_type="gauge",
                    help="In-process gauge (resets when the process restarts).",
                )
            )
        for (name, labels), histogram_series in sorted(histograms.items()):
            samples.extend(
                histogram_samples(
                    name,
                    dict(labels),
                    histogram_series.snapshot(),
                    help_text="In-process histogram.",
                )
            )
        return samples

    def render_prometheus(self, extra: Iterable[PrometheusSample] = ()) -> str:
        return render_samples([*self.prometheus_samples(), *extra])


def histogram_samples(
    name: str,
    labels: Mapping[str, str],
    snapshot: Mapping[str, Any],
    *,
    help_text: str,
) -> list[PrometheusSample]:
    """Expand a histogram snapshot into ``_bucket`` / ``_sum`` / ``_count`` samples."""
    samples: list[PrometheusSample] = []
    buckets = snapshot.get("buckets", {})
    for bound, count in buckets.items():
        samples.append(
            PrometheusSample(
                name=f"{name}_bucket",
                value=float(count),
                labels={**labels, "le": str(bound)},
                family=name,
                family_type="histogram",
                help=help_text,
            )
        )
    samples.append(
        PrometheusSample(
            name=f"{name}_sum",
            value=float(snapshot.get("sum", 0.0)),
            labels=dict(labels),
            family=name,
            family_type="histogram",
            help=help_text,
        )
    )
    samples.append(
        PrometheusSample(
            name=f"{name}_count",
            value=float(snapshot.get("count", 0)),
            labels=dict(labels),
            family=name,
            family_type="histogram",
            help=help_text,
        )
    )
    return samples


__all__ = [
    "DEFAULT_BUCKETS",
    "PROMETHEUS_CONTENT_TYPE",
    "Counter",
    "Gauge",
    "Histogram",
    "MetricsRegistry",
    "PrometheusSample",
    "format_number",
    "histogram_samples",
    "render_samples",
]
