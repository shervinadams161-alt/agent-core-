# Observability, evaluation and optimization

## Scope and privacy

`agent_observability` provides a `TelemetryStore` interface, SQLite-backed traces/events/metrics, explicit opt-in subsystem adapters, failure analytics, and deterministic evaluation/benchmark helpers. No dashboard or external telemetry service is included. The host authenticates users, authorizes project membership and derives `Scope(owner, project)` from trusted identity. All SQLite reads/writes and retention deletes are scoped by both fields. Wrappers bind telemetry to that scope and reject mismatched owner/principal/account/project arguments; if the host uses a different mapping, choose an appropriate authorized scope and explicit adapter boundary. These are application-level checks, not authentication or protection against direct file access.

SQLite stores SHA-256-pseudonymized owner/project identifiers, random trace/span IDs, fixed operation/kind/status codes, numeric metrics, timestamps and minimal classification metadata. Unsalted hashes can be reversed by guessing and are **not anonymization**; protect database, WAL, backups and exports with appropriate access controls/encryption. Do not put secrets into scope identifiers. Retention is configured with `SQLiteTelemetryStore(retention_days=30)` and enforced when the host schedules `purge_expired(scope)` (or calls `purge_before`). It is not automatically scheduled. Deletion removes SQL rows but is not secure erasure from pages, WAL, snapshots or backups; it can also remove long-running spans. Apply backup retention and key destruction policies as appropriate.

Telemetry storage does not accept arbitrary log messages or arbitrary attributes. Kinds, operations, status, failure class and event names are allowlisted; only bounded numeric attempt/retry attributes and fixed enum values are stored. Prompts, model responses, document content, tool inputs/outputs, request headers, credentials, exception messages and stack traces are not stored by these wrappers. `redact()` is a best-effort helper for other callers, **not** a guarantee that arbitrary strings are safe; the actual telemetry boundary is content minimization and allowlisting. Never use this store as a secret-management service. Existing subsystem audit/performance stores have their own privacy and retention policies and are not replaced.

`Tracer` makes store writes best effort: telemetry failures increment `tracer.dropped` and do not intentionally change the wrapped operation's result or swallow its exceptions. Loss is possible, including incomplete spans after crashes or retention. This is not a tamper-proof security audit trail; keep existing tool governance/audit and external security monitoring. Explicit scope mismatch errors are intentional and occur before delegation.

## Tracing and integration

```python
scope = Scope(authenticated_owner, authorized_project)
store = SQLiteTelemetryStore('telemetry.db', retention_days=30)
tracer = Tracer(store, scope, min_level='INFO')
with tracer.span('workflow', 'run'):
    with tracer.span('task', 'execute'):
        tracer.log('INFO', 'diagnostic', {'kind': 'task', 'operation': 'execute'})
spans = store.spans(scope)      # random trace/span IDs and parent IDs
metrics = store.metrics(scope)
```

Allowed kinds are task, agent, tool, workflow, memory, knowledge, model and provider. Operations/events are fixed codes; unsupported ones raise instead of storing user text. `contextvars` propagates parent/child relationships inside a Python context. The workflow executor and model-provider thread boundaries copy that context; child provider spans may finish after a timed-out parent. For another execution context, capture `tracer.current_context()` and use `with tracer.attach(context): ...`; attachment validates that the parent exists in the same scope. Never accept a trace context as proof of identity or authorization. Cross-scope nesting creates a separate trace. Propagation across arbitrary subprocesses, hosts, queues or external providers is not automatic, and this subsystem does not claim distributed tracing.

Integration is explicit and opt-in so existing APIs and security policy remain intact:

* `ObservedMemoryStore` and `ObservedMemoryRetriever` wrap memory reads/writes and retrieval.
* `ObservedToolEngine` wraps governed tool execution; it does not replace approvals, isolation or tool audit.
* `ObservedWorkflowEngine` wraps workflow lifecycle, while `ObservedTaskExecutor` wraps the executor to trace task and `agent:` calls. Install both to capture worker relationships.
* `ObservedKnowledgeIndex`, `ObservedKnowledgeRetriever`, `ObservedResearchStore`, `ObservedResearchOrchestrator`, and `ObservedRAGPipeline` wrap ingestion, retrieval, research and answer evaluation.
* `ObservedModelRouter` wraps routing; `ObservedProviderAdapter` wraps each provider adapter to capture actual provider spans. The existing model performance store remains separate.

Construct and wire the relevant wrappers in the host; unwrapped instances are **not automatically instrumented**. Adapter examples and tests exercise real existing package APIs. Wrapper interfaces expose the listed methods, not an unrestricted proxy for arbitrary plugin methods. Trace IDs are correlation identifiers only and convey no permission.

## Metrics, logs and diagnostics

Each finished span records `execution.count` and `execution.duration_ms`, labeled with allowlisted kind/operation/status. `summarize` reports completed-span success/failure rates and per-metric count/sum/mean/max; rates include pending/cancelled spans in the completed-span denominator, so choose an appropriate denominator for operational use. Nested spans can count the same high-level request more than once. A provider span also records `provider.latency_ms`. `ObservedTaskExecutor` records `queue.latency_ms` from the time the workflow submits a task to its worker starting; it excludes time spent waiting for dependencies or unscheduled workflow backlog. Task retry attempts, extra model attempts, and extra tool attempts contribute `execution.retries` in their respective wrappers; overlapping layers can count the same logical retry more than once.

`ObservedModelRouter` records reported successful input/output tokens by default. To collect per-provider-attempt reported tokens instead, use `ObservedProviderAdapter(..., capture_usage=True)` and `ObservedModelRouter(..., capture_usage=False)` to avoid double counting. Missing provider usage is not invented and is not emitted as zero; consult the existing model budget/performance records for reservations, failed calls and unknown usage. `process.peak_memory_bytes` is a process-wide high-water RSS sample from `resource.getrusage`, not per-task or instantaneous memory; it is omitted if unsupported. Numeric values have no arbitrary labels or payloads. Log levels DEBUG/INFO/WARNING/ERROR filter structured events; spans and metrics are not suppressed by the log level.

`classify_failure` maps fixed status codes and exception **types**, never exception messages, to coarse classes. `failure_analytics` groups error spans by kind/class, flags repeated groups, and gives generic actionable diagnostic suggestions. Its `root_cause` is always `unconfirmed`: aggregation is not causal analysis and cannot identify the actual root cause. Telemetry is not a substitute for authorized, privacy-reviewed incident investigation.

## Evaluation and benchmarking

`DeterministicEvaluator` provides six explicit rubrics: exact task-completion boolean, exact JSON output comparison, membership in an allowed tool set, required planning edges plus acyclicity, retrieval recall at k, and required collaboration-role coverage. Results report a score, pass flag and fixed reason. These narrow rubrics do not prove helpfulness, factuality, plan quality in general, or genuine collaboration. `Evaluator` is a pluggable interface for host-approved evaluators; do not send sensitive production examples to external evaluators without authorization.

`run_benchmark` runs deterministic fixtures and sorts results by case ID. The report fingerprints case IDs/categories/expected values, excluding observed values so candidates can be compared. `compare_baseline` detects missing cases, score decreases beyond a caller-specified tolerance and changed dataset fingerprints. Inputs, candidate callbacks and baselines are trusted local test artifacts; this is not a blind or tamper-proof benchmark. Only synthetic fixtures are checked in. Do not put personal information or secrets in dataset IDs, fixtures or reports.

Run `python benchmarks/evaluations.py`, `python benchmarks/observability.py 200`, and `python -m unittest discover -s tests -v`. The [performance report](observability-performance.md) records the measured unbatched/batched comparison and limitations. Timing varies and is not a CI gate. The suite covers propagation, metrics, scope isolation, redaction, retention, deterministic evaluation, regression detection, failure classification and end-to-end integrations across every existing subsystem.
