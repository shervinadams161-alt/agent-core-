# Management Core Roadmap (Phase 3)

This roadmap follows `docs/MANAGEMENT_CORE_AUDIT.md`. It closes the gaps found
there without rewriting the Phase 1/2 architecture. Each increment is one
logically grouped set of commits on the feature branch, with its own tests and
documentation update. Status values: `planned` → `in progress` → `done`.

Guiding rules for every increment:

* preserve the existing conventions (frozen dataclasses, repository Protocols,
  compare-and-set writes, dependency injection through `bootstrap.py`,
  stdlib-only runtime, append-only migrations);
* keep backward compatibility: existing endpoints, payloads and the 495
  baseline tests keep working unless a change is listed as a documented
  migration;
* no placeholder implementations — a feature is either implemented and tested
  or not claimed.

## Increment 1 — Task orchestration core (`done` — 2026-12-14)

Closes B and F from the audit.

| Item | Design |
|---|---|
| Priority | `TaskPriority` (`low`, `normal`, `high`, `urgent`) on `Task`; queue orders by priority, then schedule, then age |
| Scheduling | `not_before` timestamp; a task is runnable only when `not_before <= now` |
| Task dependencies | `depends_on` (task ids, may cross agents — the coordination primitive); a task is runnable only when every dependency has `succeeded`; unmet dependencies are reported explicitly, never silently ignored |
| Step dependencies | optional step `id` and `depends_on`; a step runs only after its dependencies succeeded; `{"$from": "<step id>", "path": "a.b[0]"}` argument references resolve against checkpointed upstream outputs |
| Checkpoints | new `task_steps` table: one row per plan step with status, attempt, approval, execution, output and error. Resume and retry continue from persisted step state; completed steps are never re-run |
| Timeouts | `timeout_seconds` per task (per attempt) and optional per-tool timeout; the deadline is checked before every step and bounds each tool call; expiry produces the existing `timed_out` state (or a retry when attempts remain) |
| Retry policy | `max_attempts` per task; retryable failures move the task to the new non-terminal `retry_scheduled` state with exponential backoff (`next_attempt_at`) instead of `failed`; non-retryable failures (permission denied, approval rejected, unknown tool, invalid plan, budget exceeded, unresolved reference) stay terminal |
| Attempt history | new `task_attempts` table: one row per execution attempt with status, timing, error and result |
| Queue | `TaskQueue`: runnable query, atomic claim, due-retry promotion, statistics |
| Worker | `TaskWorker`: in-process background scheduler (single process by design) that claims and executes runnable tasks; graceful start/stop; `python -m agent_core worker` |
| Crash recovery | tasks left `running` by a terminated process are recovered at worker start: attempt marked `interrupted`, then retried or failed |
| Reports | `ExecutionReport` gains `attempt`, `steps` and `next_attempt_at` |

Migration: v3 `task_scheduling_and_orchestration` (new task columns,
`task_attempts`, `task_steps`). Legacy tasks without step rows are backfilled
from their plan and recorded executions.

Tests: plan validation (ids, dependencies, references), dependency gating,
priority ordering, scheduling, timeout, retry and backoff, checkpoint resume,
crash recovery, queue claim under concurrency, multi-agent dependency chain.

### Delivered (what the code actually does)

* `TaskPriority`, `not_before`, task `depends_on`, `timeout_seconds`,
  `max_attempts`, `attempt` and `next_attempt_at` on `Task`; migration v3
  `task_scheduling_and_orchestration` adds the columns, `task_attempts` and
  `task_steps`, and backfills legacy rows (`normal`, no dependencies, one
  attempt).
* `tasks/plan.py`: step `id` / `depends_on` (earlier steps only, so the plan
  is acyclic by construction) and `{"$from": "<step id>", "path": "a.b[0]"}`
  argument references. References are resolved from checkpointed outputs
  immediately before the permission/approval gate, so the gate and the
  approval always see the resolved arguments.
* `tasks/steps.py` (`StepService`): one checkpoint row per plan step with
  compare-and-set writes. Resume and retry continue from persisted state; a
  `succeeded` step is never re-run. Tasks created before checkpoints existed
  are backfilled from `tool_calls` and their recorded executions.
* `tasks/service.py`: attempts (counter + history row commit together),
  `retry_scheduled` with exponential backoff (base and cap configurable),
  `release_retry` / operator `retry`, dependency and schedule checks on claim,
  and `recover_interrupted_tasks`.
* Retryable failures: `task_timeout`, `tool_timeout`, `internal_tool_error`,
  `runtime_error`, `interrupted`, `provider_rate_limited`, `provider_timeout`,
  `provider_unavailable`, plus any tool error that declares
  `details.retryable = true`. Everything else stays terminal. An attempt that
  invoked a sensitive tool spends its approval even when the tool failed, so a
  retry must be approved again.
* Timeouts: a task deadline bounds each tool call (and is checked before every
  step); a tool may declare its own `ToolSpec.timeout_seconds`; the registry
  also accepts a default. A call that outlives its deadline runs on a daemon
  thread whose late result is discarded — containment, not preemption.
* `tasks/queue.py` (`TaskQueue`): dispatch order (priority, schedule, age),
  runnable / blocked / due-retry queries and statistics over persisted rows.
* `runtime/worker.py` (`TaskWorker`): in-process loop; `python -m agent_core
  worker [--once] [--no-recover]`; the API can start/stop an embedded worker
  (operator key) or enable it with `AGENT_CORE_WORKER_ENABLED`.
* `ExecutionReport` and task history expose `attempt`, `steps` and
  `next_attempt_at`; new endpoints `GET /v1/tasks/{id}/steps`,
  `GET /v1/tasks/{id}/attempts`, `POST /v1/tasks/{id}/retry`,
  `POST /v1/tasks/recover` (operator, explicit confirmation), `GET /v1/queue`,
  `GET /v1/worker`, `POST /v1/worker/{start|stop}` (operator).
* Also fixed from the audit: duplicated `TERMINAL_TASK_STATUSES`,
  non-atomic task/transition/attempt writes (re-entrant transactions), agent
  status writes are now compare-and-set, tool-execution history is ordered by
  insertion when timestamps tie.

Deviations from the design above, recorded as limitations:

* crash recovery assumes a **single** executor: the dedicated CLI worker
  recovers on start; the worker embedded next to the API does not, because an
  API call may be executing a task at that moment. Multi-process workers need
  a lease/heartbeat (not implemented).
* a terminal task cannot be re-run; "retry" only releases a
  `retry_scheduled` task.
* the worker executes one task at a time; per-agent serialization and
  concurrent multi-agent execution are Increment 5.

## Increment 2 — Memory core and session expiry (`done` — 2026-12-14)

Closes D and the C expiration gap.

| Item | Design |
|---|---|
| Records | `MemoryRecord`: owner agent, optional session, scope (`agent`, `session`, `shared`), kind, optional key, content, structured `data`, tags, importance, confidence, source, status, version, `supersedes_id`, timestamps, `expires_at` |
| Storage | `MemoryStore` Protocol with two real backends: `SqliteMemoryStore` (durable) and `InMemoryMemoryStore` (tests/ephemeral) |
| Retrieval | lexical BM25 over content, key, tags and structured data, combined with importance, confidence and recency; deterministic ordering |
| Updates and conflicts | optimistic concurrency by `version`; key conflicts resolved by an explicit policy (`supersede`, `keep_existing`, `merge`) |
| Expiration and retention | per-record `expires_at`, kind defaults, `expire_due`, per-agent record cap with lowest-value eviction |
| Permissions | owning agent reads/writes its own records; `shared` records are readable by all agents and writable only by an operator; operators may delete any record; every access decision is explicit |
| Model integration | a model task retrieves permitted memories for its prompt; they are injected as a budgeted, clearly delimited section of the system instructions (never mixed into the transcript) and redacted like any other content |
| Agent integration | `memory.remember` and `memory.recall` tools, scoped to the executing agent/session, subject to the normal grant and approval gate |
| API | `/v1/memories` (create, search), `/v1/memories/{id}` (read, delete), `/v1/agents/{id}/memories` |
| Session expiry | `expires_at` and `last_activity_at` on sessions; `expire_due` closes expired sessions; expired sessions refuse new tasks |

Migration: v4 `memory_and_session_expiry` (`memories`, session columns).

Tests: store round-trip, ranking order, conflict policies, expiry, retention
eviction, permission matrix (own/shared/foreign/operator), model-context
injection and budget, memory tools, session expiry, restart persistence.

### Delivered (what the code actually does)

* `MemoryRecord` (frozen) with the fields above, `MemoryScope`,
  `MemoryStatus` and `memory_key_namespace`; `Session.expires_at`,
  `last_activity_at` and `is_expired`; `ids.memory_id()`. Migration v4
  `memory_and_session_expiry` adds `memories` (with `idx_memories_agent`,
  `idx_memories_session` and the partial unique index on active keys) and the
  two session columns; existing sessions never expire.
* `memory/store.py` (`MemoryStore` Protocol, `InMemoryMemoryStore`) and
  `persistence/memory_store.py` (`SqliteMemoryStore`); one contract suite runs
  against both backends.
* `memory/service.py` (`MemoryService`): bounded validation, the three
  conflict policies, optimistic concurrency by `version`, per-kind default
  lifetimes, lazy expiry plus `expire_due`, the per-agent retention cap and an
  event for every write and denial (metadata only, never content).
* `memory/permissions.py`: explicit, total access decisions — the owner reads
  and writes its own records (a `session` record only inside its session),
  `shared` records are readable by every agent and writable only by an
  operator, an operator may read, write, delete and create anything; search
  applies the read rule before scoring.
* `memory/retrieval.py`: BM25 over key, content, tags and flattened `data`
  (function words ignored) combined with importance, confidence and recency;
  deterministic ordering; a query with searchable terms returns only matches.
* `tools/memory.py`: `memory.remember` and `memory.recall`, registered on the
  container's registry (not in `make_default_registry()`), non-sensitive,
  acting as the executing agent in the executing session.
* Model integration in `ModelTaskRunner`: matching, permitted records are
  appended to the system instructions as a budgeted `<stored_memory>` section
  — never the transcript — with the delimiter neutralised in record content,
  the usual secret redaction, and a retrieval failure that never fails the
  task. `model.context_built` reports `memory_records` / `memory_tokens`.
* API: `POST` / `GET /v1/memories`, `GET` / `PATCH` / `DELETE
  /v1/memories/{memory_id}`, `GET /v1/agents/{agent_id}/memories`,
  `POST /v1/sessions/expire` (operator) and `ttl_seconds` / `expires_at` on
  `POST /v1/sessions`. A request acts as the agent named by `agent_id`, or as
  an operator when it presents the operator key.
* Session expiry: `SessionService.expire_due` closes overdue sessions (reason
  `expired`, event `session.expired`) in every worker cycle and on the
  operator endpoint; `TaskService.create` refuses an expired session (`409`,
  `session_expired`) and closes it; `last_activity_at` is recorded on
  creation, transitions and task creation.
* Configuration: `AGENT_CORE_MEMORY_MAX_RECORDS_PER_AGENT`,
  `AGENT_CORE_MEMORY_MAX_TOKENS`, `AGENT_CORE_MEMORY_RETRIEVAL_LIMIT`,
  `AGENT_CORE_SESSION_TTL_SECONDS`; `to_public_dict()` gains `memory` and
  `sessions`.
* Documentation: new `docs/MEMORY.md`; README, ARCHITECTURE, API, LIFECYCLE,
  SECURITY, CONFIGURATION, LIMITATIONS, DEVELOPMENT and TROUBLESHOOTING
  updated.

Deviations from the design above, recorded as limitations:

* memory is a standalone store (`MemoryStore`), not a `UnitOfWork`
  repository: it shares the SQLite connection and takes part in
  `db.transaction()`, but a memory write and a task write are separate
  transactions;
* the API adds `PATCH /v1/memories/{id}` (optimistic update) and
  `POST /v1/sessions/expire` beyond the endpoints listed in the design;
  a search with searchable terms returns only matching records;
* the retention cap counts an agent's non-shared records only; `shared`
  records are never evicted automatically, and eviction deletes rather than
  archives;
* an expiry cannot be cleared with `update` (delete and re-create the record,
  or write it again under its key);
* In the Increment 2 snapshot, retrieval was lexical-only and BM25 was
  computed in Python over the candidate set. The later Deep Integration work
  added `HybridMemoryRetriever` with deterministic local feature hashing; it
  is not a pretrained semantic model or vector database (see
  `docs/MEMORY_ARCHITECTURE.md` for current behavior).
* session expiry is lazy and absolute: no idle timeout, activity does not
  extend a deadline, and expiry does not cancel existing tasks;
* injected memory is delimited and labelled as data, which does not make a
  model immune to instructions hidden in record content; `shared` records are
  readable by every agent.

## Increment 3 — Tool and permission hardening (`done` — 2026-12-14)

Closes G and H.

| Item | Design |
|---|---|
| Risk classification | `RiskLevel` (`low`, `medium`, `high`, `critical`) on `ToolSpec`; approval is required for `sensitive` tools **or** risk ≥ `high`; approvals record the risk level |
| Enable/disable | registry-level enable state; disabled tools cannot be executed or newly granted and are reported as disabled in the API |
| Timeouts | `ToolSpec.timeout_seconds` enforced by the registry (best-effort: an overrunning call is abandoned and reported as `tool_timeout`, not killed — the approval gate, not the timeout, is the security boundary) |
| Output validation | tool outputs are validated against `output_schema` when declared |
| Extension interface | `ExtensionManifest` + `ToolExtension` Protocol + `ExtensionHost`: explicit allowlist, capability declaration (`filesystem`, `network`, `browser`, `terminal`, `external_service`, `memory`), every extension tool forced sensitive, activation audited. No dangerous tool is implemented |
| Audit trail | `GET /v1/audit` with category filter and cursor over the append-only event log; event repository gains type-set filtering and cursor |

Tests: risk matrix, disabled tools, timeout behaviour, output validation,
extension host allowlist and forced sensitivity, audit categories and cursor.

### Delivered (what the code actually does)

* `RiskLevel` (`low`, `medium`, `high`, `critical`) on `ToolSpec`;
  `ToolSpec.requires_approval` is true for `sensitive` tools **or** risk
  `high`/`critical`. `check_tool_permission` gates on it — the grant is still
  checked first and is never waived — and returns the level on the decision.
  `ApprovalService.request` copies it onto the approval and into
  `approval.requested`; migration v5 `approval_risk_level` adds
  `approvals.risk` (`NOT NULL DEFAULT 'high'`, so earlier approvals backfill
  to the conservative level). Built-ins: `mock.publish_report` `high`,
  `memory.remember` `medium`, everything else `low`.
* Enable state in `ToolRegistry` (`is_enabled`, `set_enabled`): a disabled
  tool stays registered and discoverable, but `execute` returns a
  `tool_disabled` failure before the tool body runs, `AgentService` refuses to
  grant it (`409 tool_disabled`, stored grants unchanged), `ModelTaskRunner`
  does not advertise it, and the API reports it (`GET /v1/tools`,
  `GET /v1/tools/{name}`, `GET /v1/agents/{id}/configuration`). The operator
  route `PATCH /v1/tools/{name}` goes through `ToolGovernanceService`, which
  emits `tool.enabled` / `tool.disabled` on every change.
* Output validation: `ToolRegistry.execute` validates every successful result
  against a declared `output_schema` (same JSON-Schema subset as inputs, with
  `type` lists supported) and turns a mismatch into `invalid_output` whose
  details carry the path, never the output. Tools without an
  `output_schema` are not checked. This found and fixed real schema drift in
  `mock.publish_report` and both memory tools.
* `ExtensionManifest`, `ToolExtension` Protocol and `ExtensionHost`:
  activation requires the extension name to be on
  `AGENT_CORE_EXTENSION_ALLOWLIST` and every declared capability to be in
  `AGENT_CORE_EXTENSION_CAPABILITIES` (both empty by default), tool names must
  be namespaced under the extension name, activation is all-or-nothing, and
  every tool is wrapped so it is forced `sensitive` with risk at least `high`.
  `extension.activated` / `extension.deactivated` are emitted. No extension
  is implemented.
* Audit: `AUDIT_CATEGORIES` (`permissions`, `approvals`, `tools`, `memory`,
  `sessions`, `tasks`); the event repository and `EventBus.list` gain
  `event_types`, `aggregate_type` and an exclusive `after_id` cursor;
  `GET /v1/audit` (operator key) filters by category, pages with
  `cursor` / `next_cursor` / `has_more`, and accepts `aggregate_type` /
  `aggregate_id`.
* Documentation: API, SECURITY, CONFIGURATION, ARCHITECTURE, LIMITATIONS,
  DEVELOPMENT, TROUBLESHOOTING, README and `.env.example` updated.

Deviations from the design above, recorded as limitations:

* the timeout item was already delivered in Increment 1 (registry-bounded
  execution, `tool_timeout`, late result discarded); Increment 3 adds no
  timeout code and relies on the existing `tests/unit/test_timeouts.py`;
* the enable state is process-local: it is not persisted and does not survive
  a restart; a tool disabled while a task is running that tool is not
  interrupted, and earlier grants are kept (they become effective again on
  re-enable);
* risk levels are declared by the tool author and never inferred from code;
  an extension's declared level is only raised, never trusted to be lower;
* the extension host is admission control, not a sandbox, and activation is a
  programmatic call — there is no HTTP endpoint for extensions;
* the audit endpoint is operator-only (event payloads can contain tool
  arguments, approval arguments and memory content) and its categories are a
  fixed mapping in code;
* output validation checks shape after the tool has run; it contains the
  result, it does not prevent side effects.

Test status after Increment 3 (executed in this session, offline): 996
passed, 19 skipped; `ruff format --check`, `ruff check` and `mypy` clean.
New suites: `test_tool_risk.py`, `test_tool_governance.py`,
`test_tool_output_validation.py`, `test_extensions.py`, `test_audit_api.py`,
`test_migration_v5.py`, and the extension settings in
`test_configuration.py`.

## Increment 4 — Observability, API hardening, configuration (`done` — 2026-12-14)

Closes I, J and K.

| Item | Design |
|---|---|
| Metrics | in-process counters/gauges/histograms with Prometheus text exposition plus persisted statistics (tasks by status, attempts, durations, tool outcomes, provider token usage, errors by code); `GET /v1/metrics`, `GET /v1/metrics/prometheus` |
| Diagnostics | `GET /v1/diagnostics`: version, schema version, uptime, storage, entity counts, stuck tasks, provider health, recent errors, configuration snapshot |
| Pagination | `limit`/`offset` with a stable order on every list endpoint; response keeps `count` for compatibility |
| Request identity | `X-Request-Id` accepted or generated, echoed on every response, used as the trace id for logs and events |
| Rate limiting | optional in-memory fixed-window limiter per client (`AGENT_CORE_API_RATE_LIMIT_PER_MINUTE`, off by default) |
| API contract | `GET /v1/openapi.json` generated from a declarative description; a contract test asserts that the route table and the specification are identical |
| Environment profiles | `AGENT_CORE_ENV` = `development` / `test` / `production`; production requires an API token and an operator key and never registers the implicit mock provider |
| Key validation | provider key format checked at startup (`sk-ant-…`, `AIza…`, `AQ.…`), with an explicit opt-out for proxies |
| Log redaction | credential-shaped values are redacted in log fields, not only sensitive key names |
| Agent status CAS | agent status writes become compare-and-set |

Tests: metrics aggregation, diagnostics content, pagination, request id,
rate limiting, OpenAPI/route parity, profile rules, key validation, log
redaction.

### Delivered (what the code actually does)

* `observability/metrics.py` (`MetricsRegistry`): counters, gauges and
  histograms with JSON (`snapshot`) and Prometheus text exposition
  (`render_prometheus`, `text/plain; version=0.0.4`). It holds only what the
  database cannot know: `agent_core_api_requests_total{method,route,status}`,
  `agent_core_api_request_duration_seconds`, `agent_core_api_rate_limited_total`,
  `agent_core_worker_cycles_total`,
  `agent_core_worker_cycle_outcomes_total{outcome}` and process start/uptime.
* `observability/statistics.py` (`PersistedStatistics`): domain figures
  aggregated from the database at scrape time — entities by status, task
  attempts, tool executions by tool and outcome, model requests and token
  usage, errors by source and code, events by type, duration histograms. Only
  aggregates leave the database.
* `GET /v1/metrics` (process + persisted JSON) and
  `GET /v1/metrics/prometheus`.
* `observability/diagnostics.py` + `GET /v1/diagnostics?stuck_after_seconds=`:
  `status` (`ok` / `degraded` / `failing`), version, schema version, uptime,
  storage, entity counts, stuck tasks, worker, provider health, tool registry,
  redacted recent errors and the public configuration **without** `db_path`.
* `api/pagination.py`: `limit` / `offset` with a common envelope
  (`count`, `limit`, `offset`, `has_more`) on every list endpoint; stable
  total ordering (`timestamp_order_sql` in the repositories, because stored
  ISO-8601 text does not always sort chronologically); newest-window paging
  for session messages and traces; the audit endpoint keeps `cursor` /
  `next_cursor` and additionally accepts `limit` / `offset`. Memory search
  keeps its own `1..100` (default 10) range.
* `observability/context.py`: `X-Request-Id` accepted (validated against
  `[A-Za-z0-9._:-]{1,128}`) or generated, bound to a context variable, echoed
  on every response, attached to every log record and used as the trace id
  unless `X-Trace-Id` is supplied. A malformed id is a `400` answered with a
  generated id.
* `observability/ratelimit.py`: optional fixed-window limiter per client
  (`AGENT_CORE_API_RATE_LIMIT_PER_MINUTE`, off by default) that runs before
  authentication and routing; `429 rate_limited`, `Retry-After`,
  `X-RateLimit-Limit/-Remaining/-Reset`; at most 10 000 tracked clients.
* `api/openapi.py`: declarative route table (`ROUTES`), `GET /v1/openapi.json`,
  and a contract test asserting the router and the table are identical, in
  order.
* `config.py`: `env` (`AGENT_CORE_ENV` = `development` / `test` /
  `production`), `api_rate_limit_per_minute`,
  `diagnostics_stuck_task_seconds`, `validate_profile()`,
  `to_public_dict(include_paths=…)`. `production` refuses to start without an
  API token and an operator key, refuses `DEBUG` logging and never registers
  the implicit mock provider (`bootstrap.py` passes
  `include_mock_default=not settings.is_production`).
* `providers/config.py`: a present Anthropic/Gemini key must match the
  provider's format (`^sk-ant-[A-Za-z0-9_-]{16,}$`, `^AIza…{30,}$`,
  `^AQ\.…{20,}$`) unless `AGENT_CORE_{ANTHROPIC,GEMINI}_SKIP_KEY_VALIDATION`
  opts out; the error never contains the key.
* `observability/redaction.py`: one redaction module for the logger, the model
  context builder and diagnostics — by field name and by credential-shaped
  value, plus exact-match replacement of the secrets registered at startup.
* Agent writes: status changes are compare-and-set; grants, budget, system
  prompt and model preference go through a column-scoped `update_config` that
  cannot overwrite a concurrent status change.

Deviations from the design above, recorded as limitations:

* the limiter is in-memory, per process and keyed by socket address
  (forwarding headers are not trusted); it is off by default;
* persisted statistics are `GROUP BY` scans at scrape time — no incremental
  counters, no cache;
* the OpenAPI document carries paths, methods, auth and summaries, not
  detailed request/response schemas;
* `production` is a startup profile, not a deployment (no TLS, secrets
  manager or per-user identity);
* key validation checks format only.

## Increment 5 — Agent lifecycle completion (`done` — 2026-12-14)

Closes A.

| Item | Design |
|---|---|
| Health | `GET /v1/agents/{id}/health`: status, task counts by state, recent failures, last activity, sessions, memory records, granted tools |
| Shutdown | operator-only `POST /v1/agents/{id}/shutdown`: cancels the agent's non-terminal tasks (with pending approvals and proposals), then suspends or archives the agent |
| Initialization | `POST /v1/agents/{id}/initialize`: validates grants against the registry and moves `registered → ready` |
| Coordination | delivered by cross-agent task dependencies and per-agent serialization in the queue (an agent runs one task at a time; different agents may run concurrently) |

Tests: health contents, shutdown cancels tasks/approvals, double shutdown,
initialize validation, concurrent multi-agent execution.

### Delivered (what the code actually does)

* `agents/lifecycle.py` (`AgentLifecycleService`), wired in `bootstrap.py`:
  * `initialize` — validates grants against the registry (unknown or disabled
    tool → error, nothing changes), reports the tool budget, warns about an
    unregistered preferred provider, emits `agent.initialized` and moves
    `registered → ready`;
  * `shutdown(mode=suspend|archive)` — emits `agent.shutdown_requested`,
    cancels every non-terminal task with its pending approvals (a task that
    became terminal meanwhile is left alone), suspends or archives, emits
    `agent.shutdown_completed`; idempotent (`already_shut_down`);
  * `health` — `ok` / `degraded` (`agent_failed`, `stuck_tasks:<n>`) /
    `inactive`, with task counts by status, stuck tasks, recent failures, last
    activity, sessions, memory count, granted/enabled/disabled tools and
    pending approvals;
  * `lifecycle(limit, offset)` — the lifecycle event stream.
* `agents/events.py`: `emit_agent_status_changed` / `emit_agent_degraded`;
  `events/contracts.py` gains eight lifecycle event types, the
  `agent_lifecycle_phase` map and the audit category `agent_lifecycle` (the
  duplicate `agents` category is gone; `agent.registered` stays in
  `permissions`).
* Endpoints: `GET /v1/agents/{id}/health`,
  `GET /v1/agents/{id}/lifecycle`, `POST /v1/agents/{id}/initialize`,
  `POST /v1/agents/{id}/shutdown` (operator key).
* Coordination: `AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS` (default 1) enforced
  inside the atomic claim (`TaskRepository.claim` /
  `reclaim_for_resume(..., max_running_per_agent=…)`), `AgentBusyError`
  (`agent_busy`, HTTP 409) for a claim that loses, `running_count(s)` and
  `status_counts`; `TaskQueue` reports `agent_busy` as a blocked reason and
  pages each list; `would_create_cycle` guards embedders that supply ids.
* `runtime/worker.py`: `concurrency` and `metrics` constructor arguments, a
  thread pool used only when more than one task is runnable, `_dispatch` that
  never raises (`DuplicateExecutionError` / `AgentBusyError` → `skipped`),
  cycle and outcome counters, and `status()` with `concurrency` /
  `agent_max_concurrent_tasks`.
* `tasks/service.py`: `recover_orphaned_agents()` releases agents left `busy`
  without a running task (run as part of task recovery).
* `agents/service.py`: `validate_tool_grants`, paged `list`, `update_config`.

Deviations from the design above, recorded as limitations:

* shutdown is cooperative — a running tool call is not preempted;
* the per-agent limit is global (no per-agent override, no fairness);
* worker threads share one process, one SQLite connection and one registry;
* orphan recovery still assumes a single executor.

Increments 4 and 5 landed in one commit: they share `config.py`,
`bootstrap.py`, the repositories, the queue, the API router and the
documentation, so a separate commit per increment would have left an
untested intermediate state. Each increment's own suites were run on their
own before the full suite.

Test status after Increment 5 (executed in this session, offline): 1334
passed, 19 skipped; `ruff format --check`, `ruff check` and `mypy` clean.
New suites in Increments 4–5: `test_redaction.py`, `test_metrics.py`,
`test_ratelimit.py`, `test_statistics.py`, `test_pagination.py`,
`test_openapi.py`, `test_api_hardening.py`,
`test_environment_profile.py`, `test_agent_lifecycle.py`,
`test_agent_concurrency.py`.

## Increment 6 — Documentation, verification, delivery (`done` — 2026-12-14)

* update `docs/ARCHITECTURE.md`, `docs/API.md`, `docs/LIFECYCLE.md`,
  `docs/SECURITY.md`, `docs/CONFIGURATION.md`, `docs/LIMITATIONS.md`,
  `docs/DEVELOPMENT.md`, `README.md` and add `docs/MEMORY.md`,
  `docs/TASKS.md`, `docs/TOOLS.md`, `docs/OBSERVABILITY.md`;
* run format, lint, type check and the full suite; record the real results;
* open the pull request from this branch.

### Status (verified 2026-12-14)

`done` covers the documentation and the local verification, both finished at
this commit. The CI run for this commit necessarily follows it; its result is
reported on the pull request, not here.

* **Documentation — complete.** All 18 documents in `docs/` and `README.md`
  were checked against the code. `docs/TOOLS.md` is written: tool contract,
  gate order, registry and enable state, failure codes, argument-schema
  subset, built-ins, memory tools, grants, governance and extension
  admission. Corrections made while checking: `API.md` (the four session
  transition routes were written in a brace form the route table does not
  contain; they are spelled out), `CONFIGURATION.md`
  (`AGENT_CORE_REAL_GEMINI_TESTS` and `AGENT_CORE_REAL_GEMINI_MODEL` are
  marked as read by the tests only),
  `.env.example` (the `AGENT_CORE_GEMINI_API_KEY` alias was missing),
  `DEVELOPMENT.md` (suite list, provider variables), `MEMORY.md` (search
  paging), `ARCHITECTURE.md` (tool reference; an illustrative dev-adapter
  route that does not exist was removed), `TROUBLESHOOTING.md`
  (diagnostics), `SECURITY.md` (review findings) and `LIMITATIONS.md`
  (migration atomicity — corrected in the remediation: migrations are atomic
  per version).
* **Consistency is enforced by tests.** `tests/unit/test_docs_consistency.py`
  (65 tests) fails when a document names an endpoint, an environment
  variable, a default or a state transition that the code does not have, and
  when an internal link breaks. `tests/unit/test_authorization.py` (154
  tests) pins the thirteen operator-only routes, the bearer requirement on every
  other route and the disabled state when no operator key is configured.
* **Verification (local, offline, Python 3.11.2).** `ruff format --check`
  (149 files) and `ruff check` clean; `mypy` clean (83 source files); full
  suite 1553 passed, 19 skipped, 0 failed. By group: unit 1544 passed;
  integration 9 passed, 19 skipped; migrations v3–v5 16 passed and
  persistence 8 passed; API contract (OpenAPI, API, hardening, pagination,
  authorization) 280 passed; agent lifecycle, concurrency, worker and
  scheduling 149 passed. The lifecycle, concurrency and worker suites were
  repeated five times without a failure.
* **Security review — done.** Recorded in `docs/SECURITY.md`
  ("Security review (2026-12-14)"): authentication and operator
  authorization, secret redaction, rate limiting, tool approval enforcement,
  shutdown and cancellation, extension admission, SQLite persistence and
  migrations, production configuration. The remaining gaps are listed there
  and in `docs/LIMITATIONS.md`.
* **Live providers — not verified.** No provider credential exists in this
  environment, so no real Gemini or Anthropic request was executed. The 19
  skips are the opt-in live-provider tests (18 real Gemini, 1 live
  Anthropic); provider HTTP is exercised with fake transports and the
  offline mock provider. Running them with real keys remains a verification
  requirement before any release that depends on those providers.
* **Delivery.** Pull request #2, base `main`, not merged.

## Explicitly deferred (documented limitations, not claimed)

* multi-process or distributed workers and queues;
* embedding/vector retrieval and summarization-based memory compression
  (retrieval is lexical);
* TLS termination, per-user identity, external secret managers;
* real browser, filesystem, terminal and external-service tools — only the
  extension interface and its enforcement are delivered;
* encrypted storage at rest.
