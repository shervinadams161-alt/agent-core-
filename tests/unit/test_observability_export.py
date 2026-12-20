from __future__ import annotations

import json
from pathlib import Path

import yaml

from agent_core.observability.export import (
    LocalCollectorSimulator,
    ObservabilityExportPipeline,
    format_audit_export,
    format_otlp_metric,
    format_otlp_span,
)


def test_observability_export_pipeline_redaction_retries_and_isolation() -> None:
    collector = LocalCollectorSimulator()
    pipeline = ObservabilityExportPipeline(
        collector,
        max_buffer_size=2,
        max_retries=2,
        timeout_seconds=0.5,
        sleep_fn=lambda _s: None,
    )

    span = format_otlp_span(
        trace_id="tr_123",
        span_id=1,
        name="mission.step",
        started_at_unix=1700000000.0,
        duration_ms=42.5,
        attributes={
            "authorization": "Bearer super-secret-token-value-123456",
            "prompt": "do not export this prompt",
            "mission_id": "m_1",
        },
    )
    assert span["attributes"]["authorization"] == "[redacted]"
    assert span["attributes"]["prompt"] == "[redacted]"
    assert span["traceId"] == "tr_123"

    metric = format_otlp_metric(
        name="agent_core_mission_transitions_total",
        value=1,
        labels={"status": "completed", "mission_id": "high-cardinality-drop-me"},
    )
    assert metric["labels"] == {"status": "completed"}

    event = format_audit_export(
        category="reasoning",
        action="session.completed",
        trace_id="tr_123",
        attributes={"api_key": "sk-ant-1234567890abcdef123456"},
    )
    assert event["attributes"]["api_key"] == "[redacted]"

    # Buffer capacity = 2 -> 3rd span dropped (backpressure)
    assert pipeline.enqueue_span(span) is True
    assert pipeline.enqueue_span(span) is True
    assert pipeline.enqueue_span(span) is False
    assert pipeline.enqueue_metric(metric) is True
    assert pipeline.enqueue_event(event) is True

    # Retry once on transient failure, then succeed
    collector.fail_count = 1
    stats = pipeline.flush()
    assert stats.exported_spans == 2
    assert stats.dropped_spans == 1
    assert stats.exported_metrics == 1
    assert stats.exported_events == 1
    assert stats.retried_batches >= 1

    # Strict failure isolation on timeout
    collector.latency_seconds = 5.0
    assert pipeline.enqueue_span(span) is True
    stats = pipeline.shutdown()
    assert stats.failed_batches >= 1
    assert stats.dropped_spans == 2
    # Closed after shutdown
    assert pipeline.enqueue_span(span) is False


def test_observability_templates_structurally_valid() -> None:
    root = Path(__file__).resolve().parents[2]
    otel_yaml = (root / "deploy" / "observability" / "otel-collector-template.yaml").read_text()
    collector = yaml.safe_load(otel_yaml)
    assert set(collector) == {"receivers", "processors", "exporters", "service"}
    assert collector["receivers"]["otlp"]["protocols"] == {
        "http": {"endpoint": "0.0.0.0:4318"},
        "grpc": {"endpoint": "0.0.0.0:4317"},
    }
    assert collector["service"]["pipelines"]["traces"]["exporters"] == ["logging"]

    grafana_path = root / "deploy" / "observability" / "grafana-dashboard-template.json"
    grafana_raw = grafana_path.read_text()
    dashboard = json.loads(grafana_raw)
    assert dashboard["schemaVersion"] >= 30
    assert len(dashboard["panels"]) >= 4
    assert "template-not-live" in dashboard["tags"]


def test_bootstrap_exports_events_and_spans_without_blocking_core(tmp_path: Path) -> None:
    import time

    from agent_core.bootstrap import build_container
    from agent_core.config import Settings
    from agent_core.events.contracts import Event
    from agent_core.observability.tracing import Span

    collector = LocalCollectorSimulator()
    container = build_container(
        Settings(db_path=tmp_path / "observability.db"),
        telemetry_exporter=collector,
    )
    try:
        stored = container.events.emit(
            Event(
                event_type="authentication.denied",
                aggregate_type="api_request",
                aggregate_id="req-safe",
                payload={
                    "prompt": "private prompt text",
                    "api_key": "sk-ant-1234567890abcdef123456",
                },
            )
        )
        assert stored.id is not None
        container.tracer.record(
            Span(
                trace_id="trace-safe",
                span_id=1,
                name="agent.execute",
                started_at=time.time(),
                duration_ms=3.0,
                attributes={"email": "person@example.test", "prompt": "secret input"},
            )
        )
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not (collector.events and collector.spans):
            time.sleep(0.01)
        assert collector.events and collector.spans
        assert collector.events[0]["attributes"]["api_key"] == "[redacted]"
        assert collector.events[0]["attributes"]["prompt"] == "[redacted]"
        assert collector.spans[0]["attributes"]["email"] == "[redacted]"
        assert collector.spans[0]["attributes"]["prompt"] == "[redacted]"
    finally:
        container.close()


def test_collector_failure_does_not_escape_bootstrap_event_path(tmp_path: Path) -> None:
    from agent_core.bootstrap import build_container
    from agent_core.config import Settings
    from agent_core.events.contracts import Event

    collector = LocalCollectorSimulator()
    collector.fail_count = 100
    container = build_container(
        Settings(db_path=tmp_path / "failing-collector.db"),
        telemetry_exporter=collector,
    )
    try:
        stored = container.events.emit(
            Event(
                event_type="worker.failed",
                aggregate_type="worker",
                aggregate_id="worker-safe",
                payload={"error": "temporary collector outage"},
            )
        )
        assert stored.id is not None
    finally:
        container.close()


def test_api_auth_denial_emits_minimized_audit_event(tmp_path: Path) -> None:
    from agent_core.api.router import Request
    from agent_core.api.server import ApiServer
    from agent_core.bootstrap import build_container
    from agent_core.config import Settings
    from agent_core.events.contracts import EventType

    container = build_container(
        Settings(db_path=tmp_path / "auth-export.db", api_token="safe-api-token"),
    )
    try:
        response = ApiServer(container).handle(Request(method="GET", path="/v1/config", headers={}))
        assert response.status == 401
        events = container.events.list(event_type=EventType.AUTHENTICATION_FAILED)
        assert len(events) == 1
        assert events[0]["payload"] == {
            "method": "GET",
            "route": "/v1/config",
            "status": 401,
        }
    finally:
        container.close()


def test_malformed_telemetry_is_counted_and_dropped() -> None:
    collector = LocalCollectorSimulator()
    pipeline = ObservabilityExportPipeline(collector, max_retries=0)
    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    assert pipeline.enqueue_event(cyclic) is False
    assert pipeline.stats().dropped_events == 1
    pipeline.shutdown()
