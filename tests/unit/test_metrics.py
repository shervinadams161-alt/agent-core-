"""In-process metrics registry and Prometheus exposition."""

from __future__ import annotations

import math
import threading

import pytest

from agent_core.clock import ManualClock
from agent_core.observability.metrics import (
    DEFAULT_BUCKETS,
    Counter,
    Gauge,
    Histogram,
    MetricsRegistry,
    PrometheusSample,
    format_number,
    histogram_samples,
    render_samples,
)


class TestPrimitives:
    def test_counter_only_increases(self) -> None:
        counter = Counter()
        counter.inc()
        counter.inc(2.5)
        assert counter.value == 3.5
        with pytest.raises(ValueError):
            counter.inc(-1)

    def test_gauge_goes_up_and_down(self) -> None:
        gauge = Gauge()
        gauge.set(4)
        gauge.set(-1.5)
        assert gauge.value == -1.5

    def test_histogram_buckets_are_cumulative_and_include_inf(self) -> None:
        histogram = Histogram(buckets=(0.1, 1.0))
        for value in (0.05, 0.5, 0.5, 5.0):
            histogram.observe(value)
        snapshot = histogram.snapshot()
        assert snapshot["buckets"] == {"0.1": 1, "1": 3, "+Inf": 4}
        assert snapshot["count"] == 4
        assert snapshot["sum"] == pytest.approx(6.05)

    def test_histogram_ignores_non_finite_values_in_the_sum(self) -> None:
        histogram = Histogram(buckets=(1.0,))
        histogram.observe(math.inf)
        histogram.observe(0.5)
        snapshot = histogram.snapshot()
        assert snapshot["count"] == 2
        assert snapshot["sum"] == pytest.approx(0.5)
        assert snapshot["buckets"]["+Inf"] == 2

    def test_default_buckets_are_sorted(self) -> None:
        assert list(DEFAULT_BUCKETS) == sorted(DEFAULT_BUCKETS)


class TestRegistry:
    def test_series_are_keyed_by_name_and_labels(self) -> None:
        registry = MetricsRegistry()
        registry.increment("requests_total", method="GET")
        registry.increment("requests_total", method="GET")
        registry.increment("requests_total", method="POST")
        snapshot = registry.snapshot()
        assert snapshot["counters"] == [
            {"name": "requests_total", "labels": {"method": "GET"}, "value": 2.0},
            {"name": "requests_total", "labels": {"method": "POST"}, "value": 1.0},
        ]

    def test_label_order_does_not_create_a_second_series(self) -> None:
        registry = MetricsRegistry()
        registry.increment("x_total", a="1", b="2")
        registry.increment("x_total", b="2", a="1")
        assert len(registry.snapshot()["counters"]) == 1

    def test_same_accessor_returns_the_same_series(self) -> None:
        registry = MetricsRegistry()
        assert registry.counter("x_total", a="1") is registry.counter("x_total", a="1")
        assert registry.gauge("g", a="1") is registry.gauge("g", a="1")
        assert registry.histogram("h", a="1") is registry.histogram("h", a="1")

    def test_snapshot_includes_gauges_and_histograms(self) -> None:
        registry = MetricsRegistry()
        registry.set_gauge("queue_depth", 7)
        registry.observe("latency_seconds", 0.02)
        snapshot = registry.snapshot()
        assert snapshot["gauges"] == [{"name": "queue_depth", "labels": {}, "value": 7.0}]
        assert snapshot["histograms"][0]["name"] == "latency_seconds"
        assert snapshot["histograms"][0]["count"] == 1

    def test_uptime_uses_the_monotonic_clock_and_never_goes_negative(self) -> None:
        now = [100.0]
        registry = MetricsRegistry(monotonic=lambda: now[0])
        now[0] = 104.5
        assert registry.uptime_seconds() == pytest.approx(4.5)
        now[0] = 99.0  # a clock that steps backwards must not yield negative uptime
        assert registry.uptime_seconds() == 0.0

    def test_started_at_comes_from_the_injected_clock(self) -> None:
        clock = ManualClock()
        registry = MetricsRegistry(clock=clock)
        assert registry.started_at == clock.now()

    def test_concurrent_increments_are_not_lost(self) -> None:
        registry = MetricsRegistry()

        def worker() -> None:
            for _ in range(1000):
                registry.increment("x_total", a="1")

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert registry.snapshot()["counters"][0]["value"] == 8000.0


class TestPrometheusRendering:
    def test_format_number(self) -> None:
        assert format_number(3.0) == "3"
        assert format_number(0.25) == "0.25"
        assert format_number(math.inf) == "+Inf"
        assert format_number(-math.inf) == "-Inf"
        assert format_number(math.nan) == "NaN"

    def test_one_help_and_type_per_family(self) -> None:
        text = render_samples(
            [
                PrometheusSample("x_total", 1, {"a": "1"}, family_type="counter", help="X."),
                PrometheusSample("x_total", 2, {"a": "2"}, family_type="counter", help="X."),
            ]
        )
        assert text.count("# HELP x_total") == 1
        assert text.count("# TYPE x_total counter") == 1
        assert 'x_total{a="1"} 1' in text
        assert 'x_total{a="2"} 2' in text
        assert text.endswith("\n")

    def test_label_values_are_escaped(self) -> None:
        text = render_samples(
            [PrometheusSample("x", 1, {"route": '/v1/a"b\\c\nd'}, family_type="gauge")]
        )
        assert 'route="/v1/a\\"b\\\\c\\nd"' in text
        assert text.count("\n") == 2  # the escaped newline is not a real one

    def test_names_are_sanitised(self) -> None:
        text = render_samples([PrometheusSample("bad-name.total", 1, {"a-b": "c"})])
        assert 'bad_name_total{a_b="c"} 1' in text

    def test_histogram_expansion(self) -> None:
        samples = histogram_samples(
            "latency_seconds",
            {"route": "/v1/agents"},
            {"buckets": {"0.1": 1, "1": 3, "+Inf": 4}, "sum": 2.5, "count": 4},
            help_text="Latency.",
        )
        names = [sample.name for sample in samples]
        assert names == [
            "latency_seconds_bucket",
            "latency_seconds_bucket",
            "latency_seconds_bucket",
            "latency_seconds_sum",
            "latency_seconds_count",
        ]
        assert all(sample.family == "latency_seconds" for sample in samples)
        assert samples[2].labels["le"] == "+Inf"

    def test_registry_render_includes_uptime_and_extra_samples(self) -> None:
        registry = MetricsRegistry()
        registry.increment("agent_core_api_requests_total", route="/v1/health", status="200")
        text = registry.render_prometheus(
            [PrometheusSample("agent_core_tasks", 3, {"status": "queued"}, family_type="gauge")]
        )
        assert "agent_core_process_uptime_seconds" in text
        assert 'agent_core_api_requests_total{route="/v1/health",status="200"} 1' in text
        assert 'agent_core_tasks{status="queued"} 3' in text

    def test_empty_registry_renders_only_process_metrics(self) -> None:
        text = MetricsRegistry().render_prometheus()
        assert "agent_core_process_start_time_seconds" in text
        assert "agent_core_process_uptime_seconds" in text
