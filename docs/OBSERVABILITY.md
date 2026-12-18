# Observability

What the runtime emits, where to read it, and what each signal does **not**
tell you. Everything here is stdlib-only: JSON logs, an in-process metrics
registry, aggregates computed from the SQLite database at scrape time, an
in-memory tracer and the append-only event log.

| Signal | Where | Survives a restart? |
|---|---|---|
| Logs | stdout, one JSON object per line | no (ship them) |
| Request identity | `X-Request-Id` response header; `fields.request_id` in logs; `trace_id` on events | events yes |
| Process metrics | `GET /v1/metrics` → `process`; `GET /v1/metrics/prometheus` | no |
| Persisted statistics | `GET /v1/metrics` → `persisted`; `GET /v1/metrics/prometheus` | yes (derived from rows) |
| Diagnostics | `GET /v1/diagnostics` | mixed |
| Traces | `GET /v1/traces` | no (bounded in memory) |
| Events / audit | `GET /v1/events`, `GET /v1/audit` (operator) | yes |
| Agent lifecycle | `GET /v1/agents/{id}/health`, `GET /v1/agents/{id}/lifecycle` | yes (events) |

All endpoints need the bearer token; `GET /v1/audit` additionally needs the
operator key. See [`API.md`](API.md) for the exact response shapes.

## Request identity

Every request gets an id before anything else happens:

1. `X-Request-Id` is accepted when it matches `[A-Za-z0-9._:-]{1,128}`;
   otherwise a fresh `req_` + 16 characters is generated.
2. The id is bound to a `contextvars` variable for the duration of the
   request, so the logger attaches it to every record without any handler
   passing it along, and two threads never see each other's id.
3. It is echoed on **every** response, including errors.
4. It becomes the trace id of the events the request produces, unless the
   caller supplies `X-Trace-Id`.

A malformed supplied id is refused with `400 validation_error`; the response
carries a freshly generated id and never echoes the rejected value. The
charset and length limit exist so a caller cannot forge log lines or smuggle
control characters into a header.

To follow one request: take `X-Request-Id` from the response, grep the logs for
`"request_id": "req_…"`, and look for events with the same `trace_id`
(`GET /v1/events?aggregate_id=…` or the audit trail).

## Logs

One JSON object per line on stdout:

```json
{"ts": "2026-12-14T12:00:00.123456Z", "level": "INFO", "logger": "agent_core",
 "message": "api.request", "fields": {"method": "POST", "path": "/v1/tasks",
 "status": 201, "request_id": "req_4f0c9a1b2d3e4f50"}}
```

Levels are `DEBUG`, `INFO`, `WARNING`, `ERROR` (`AGENT_CORE_LOG_LEVEL`). The
runtime never logs prompt text, response text, memory content, tool arguments
or credentials; it logs ids, counts, statuses, durations and error codes.

### Redaction

`observability/redaction.py` is the single source of truth, used by the logger,
the model context builder and the diagnostics endpoint. Two independent layers
apply together:

* **by field name** — a field whose name (lower-cased, punctuation collapsed)
  ends in `api_key`, `token`, `secret`, `password`, `passwd`, `passphrase`,
  `credential(s)`, `authorization`, `cookie`, `private_key`, `operator_key`,
  `approval_token`, `client_secret`, `encryption_key`, `access_key` or
  `session_key` is replaced as a whole. `max_output_tokens` and `token_count`
  are kept, and so is a bare `key` (memory records have one).
* **by value** — a string that looks like a credential is replaced wherever it
  appears, in the message as well as in the fields: `sk-ant-…`, `sk-…`,
  `gh[pousr]_…`, `xox[baprs]-…`, `AKIA…`, `AIza…`, `AQ.…`, `Bearer …`,
  `Basic …`, a URL carrying a password, a `?token=` / `&api_key=` query
  parameter — and every secret registered at startup (the API token, the
  operator key, the provider keys; values shorter than 6 characters are not
  registered because they would redact ordinary text).

Redaction is defence in depth, not a guarantee: never put credentials in
prompts, memory records or tool arguments.

## Metrics

Two sources, exposed together.

### In-process registry (`observability/metrics.py`)

Counters, gauges and histograms held in memory. It contains only what the
database cannot know, and resets when the process restarts.

| Series | Type | Labels |
|---|---|---|
| `agent_core_api_requests_total` | counter | `method`, `route`, `status` |
| `agent_core_api_request_duration_seconds` | histogram | `method`, `route` |
| `agent_core_api_rate_limited_total` | counter | — |
| `agent_core_worker_cycles_total` | counter | — |
| `agent_core_worker_cycle_outcomes_total` | counter | `outcome` |
| `agent_core_process_start_time_seconds` | gauge | — |
| `agent_core_process_uptime_seconds` | gauge | — |

`route` is the matched route **template** (`/v1/tasks/{task_id}`), so the
cardinality is bounded by the number of routes. When no handler ran it is
`unmatched` (404), `method_not_allowed` (405), `bad_request` (a malformed
request id) or `rate_limited` (429). A request that matched a route but failed
authentication or hit a domain error is still counted under its template with
its real status.

### Durable mission path (`observability/mission_metrics.py`)

Recorded on the registry above, so they reach `GET /v1/metrics/prometheus`. Every label
value comes from a fixed set; a value outside its set is recorded as `other`, so an
identifier can never become a label.

| Series | Type | Labels (bounded) |
|---|---|---|
| `agent_core_mission_transitions_total` | counter | `to` (mission status) |
| `agent_core_mission_steps_total` | counter | `outcome` |
| `agent_core_mission_requests_total` | counter | `kind` |
| `agent_core_mission_request_transitions_total` | counter | `kind`, `to` |
| `agent_core_mission_retries_total` | counter | `reason` (for example `lease_lapsed`, `worker_failed`) |
| `agent_core_mission_conflicts_total` | counter | `reason` (for example `stale_version`, `correlation_reused`, `capacity`) |
| `agent_core_mission_dispatch_total` | counter | `outcome` |
| `agent_core_mission_events_total` | counter | `event` |
| `agent_core_scheduler_events_total` | counter | `event` (the scheduler's own counters) |

`agent_core_scheduler_events_total` is mirrored from the same counters that
`GET /v1/mission-scheduler` reports, so the two surfaces cannot disagree.

Mission, step, agent, request, correlation, token and trace identifiers are never
label values. Transition series are recorded after the database commit, so a retried
or refused write is not counted twice.

**Naming exception.** Newer series use the `agent_core_` prefix. The legacy
`multi_agent_*` series below keep their original names, because renaming them would
break existing dashboards. They are not renamed in this release.

### Legacy coordination series (`multi_agent/supervisor.py`)

Recorded by the legacy `coordinate` path, not the durable mission path. Unprefixed.

| Series | Type |
|---|---|
| `multi_agent_coordinations_total` | counter |
| `multi_agent_coordination_seconds` | histogram |
| `multi_agent_consensus_seconds` | histogram |
| `multi_agent_delegations_total`, `multi_agent_decisions_total`, `multi_agent_review_total`, `multi_agent_clarifications_total`, `multi_agent_handoffs_total`, `multi_agent_resumes_total` | counter |
| `multi_agent_approval_holds_total`, `multi_agent_budget_exhausted_total`, `multi_agent_evidence_conflicts_total`, `multi_agent_partial_decisions_total`, `multi_agent_unknown_outcomes_total` | counter |

### Mission report (`GET /v1/missions/report`)

Operator-only, read-only. It is built from existing tables (`coordination_missions`,
`mission_requests`, `worker_health`), the live scheduler queue, and the budget ledger's
own report for spend. It stores nothing new. See `docs/API.md`.

Token and cost attribution uses the budget ledger, which is the source of truth. A
model call is charged to the scopes named in its request metadata (`mission_id`,
`supervisor_id`, `role`, `agent_id`, `task_id`). Selection-stage calls now carry these
keys, so their spend is charged to the mission and supervisor that caused it.

### Persisted statistics (`observability/statistics.py`)

Domain figures are aggregated from the database at scrape time, so they survive
a restart and can never drift from the persisted state.

| Series | Type | Labels |
|---|---|---|
| `agent_core_agents`, `agent_core_sessions`, `agent_core_tasks`, `agent_core_approvals`, `agent_core_memories` | gauge | `status` |
| `agent_core_task_attempts_total` | counter | `status` |
| `agent_core_tool_executions_total` | counter | `tool`, `outcome` (`ok` / `error` / `denied`) |
| `agent_core_model_requests_total` | counter | `provider`, `model`, `status` |
| `agent_core_model_tokens_total` | counter | `provider`, `model`, `kind` (`input` / `output`) |
| `agent_core_errors_total` | counter | `source` (`tasks` / `tools` / `models`), `code` |
| `agent_core_events_total` | counter | `type` |
| `agent_core_task_attempt_duration_seconds` | histogram | — |
| `agent_core_tool_execution_duration_seconds` | histogram | `tool` |
| `agent_core_model_request_duration_seconds` | histogram | `provider`, `model` |

Only aggregates leave the database: no task input, tool argument, memory
content, prompt or credential is read into a metric. The queries are `GROUP BY`
scans, so the cost grows with the number of rows — there is no incremental
counter and no cache. Scrape at a human pace, not every second.

### Reading them

* `GET /v1/metrics` → `{"process": {...}, "persisted": {...}}` as JSON.
  `process` has `started_at`, `uptime_seconds`, `counters`, `gauges` and
  `histograms`.
* `GET /v1/metrics/prometheus` → the same series in the Prometheus text
  exposition format (`text/plain; version=0.0.4`), with `# HELP` and `# TYPE`
  lines.

Label rules: labels come from bounded sets only. Never add an id, a path with
parameters or free text to a series — the registry is in memory and a
high-cardinality label is a memory leak.

## Diagnostics

`GET /v1/diagnostics` answers "is this instance healthy, and what is it doing
right now?" in one call:

* `status` — `ok`, `degraded` (a task is stuck, or a provider that is not
  disabled is unavailable) or `failing` (the database cannot be read);
* `process` (uptime), `database` (reachable, schema version, file size, journal
  mode);
* `entities` (counts by status) and `totals` (row counts);
* `tasks.by_status` and `tasks.stuck` — a running task whose last update is
  older than `stuck_after_seconds` (default
  `AGENT_CORE_DIAGNOSTICS_STUCK_TASK_SECONDS`, overridable per call with
  `?stuck_after_seconds=`);
* `worker` (running, concurrency, cycles, last report, totals), `providers`
  (health), `budget` (configured limits and the provider budget ledger
  snapshot: tokens/cost used and reserved, remaining, unknown-cost requests,
  uncertain reservations), `tools` (registered / enabled / disabled names);
* `recent_errors` per source, redacted like logs;
* `configuration` — the public configuration snapshot, **without** `db_path`.

Diagnostics is a snapshot, not a stream, and it is not a substitute for the
metrics when you need history.

## Rate limiting

Off by default. With `AGENT_CORE_API_RATE_LIMIT_PER_MINUTE=N` every request —
authenticated or not — counts against a fixed one-minute window per client
address, and the response carries `X-RateLimit-Limit`, `X-RateLimit-Remaining`
and `X-RateLimit-Reset`. A request over the limit gets `429 rate_limited` with
`Retry-After` and is not authenticated, routed or handled.

The limiter runs **before** routing, so a rejected request costs almost
nothing. Its counters live in this process: they are lost on restart, not
shared between processes, and a client is identified by its socket peer
address only — forwarding headers are not trusted, so every client behind one
proxy shares a window. At most 10 000 clients are tracked; the least recently
seen windows are dropped first. Use an external limiter at the edge for
anything stronger.

## Traces

`Tracer` keeps timed spans in a bounded in-memory deque (trace id, span id,
name, start, duration, attributes). `GET /v1/traces` returns the newest window:
`offset` counts back from the newest span and the page keeps the newest `limit`
spans, oldest → newest inside the page. Spans are lost on restart and are not
exported anywhere.

## Events and audit

Every state change is appended to the event log with its aggregate, payload,
trace id and timestamp. `GET /v1/events` pages the raw log; `GET /v1/audit`
(operator key) filters it by category — `permissions`, `approvals`, `tools`,
`memory`, `sessions`, `agent_lifecycle`, `tasks`, `budget`, `planning` — and
pages with a cursor that stays valid while new events arrive.

Event payloads can contain tool arguments, approval arguments and memory
content. They are stored as emitted: the audit view filters and pages, it does
not redact. That is why it is operator-only.

## Agent lifecycle signals

* `GET /v1/agents/{id}/health` — `ok` / `degraded` / `inactive` with `reasons`
  (`agent_failed`, `stuck_tasks:<n>`), task counts by status, recent failures,
  last activity, sessions, memory count, granted/enabled/disabled tools and
  pending approvals.
* `GET /v1/agents/{id}/lifecycle` — the agent's lifecycle events in order
  (`created`, `initialized`, `ready`, `degraded`, `failed`,
  `shutdown_requested`, `suspended`, `archived`, `shutdown_completed`).
* A task that fails while the agent is running emits `agent.degraded` with the
  task id and error code.

## Runbook

| Question | Start here |
|---|---|
| Is the instance healthy? | `GET /v1/diagnostics` → `status`, `database`, `tasks.stuck` |
| Why did this request fail? | `X-Request-Id` from the response → logs → events with that `trace_id` |
| What is failing most? | `agent_core_errors_total{source,code}`, `agent_core_task_attempts_total{status}` |
| Which tool is slow or denied? | `agent_core_tool_executions_total{tool,outcome}`, `agent_core_tool_execution_duration_seconds` |
| Is the API being throttled? | `agent_core_api_rate_limited_total`, `X-RateLimit-*` headers |
| Is an agent stuck? | `GET /v1/agents/{id}/health` → `tasks.stuck`, `reasons` |
| Is the worker doing its job? | `GET /v1/worker` → `cycles`, `last_report`, `totals.skipped`; `agent_core_worker_cycle_outcomes_total` |
| What happened, in order? | `GET /v1/audit?aggregate_type=task&aggregate_id=tsk_…` (operator) |

## Limitations

* No OpenTelemetry, no push gateway, no log shipping: logs go to stdout and
  metrics are pulled.
* In-process counters and traces reset on restart; persisted statistics do not.
* Rate limiting is per process and per address.
* Persisted statistics are full scans; there is no cache or incremental
  counter.
* Diagnostics exposes configuration without secrets and without `db_path`, but
  it is still an operator surface — serve it only behind the bearer token.

See [`LIMITATIONS.md`](LIMITATIONS.md) for the full list.
