# Observability Export Port Report

## Reconciliation matrix

Inspection was performed before Mission 3 implementation. Fetched `origin/main` is `0467ea318c493819a016f52af8788a07d4b50cc6`. `gh pr list --state open` returned PR #14 only; it targets `main` and contains persistent token revocation. No open Reasoning Lifecycle or Distributed Transport PR exists. PR #14's previously recorded seven CI checks were successful; no new remote CI was run for these local modifications. The preserved Priority 2 source is the embedded checkout at `/tmp/p2-port/agent-core--main`, with the observability implementation from commit `213cf5e`.

| Component | Priority 2 source | Existing current architecture | Port/integration result |
|---|---|---|---|
| Telemetry export protocol | `observability/export.py` defines `TelemetryExporter` | No export interface | Added protocol and exported it from observability package |
| OTLP span/metric formats | source formatters | Existing `Tracer`, `Span`, `MetricsRegistry`, bounded Prometheus label conventions | Ported OTLP-compatible JSON records, finite-value checks, allowlisted/bounded labels, service/resource metadata |
| Audit formatter | source formatter | Persistent `EventBus`, centralized redaction | Ported structured audit record formatter; credentials, prompts, and personal-data fields are redacted |
| Buffer/backpressure | source has per-signal bounded deques | No exporter buffer | Added bounded queues and drop/loss counters; enqueue does not synchronously call exporter |
| Retry/timeout/failure isolation | source retry counts, timeout passed to exporter, drop counters | Event subscribers already isolate exceptions | Added retries, time-limited daemon invocation wrapper, serialized flush, exception-isolated worker; exporter calls still must respect timeout to avoid lingering daemon calls |
| Shutdown | source flushes before closing | Container closes workers/services | Pipeline shutdown stops accepts, flushes buffered signals, joins worker within bounded time |
| Local collector | source simulator | None | Ported as in-memory test utility only; not a deployed collector |
| Runtime integrations | source focused largely on standalone pipeline tests | Existing DB-backed EventBus, runtime Tracer, API metrics, redaction | Optional `telemetry_exporter` DI in `build_container`; EventBus events become audit exports, Tracer spans are enqueued, metric snapshots are periodically exported, API requests emit safe spans, 401/403 produce minimized audit events |
| External templates | Collector and Grafana templates | Absent | Added templates and safe YAML/JSON structural tests; no live service started |
| Existing functionality | Migration/API architecture from PR #14 and local earlier missions | Persistent revocation, distributed mission dispatch, reasoning branch work | No database migration or schema changes in Mission 3; existing systems preserved |

## Implementation files

- `agent_core/observability/export.py` — `TelemetryExporter`, `format_otlp_span`, `format_otlp_metric`, `format_audit_export`, `ExportStats`, `ObservabilityExportPipeline`, `LocalCollectorSimulator`.
- `agent_core/observability/__init__.py` — public exports.
- `agent_core/observability/tracing.py` — best-effort span callback; callback exceptions do not affect execution.
- `agent_core/api/server.py` — bounded route-template/status/method spans and minimized authentication/authorization denial events; trace listing is excluded from self-instrumentation to keep pagination repeatable.
- `agent_core/bootstrap.py` — optional exporter injection, EventBus/tracer subscriptions, metrics snapshot collection, pipeline shutdown before database close.
- `agent_core/events/contracts.py` — authentication failure and authorization denial event names.
- `deploy/observability/otel-collector-template.yaml` — OTLP gRPC/HTTP listener, batch processor, redaction processor, logging exporter.
- `deploy/observability/grafana-dashboard-template.json` — dashboard panels for mission transition/scheduler/dispatch/retry metrics.
- `requirements-dev.txt` — pinned PyYAML test-only dependency for real YAML parsing.
- `tests/unit/test_observability_export.py` — format/redaction/backpressure/retry/timeout/shutdown/malformed-input/template/runtime/auth-event coverage.
- `README.md` — report index.

## Runtime and configuration

Export is opt-in by construction: embedders pass a `TelemetryExporter` implementation to `build_container(..., telemetry_exporter=...)`. When supplied, the container starts a daemon drain worker; event and span callbacks enqueue sanitized items only. Metric snapshots are sampled every 15 seconds by default. `Container.close()` shuts down the export pipeline before closing shared database resources. With no exporter supplied, application behavior and in-process telemetry remain unchanged.

There are **no Agent Core exporter environment variables** in this port: no HTTP/gRPC exporter implementation or secret-bearing endpoint configuration was introduced. The embedder owns exporter configuration and credentials. The Collector template listens on `0.0.0.0:4317` (gRPC) and `0.0.0.0:4318` (HTTP); it currently exports to Collector's local logging exporter. Grafana template requires a Prometheus-compatible datasource to be configured by the deployment operator. These are templates, not active infrastructure.

## Security and data minimization

- Reuses `observability.redaction` (`redact_text`, `redact_fields`) rather than introducing a second credential scrubber.
- Prompt/model-input keys and selected personal data keys (`email`, phone, address, IP, names) are replaced before export; registered or recognizable credentials are redacted recursively.
- Audit payloads and metric labels are redacted; metric labels are allowlisted to fixed low-cardinality keys and values capped at 64 characters. Spans contain method, route template, status, and whatever source runtime attributes are passed; raw request bodies, URL paths, tokens, and prompt inputs are not added by API instrumentation.
- Invalid/cyclic telemetry is discarded and counted rather than allowed to break source operations. Exporter exceptions and callback errors are isolated.
- Residual limitation: unrecognized personal data embedded in arbitrary free-text fields cannot be reliably identified; exporters should receive minimized attributes at source.
- A Python exporter invocation that ignores the passed timeout cannot be forcibly terminated. The caller is bounded by a daemon worker timeout and the pipeline records failure/drop; the in-flight daemon thread may remain until exporter returns, and the export gate prevents unbounded concurrent stuck calls.

## Validation

- Focused observability, mission-observability, API, API-hardening, API-memory tests: **41 passed** in the final focused run before the last malformed-input addition; the final export module suite then passed **6 tests** including malformed cyclic payload handling.
- Full `.venv/bin/python -m pytest -q`: **exit code 0**, all test progress reached 100%; latest collect-only count: **2,902 tests**, with the repository's configured skipped integration tests.
- Template validation parses `otel-collector-template.yaml` with `yaml.safe_load` and checks receiver/protocol/pipeline structure; Grafana JSON is parsed with `json.loads`, schema/panel/template tags verified.
- Ruff on Mission 3 files (`export.py`, observability exports/tracing, bootstrap, API server, export tests): **passed** (`All checks passed!`). `git diff --check`: passed.
- Full `ruff check .`: **fails with 91 findings**, all reported in the still-unfinished Reasoning Lifecycle port (not the observability export files); examples include line-length/style findings in lifecycle code/tests and reasoning bridge.
- Full `mypy agent_core`: **fails with 13 errors across five Reasoning Lifecycle files** (`tool_feedback.py`, `lifecycle.py`, `multi_agent/reasoning_bridge.py`, `bootstrap.py` idempotency-store typing, and API reasoning helper annotations). No errors were reported in `observability/export.py`, `observability/tracing.py`, or `api/server.py`.
- CI: no new checks were run because these changes were not pushed. PR #14’s existing historical checks passed but do not validate these modifications.

## External infrastructure and delivery limitations

No Collector, Prometheus, or Grafana process was started or verified. LocalCollectorSimulator and the SQLite/local-runtime tests are not evidence of live export or production deployment. No network delivery, TLS/auth, collector outage in a real deployment, or cross-host durability was verified. There is no concrete network exporter adapter; an embedder must implement the protocol and configure endpoint credentials.

The fixed current branch `arena/b206179e-agent-core` already backs open PR #14. Opening a separate focused PR would require a different branch, which this session is not permitted to create/use; pushing this scope to the same branch would instead broaden PR #14. No commit, push, PR update, or merge was performed. PR #14 remains open and unmerged; therefore Mission 3 is locally implemented and tested, but its focused GitHub PR and CI validation remain outstanding.