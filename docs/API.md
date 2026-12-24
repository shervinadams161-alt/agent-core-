# HTTP API reference (`/v1`)

Base URL: `http://127.0.0.1:8430` (configurable via `AGENT_CORE_API_HOST` /
`AGENT_CORE_API_PORT`). All bodies are JSON. The endpoint inventory is also
served at `GET /v1/docs`.

## Authentication

| Surface | Requirement |
|---|---|
| `GET /`, `GET /ui/agent-core-control-panel-fa.html`, `GET /v1/health`, `GET /v1/version` | public (no token) |
| everything else | `Authorization: Bearer <AGENT_CORE_API_TOKEN>` when a token is configured |
| `PUT /v1/agents/{id}/permissions`, `PUT /v1/agents/{id}/model-config`, `POST /v1/agents/{id}/shutdown`, `POST /v1/sessions/expire`, `POST /v1/tasks/recover`, `POST /v1/worker/start`, `POST /v1/worker/stop`, `POST /v1/approvals/{id}/decision`, `POST /v1/approvals/{id}/revoke`, `PATCH /v1/tools/{name}`, `GET /v1/audit`, `POST /v1/tokens`, `POST /v1/tokens/revoke`, `GET /v1/tokens/revocations`, `POST /v1/supervisor/coordinate`, `GET /v1/supervisor/roster`, `POST /v1/budget/reset` | **also** `X-Operator-Key: <AGENT_CORE_OPERATOR_KEY>`; disabled (401) when the operator key is unset |

If no token is configured the server refuses to bind any non-loopback address
(`ConfigError`). Tokens are compared in constant time and never logged or
returned (config output exposes only `*_configured` booleans).

## Conventions

### Errors

```json
{"error": {"code": "invalid_transition", "message": "invalid task transition: created -> succeeded",
           "details": {"entity": "task", "from": "created", "to": "succeeded", "allowed": ["queued", "cancelled"]}}}
```

| HTTP | `code` | When |
|---|---|---|
| 400 | `validation_error` | malformed JSON, wrong types, missing/invalid fields |
| 401 | `unauthorized` | missing/invalid bearer token, missing/invalid operator key |
| 403 | `permission_denied` | agent not granted the tool |
| 404 | `not_found`, `tool_not_found`, `approval_not_found` | unknown entity or route |
| 405 | `method_not_allowed` | wrong verb for an existing path |
| 409 | `conflict`, `invalid_transition`, `duplicate_execution`, `agent_busy`, `approval_required`, `approval_rejected`, `approval_expired`, `no_compatible_provider`, `unsupported_capability`, `dependencies_unsatisfied`, `task_not_runnable`, `tool_disabled` | state conflicts; concurrent decision/transition races surface as `409 conflict`; routing errors; a task whose dependencies have not succeeded or whose schedule/backoff is in the future; a grant that names a disabled tool; `agent_busy` when the agent already runs `agent_max_concurrent_tasks` tasks |
| 413 | `body_too_large` | body exceeds `AGENT_CORE_MAX_BODY_BYTES` (256 KiB default) |
| 429 | `rate_limited` | more than `AGENT_CORE_API_RATE_LIMIT_PER_MINUTE` requests from this client in the current window (`details.limit_per_minute`, `details.retry_after_seconds`; `Retry-After` header) |
| 500 | `internal_error` | unexpected; details logged server-side only, never returned |
| 502 | `tool_execution_failed` | reserved for tool runtime errors surfaced as exceptions |
| 503 | `*` | `/v1/health` when a check is failing |

`ValidationError` details include `path`/`field`/`reason` so clients can fix
the request without guessing. Task-level failures are **not** HTTP errors:
`POST /v1/tasks/{id}/execute` returns 200 with `task.status = "failed"` and
`task.error = {code, message}`. Judge task success on `task.status`.

### Pagination

Every list endpoint accepts `limit` and `offset` and answers with the same
envelope:

```json
{"<items>": [...], "count": 2, "limit": 100, "offset": 0, "has_more": false}
```

* `limit` — integer, clamped to `1..1000` (default `100`). Memory search uses
  `1..100` (default `10`).
* `offset` — non-negative integer (default `0`). A negative offset, or a
  `limit`/`offset` that is not an integer, is `400 validation_error`.
* `count` is the number of items **on this page**; `has_more` says whether a
  further page exists.
* Ordering is stable and total (every query ends in a unique key), so two pages
  of unchanged data never overlap or skip. Offset paging is not a snapshot:
  rows inserted before the offset shift the page. `GET /v1/audit`
  additionally accepts the exclusive `cursor`, which is stable under
  concurrent inserts.
* **Newest-window lists.** `GET /v1/sessions/{id}/messages` and
  `GET /v1/traces` return the window that *ends* at the newest item: `offset`
  counts back from the newest item and the page keeps the newest `limit` rows
  (ordered oldest → newest inside the page). Page one is therefore always the
  most recent `limit` items, and `has_more` means older items exist.

### Request identity and rate limiting

* `X-Request-Id` — accepted from the caller when it matches
  `[A-Za-z0-9._:-]{1,128}`, otherwise generated (`req_` + 16 characters). The
  id is echoed on **every** response, attached to every log record emitted
  while the request is handled, and used as the trace id of the events the
  request produces unless `X-Trace-Id` is supplied. A malformed supplied id is
  refused with `400 validation_error` and answered with a freshly generated id
  (the rejected value is never echoed).
* `X-Trace-Id` — optional; overrides the request id as the trace id for the
  events and spans of that request.
* Rate limiting is **off by default**. With
  `AGENT_CORE_API_RATE_LIMIT_PER_MINUTE=N` (`N > 0`) every request — including
  unauthenticated ones — counts against a fixed one-minute window per client
  address. Responses carry `X-RateLimit-Limit`, `X-RateLimit-Remaining` and
  `X-RateLimit-Reset` (seconds); a request over the limit receives
  `429 rate_limited` with `Retry-After` and is not authenticated, routed or
  handled. The counters are in-memory and per process, and forwarding headers
  are not trusted: use an external limiter at the edge for anything stronger.

### Health

`GET /v1/health` (public) → `200` when every check is ok/degraded, `503` if
any check is failing:

```json
{"status": "ok", "version": "0.1.0", "api": "v1",
 "checks": [{"name": "database", "status": "ok", "detail": "0 agent(s)"},
            {"name": "tool_registry", "status": "ok", "detail": "5 tool(s) registered"},
            {"name": "model_providers", "status": "ok", "detail": "1/1 provider(s) available"}]}
```

`GET /v1/version` → `{"name": "self-agent-core", "version": "0.1.0", "api": "v1"}`.
`GET /v1/docs` → endpoint inventory (with a link to `/v1/openapi.json`).
`GET /v1/config` → effective config with secrets reduced to presence flags;
includes `env` (the environment profile), `api` (rate limit per minute,
request-id header), `diagnostics` (stuck-task threshold), `coordination`
(tasks an agent may run at once), `model` (defaults, fallbacks, timeout,
retries, streaming, max output tokens), `context` (max tokens, truncation
strategy), `tasks` (retry backoff base/cap), `worker` (enabled, poll interval,
batch size, concurrency), `memory` (retention cap, token budget, retrieval
limit), `sessions` (default TTL), `budget` (token/cost ceilings, unknown-pricing
policy) and `extensions` (allowlist, allowed capabilities) blocks.

### Error taxonomy additions (Phase 2)

| Code | HTTP | Meaning |
|---|---|---|
| `no_compatible_provider` | 409 | no registered/available/capable provider/model for the request |
| `unsupported_capability` | 409 | a model exists but lacks a required capability |
| `provider_not_found` | 404 | provider name not registered |
| `context_overflow` | 400 | prompt/history exceeded the context budget |
| `provider_*` subclasses (authentication/rate limit/timeout/unavailable/invalid request/invalid response/stream interrupted) | 502 | normalized provider failures (`classification` in details) |
| `validation_error` | 400 | bad request body/plan/model-task input |
| `budget_exceeded` | 429 | provider budget ledger ceiling (token or cost) reached, or unknown pricing with `AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING=true`; task error code, never retried |

## Observability

See [`OBSERVABILITY.md`](OBSERVABILITY.md) for what each signal means and how
to use it.

### `GET /v1/openapi.json`

The OpenAPI 3.1 document generated from the declarative route table
(`agent_core/api/openapi.py`) — the same table the router is built from, so
the document and the served routes cannot drift. The two non-inventoried
routes are `GET /` (landing page) and `GET /v1/docs` (the inventory itself).

### `GET /ui/agent-core-control-panel-fa.html`

The static Control Panel UI prototype (`ui/agent-core-control-panel-fa.html`
at the repository root), served same-origin by the API server like the
landing page. The file contains no data and no credentials; every data
endpoint it calls still requires the bearer token (and `X-Operator-Key` on
operator routes), and no CORS headers are added. See
[`CONTROL_PANEL.md`](CONTROL_PANEL.md) for how to open it, which controls are
wired to the live API, and which remain preview-only.

### `GET /v1/metrics`

→ `200 {"process": {...}, "persisted": {...}}`.

* `process` — the in-process registry: `agent_core_api_requests_total{method,
  route, status}`, the `agent_core_api_request_duration_seconds` histogram,
  `agent_core_api_rate_limited_total`, `agent_core_worker_cycles_total`,
  `agent_core_worker_cycle_outcomes_total{outcome}` and process uptime.
  `route` is the matched route **template** (`/v1/tasks/{task_id}`), never a
  path with identifiers; `unmatched`, `method_not_allowed`, `bad_request` and
  `rate_limited` are used when no handler ran.
* `persisted` — aggregates computed from the database at scrape time: entities
  by status, task attempts by outcome, tool executions by tool and outcome,
  model requests and token usage by provider/model, errors by source and code,
  events by type, plus duration histograms.

### `GET /v1/metrics/prometheus`

The same series in the Prometheus text exposition format
(`Content-Type: text/plain; version=0.0.4`): `agent_core_agents`,
`agent_core_sessions`, `agent_core_tasks`, `agent_core_approvals`,
`agent_core_memories` (gauges by `status`),
`agent_core_task_attempts_total{status}`,
`agent_core_tool_executions_total{tool,outcome}`,
`agent_core_model_requests_total{provider,model,status}`,
`agent_core_model_tokens_total{provider,model,kind}`,
`agent_core_errors_total{source,code}`, `agent_core_events_total{type}` and the
`agent_core_{task_attempt,tool_execution,model_request}_duration_seconds`
histograms. Labels always come from bounded sets — never ids or free text.

### `GET /v1/diagnostics?stuck_after_seconds=…`

→ `200`:

```json
{"status": "ok",
 "version": "0.1.0", "api": "v1", "checked_at": "2026-…Z",
 "process": {"started_at": "…Z", "uptime_seconds": 123.4},
 "database": {"reachable": true, "schema_version": 5, "size_bytes": 217088, "journal_mode": "wal"},
 "entities": {"agents": {"ready": 1, ...}, "sessions": {...}, "tasks": {...},
              "approvals": {...}, "memories": {...}},
 "totals": {"agents": 1, "sessions": 1, "tasks": 1, "memories": 0, "approvals": 0,
            "messages": 0, "task_attempts": 1, "task_steps": 1, "tool_executions": 1,
            "model_invocations": 0, "events": 23},
 "tasks": {"by_status": {...}, "stuck_after_seconds": 900, "stuck": []},
 "worker": {"running": false, "concurrency": 1, "agent_max_concurrent_tasks": 1, ...},
 "providers": [{"provider": "mock", "status": "unknown", "available": true, ...}],
 "budget": {"limits": {"max_tokens": 100000, "max_cost_usd": 10.0, "fail_on_unknown_pricing": false},
            "used_tokens": 0, "reserved_tokens": 0, "used_cost_usd": 0.0, "reserved_cost_usd": 0.0,
            "remaining_tokens": 100000, "remaining_cost_usd": 10.0, "unknown_cost_requests": 0,
            "estimated_cost_usd": 0.0, "reported_actual_cost_usd": 0.0, "uncertain_requests": 0,
            "active_reservations": 0},
 "tools": {"registered": 7, "enabled": 7, "disabled": []},
 "recent_errors": {"tasks": [], "tools": [], "models": []},
 "configuration": {"env": "development", "api": {"rate_limit_per_minute": 0}, ...}}
```

* `status` is `failing` when the database cannot be read, `degraded` when a
  task is stuck or a provider that is not disabled is unavailable, `ok`
  otherwise.
* `stuck_after_seconds` (a positive integer; default
  `AGENT_CORE_DIAGNOSTICS_STUCK_TASK_SECONDS`) overrides the stuck-task
  threshold for this call. A non-integer or a value below 1 → `400`.
* A stuck task (always `running`) is reported with its id, agent, title, timestamps and idle time.
* `budget` is the provider budget ledger state and configured limits; `null`
  when the database is unreachable.
* `recent_errors` are redacted like log records. `configuration` is the public
  configuration snapshot **without** `db_path`.

## Agents

### Scoped knowledge and evidence-backed research

Knowledge belongs to an agent and a project (default `default`). Agent ownership and the
`knowledge:read` or `knowledge:write` token scope are enforced independently of the project
filter. A scoped agent token has no trusted project-membership claim, so it may access only the
`default` project; a non-default project requires the trusted static operator bearer and returns
`403 permission_denied` with `details.reason = project_not_authorized` for a scoped token.
Document writes are idempotent by source and content; repeated identical ingestion does not
create a new version. Source text is returned by document/chunk/search APIs, but audit events
contain identifiers and metadata only.

| Method and endpoint | Purpose |
|---|---|
| `POST /v1/agents/{agent_id}/knowledge/documents` | Ingest `content` or `content_base64` with `source_id`, `format`, optional `project`, `source_uri`, and `metadata`; returns `201`. |
| `GET /v1/agents/{agent_id}/knowledge/documents/{document_id}` | Read a document; optional `project` and `version`. |
| `GET /v1/agents/{agent_id}/knowledge/search` | Search with required `q`, optional `mode`, `project`, `metadata`, `source_id`, `document_id`, `versions`, `version`, `limit`, and `candidate_limit`. |
| `POST /v1/agents/{agent_id}/knowledge/research` | Create a research plan from `objective` and `questions`; returns `201`. |
| `GET /v1/agents/{agent_id}/knowledge/research/{plan_id}` | Read a plan, questions, evidence, and claims. |
| `GET /v1/agents/{agent_id}/knowledge/research/{plan_id}/evidence-plan` | Return prioritized evidence-plan entries; optional `limit`. |
| `POST /v1/agents/{agent_id}/knowledge/research/{plan_id}/evidence` | Add an exact source quote with `question_id`, `chunk_id`, `quote`, and optional `quality`; returns `201`. |
| `POST /v1/agents/{agent_id}/knowledge/research/{plan_id}/claims` | Add a structured claim with `question_id`, `subject`, `predicate`, `value`, `evidence_ids`, and optional `uncertainty`; returns `201`. |
| `POST /v1/agents/{agent_id}/knowledge/research/{plan_id}/questions/{question_id}/status` | Mark a question `open` or `answered`; answering requires evidence. |
| `POST /v1/agents/{agent_id}/knowledge/answer` | Validate a draft answer with `query`, optional `mode`, `max_context_chars`, and `answer`; invalid or unknown citations fail closed. |

### `POST /v1/agents` — register

```json
{"name": "research-agent", "description": "optional", "version": "0.1.0",
 "capabilities": ["echo", "arithmetic"],
 "allowed_tools": ["echo", "math.evaluate"],
 "max_tool_calls_per_task": 10, "metadata": {}, "activate": true,
 "system_prompt": "optional <= 16000 chars (kept separate from messages)",
 "preferred_provider": "optional provider name or null",
 "preferred_model": "optional model name or null"}
```

- `name`: `^[a-z0-9][a-z0-9_-]{0,63}$`, unique. `version`: `^[0-9A-Za-z][0-9A-Za-z.+-]{0,31}$`.
- `allowed_tools`: **default empty = deny all**. Every listed tool must exist
  in the registry (`404 tool_not_registered` otherwise).
- `max_tool_calls_per_task`: 0..1000, default 10.
- `activate=true` transitions `registered → ready`; `false` leaves it
  `registered` (cannot open sessions until activated).

→ `201 {"agent": {...}}`. Duplicate name → `409 conflict`.

### `GET /v1/agents` · `GET /v1/agents/{agent_id}`

→ `200 {"agents": [...], "count": n, "limit": 100, "offset": 0, "has_more": false}`
(oldest first) · `200 {"agent": {...}}`. Unknown id → `404 not_found`.

### `GET /v1/agents/{agent_id}/configuration`

→ `200`:

```json
{"agent": {...},
 "effective_permissions": {"allowed_tools": ["echo", "math.evaluate"],
                           "disabled_tools": [],
                           "max_tool_calls_per_task": 10, "default_policy": "deny"},
 "tool_schemas": [{"name": "echo", "description": "...", "input_schema": {...},
                   "output_schema": {...}, "sensitive": false, "risk": "low",
                   "requires_approval": false, "enabled": true,
                   "version": "1.0", "tags": ["mock","safe"]}],
 "model_configuration": {"system_prompt_configured": true,
                         "preferred_provider": null, "preferred_model": null}}
```

`tool_schemas` lists only granted tools. A tool that was disabled after it was
granted stays listed with `"enabled": false` and appears in
`effective_permissions.disabled_tools`; it is never advertised to a model and
cannot execute.

### `POST /v1/agents/{agent_id}/status` — lifecycle transition

Body `{"status": "suspended", "reason": "optional"}`. Valid transitions per
[LIFECYCLE.md](LIFECYCLE.md). Invalid → `409 invalid_transition`.

### `POST /v1/agents/{agent_id}/initialize`

Validates the agent's grants against the tool registry and moves it
`registered → ready`.

→ `200 {"agent": {...}, "initialized": true, "checks": [{"name": "tool_grants",
"status": "ok", "detail": "1 tool(s) granted, registered and enabled"},
{"name": "tool_budget", ...}, {"name": "model_preference", ...}]}`.

An agent that is not `registered` → `409 invalid_transition`; a grant naming
an unknown tool → `404 tool_not_registered`; a grant naming a disabled tool →
`409 tool_disabled` (`details.tools`); unknown agent → `404`. A failed check
changes nothing — the agent stays `registered` and no lifecycle event is
emitted. An unregistered `preferred_provider` is a `warning` check, not a
failure (the router default applies). The new lifecycle events are
`agent.initialized` and `agent.ready`.

### `POST /v1/agents/{agent_id}/shutdown` — operator only

Header `X-Operator-Key` required. Body `{"mode": "suspend" | "archive",
"reason": "optional"}` (default `suspend`). Cancels every non-terminal task of
the agent together with its pending approvals, then suspends or archives the
agent.

→ `200 {"agent": {...}, "mode": "suspend", "already_shut_down": false,
"cancelled_tasks": ["tsk_…"], "cancelled_count": 1,
"running_tasks_cancelled": [], "note": null}`.

* **Idempotent.** A second call on a suspended, archived or failed agent
  returns `already_shut_down: true`, an empty `cancelled_tasks` and emits no
  event. Archiving a suspended agent is a real transition; archiving a failed
  agent goes straight to `archived`.
* A task that is already running is cancelled cooperatively (it stops at the
  next step boundary; `note` says so) — nothing is preempted.
* Invalid `mode` → `400` (`details.allowed`); unknown agent → `404`.
* Events: `agent.shutdown_requested`, `agent.suspended` / `agent.archived`,
  `agent.shutdown_completed`.

### `GET /v1/agents/{agent_id}/health?stuck_after_seconds=…`

→ `200`:

```json
{"agent_id": "agt_…", "name": "research-agent", "status": "ready",
 "status_reason": "…", "health": "ok", "reasons": [], "checked_at": "…Z",
 "last_activity_at": "…Z",
 "tasks": {"by_status": {"queued": 0, "running": 1, ...}, "total": 1, "active": 1,
           "stuck": [], "stuck_after_seconds": 900, "recent_failures": []},
 "sessions": {"by_status": {...}, "total": 1, "open": 1},
 "memories": {"active": 3},
 "tools": {"granted": ["echo"], "enabled": ["echo"], "disabled": []},
 "pending_approvals": 0}
```

`health` is `ok`, `degraded` (`reasons`: `agent_failed`, `stuck_tasks:<n>`) or
`inactive` (the agent is `registered`, `suspended` or `archived`).
`stuck_after_seconds` is a positive integer overriding the configured
threshold; an invalid value → `400`. Unknown agent → `404`.

### `GET /v1/agents/{agent_id}/lifecycle?limit=…&offset=…`

The agent's lifecycle events in order (paged envelope, key `events`):

```json
{"events": [{"id": 2, "event": "initialized", "type": "agent.initialized",
             "at": "…Z", "from": null, "to": null, "reason": null,
             "actor": "operator", "task_id": null, "error_code": null,
             "trace_id": null}, ...],
 "count": 1, "limit": 100, "offset": 0, "has_more": false}
```

`event` is the phase: `created`, `initialized`, `ready`, `degraded`, `failed`,
`shutdown_requested`, `suspended`, `archived`, `shutdown_completed`. Only
lifecycle events are returned — not every `agent.*` event. Unknown agent →
`404`.

### `PUT /v1/agents/{agent_id}/permissions` — operator only

Header `X-Operator-Key` required. Body
`{"allowed_tools": ["echo"], "max_tool_calls_per_task": 5}` (the second is
optional). Replaces the allowlist wholesale; unknown tools → `404
tool_not_registered`; disabled tools → `409 tool_disabled` with
`details.tools` (the stored grants are left unchanged). Emits
`agent.permissions_changed`. **There is no agent endpoint that calls this** —
an agent cannot grant itself tools.

### `PUT /v1/agents/{agent_id}/model-config` — operator only

Header `X-Operator-Key` required. Body (at least one field):
`{"system_prompt": "...", "preferred_provider": "mock", "preferred_model": "mock-fast"}`.
Updates the agent's system prompt (<= 16000 chars) and model preference; emits
`agent.model_config_changed`. Empty body or invalid values → `400`. There is no
agent endpoint that calls this, and an agent cannot change its own prompt,
grants or model preference.

## Sessions

### `POST /v1/sessions`

`{"agent_id": "agt_…", "title": "optional ≤200 chars", "metadata": {},
"ttl_seconds"?: int(1..31536000), "expires_at"?: ISO-8601}` →
`201 {"session": {...}}` with `status = "created"`. `ttl_seconds` and
`expires_at` are mutually exclusive and must be in the future; without either,
`AGENT_CORE_SESSION_TTL_SECONDS` applies (default 0 = no expiry). The session
carries `expires_at` and `last_activity_at` (`null` when there is no deadline).
Unknown agent → 404. Suspended/archived agent → 409. Invalid deadline → `400`.

### `GET /v1/sessions?agent_id=…` · `GET /v1/sessions/{session_id}`

→ `200 {"sessions": [...], "count": n, "limit": 100, "offset": 0, "has_more":
false}` (oldest first) · `200 {"session": {...}}`. Unknown id → `404`.

### `POST /v1/sessions/{session_id}/{activate|idle|close|fail}`

The four routes are `POST /v1/sessions/{session_id}/activate`,
`POST /v1/sessions/{session_id}/idle`, `POST /v1/sessions/{session_id}/close`
and `POST /v1/sessions/{session_id}/fail`. Optional body `{"reason": "..."}`
→ `200 {"session": {...}}`. Invalid transition → `409 invalid_transition`.
`close`/`fail` set `ended_at`. The transition records the acting principal:
`agent:<id>` for a scoped agent token, `operator` for the static bearer token.

### `GET /v1/sessions/{session_id}/messages?limit=…`

→ `200 {"messages": [...], "count": n, "limit": 100, "offset": 0, "has_more":
false}` from the persisted transcript (`user`/`assistant`/`tool`; no `system`
role), oldest → newest **within the page**. The page is the newest window:
`offset` counts back from the newest message, so `offset=0` returns the most
recent `limit` messages and `has_more` means older ones exist. `limit` clamps
to 1..1000 (default 100). Unknown session → `404 not_found`. Each message carries
`id`, `session_id`, `task_id`, `role`, `content`, `tool_calls`, `metadata`,
`dedupe_key`, `created_at`.

### `POST /v1/sessions/expire` — operator only

Closes every open session past its `expires_at` (reason `expired`, event
`session.expired`) → `200 {"expired": [session, ...], "count": n}`. Requires
`X-Operator-Key`. The worker runs the same sweep each cycle. Creating a task
in an expired session → `409 conflict` with `details.reason =
"session_expired"` (the session is closed on the spot).

## Memories

Memory records are owned by an agent and have a scope (`agent`, `session`,
`shared`). A request acts as the agent named by `agent_id` (query parameter
or body field); presenting `X-Operator-Key` acts as an operator (the only way
to create, edit or delete `shared` records). See
[`docs/MEMORY.md`](MEMORY.md) for the rules.

### `POST /v1/memories`

`{"agent_id": "agt_…", "content": "1..8000 chars", "scope"?: "agent" |
"session" | "shared", "session_id"?: "ses_…", "kind"?: "fact", "key"?:
"a-z0-9_.:-", "data"?: {…}, "tags"?: [..≤20], "importance"?: 0..1,
"confidence"?: 0..1, "source"?: "api", "expires_at"?: ISO-8601,
"ttl_seconds"?: int, "on_conflict"?: "supersede" | "keep_existing" |
"merge"}` → `201 {"memory": {...}, "created": true, "superseded_id": …}`
when a record was created; `200` with `"created": false` when
`keep_existing` / `merge` kept the existing record. `scope: "session"`
requires `session_id` of a session owned by `agent_id`. Unknown agent → 404,
`shared` without the operator key → `403 permission_denied`.

### `GET /v1/memories?agent_id=…&q=…`

Search the records the acting agent may read (own + `shared`).
Optional: `session_id`, `owner_agent_id`, `scope`, `kind`, `tags`
(comma-separated; all listed tags must be present), `include_superseded=true`,
`limit` (1..100, default 10), `offset` → `200 {"memories": [{…record…,
"score": n, "score_components": {...}}], "count": n, "limit": 10, "offset": 0,
"has_more": false}`. Paging walks the deterministic ranking, so consecutive
pages of unchanged data neither overlap nor skip. A query with searchable terms
returns only matching records; an empty `q` lists by importance, confidence
and recency. Without `agent_id` and without the operator key → `400`.

### `GET /v1/memories/{memory_id}` · `PATCH /v1/memories/{memory_id}` · `DELETE /v1/memories/{memory_id}`

`GET` → `200 {"memory": {...}}`. `PATCH` requires `expected_version` and at
least one of `content`, `data`, `tags`, `importance`, `confidence`, `source`,
`expires_at`, `ttl_seconds` → `200 {"memory": {...}}` with `version + 1`; a
stale `expected_version` → `409 conflict` (`details.current_version`).
`DELETE` → `200 {"deleted": true, "memory_id": …}`. Foreign record → `403`;
unknown id → `404`; a `superseded` or `expired` record cannot be edited
(`409`).

### `GET /v1/agents/{agent_id}/memories?q=…`

The records visible to an agent (its own + `shared`), with the same filters as
`GET /v1/memories`. Unknown agent → 404.

## Tasks

### `POST /v1/tasks`

```json
{"agent_id": "agt_…", "session_id": "ses_…", "title": "≤200 chars",
 "input": {"tool": "echo", "arguments": {"message": "hi"}},
 "metadata": {},
 "priority": "normal",
 "depends_on": [],
 "not_before": null,
 "timeout_seconds": null,
 "max_attempts": 1}
```

**Scheduling fields** (all optional):

| Field | Type | Meaning |
|---|---|---|
| `priority` | `low` \| `normal` \| `high` \| `urgent` | queue order; default `normal` |
| `depends_on` | array of task ids | the task is runnable only when every listed task has `succeeded` (ids may belong to other agents); unknown ids → 400; at most 50 |
| `not_before` | ISO-8601 timestamp | earliest time the task may be claimed |
| `timeout_seconds` | number in `(0, 86400]` | bounds the active execution time of one attempt (approval waits do not count) |
| `max_attempts` | integer `1..10` | how many attempts may start; default `1` (no retry) |

**Task input contract** (validated at creation; malformed → 400):

- **tool plan** (executed by the sequential executor):
  - single step: `{"tool": "<name>", "arguments": {...}}` (`arguments` defaults to `{}`)
  - multi step: `{"steps": [{"tool": "...", "arguments": {...}}, ...]}` — 1..20 steps
  - unknown keys at either level → 400; `tool` must be a non-empty string.
  - a step may declare `"id"` (`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`, unique) and
    `"depends_on": ["<id of an earlier step>", ...]`; a step runs only after its
    dependencies succeeded. An argument value of the form
    `{"$from": "<step id>", "path": "a.b[0]"}` is a reference to the
    checkpointed output of a declared dependency, resolved immediately before
    the permission/approval gate (so the approval is bound to the resolved
    value). References to undeclared or later steps → 400; a reference that
    cannot be resolved at run time fails the task with `unresolved_reference`.
  - a step may declare `"expect"`: a deterministic post-condition gate over the
    step's own output, evaluated **after** the tool succeeded and **before**
    the step is checkpointed as `succeeded` — one condition object or an array
    of them: `{"path"?: "a.b[0]", "equals"?: <json>, "exists"?: bool,
    "contains"?: <json>, "in"?: [<json>, ...], "gte"|"lte"|"gt"|"lt"?: number}`.
    A violated gate fails the step and the task with
    `error.code = "expectation_failed"` (details: `condition`, `path`,
    `operator`, `expected`, `reason`) — deterministic, never retried.
- **model task** (executed by the model runtime):
  - `{"prompt": "non-empty <= 32000 chars", "provider"?: "name", "model"?: "name",
    "max_output_tokens"?: 1..32000}` — unknown keys are ignored.
  - The model is called once; any tool calls it returns become **proposals**
    gated by the permission/approval system. See [`REQUEST_LIFECYCLE.md`](REQUEST_LIFECYCLE.md).

The session must belong to the agent, be open (not `closed`/`failed`), and the
agent must not be `suspended`/`archived` (→ 409). Task starts in `created`
and the creation transition is recorded.

→ `201 {"task": {...}}`.

### `GET /v1/tasks?agent_id=…&session_id=…&status=…&limit=…` · `GET /v1/tasks/{task_id}`

`status` filters by task state (unknown value → 400); `limit` clamps to
1..1000 (default 100) and `offset` pages through the list (oldest first).
→ `200 {"tasks": [...], "count": n, "limit": 100, "offset": 0, "has_more":
false}`. Every task carries `priority`, `depends_on`, `timeout_seconds`,
`max_attempts`, `attempt`, `next_attempt_at` and `not_before`.

### `GET /v1/tasks/{task_id}/history`

→ `200`:

```json
{"task": {...},
 "transitions": [{"id": 1, "task_id": "tsk_…", "from": null, "to": "created",
                  "reason": "created", "actor": "operator", "trace_id": null,
                  "occurred_at": "2026-…Z"}, ...],
 "tool_executions": [{"id": "exe_…", "tool_name": "echo", "arguments": {...}, "ok": true,
                      "output": {...}, "error": null, "duration_ms": 0.01,
                      "approval_id": null, "trace_id": "trc_…", "created_at": "…Z"}],
 "approvals": [{"id": "apr_…", "tool_name": "mock.publish_report", "status": "approved", ...}],
 "model_invocations": [{"id": "minv_…", "request_id": "req_…", "provider": "mock",
                        "model": "mock-fast", "status": "succeeded", "request_status": "sent",
                        "response_status": "ok", "finish_reason": "stop", "usage": {...},
                        "latency_ms": 0.02, "attempts": 1, "retry_count": 0,
                        "error_code": null, "error_classification": null,
                        "routing": {"provider": "mock", "model": "mock-fast",
                                    "source": "requested", "explanation": "...",
                                    "candidates": [...]}}],
 "proposals": [{"id": "prp_…", "position": 0, "tool_name": "echo", "arguments": {...},
                "status": "executed", "approval_id": null, "execution_id": "exe_…", ...}],
 "attempts": [{"id": 1, "task_id": "tsk_…", "attempt": 1, "status": "succeeded",
               "reason": "all steps completed", "error": null, "result": {...},
               "started_at": "…Z", "ended_at": "…Z"}],
 "steps": [{"id": "stp_…", "task_id": "tsk_…", "position": 0, "step_id": "fetch",
            "tool": "echo", "arguments": {...unresolved template...},
            "depends_on": [], "status": "succeeded", "attempt": 1,
            "approval_id": null, "execution_id": "exe_…", "output": {...},
            "error": null, "started_at": "…Z", "ended_at": "…Z", "updated_at": "…Z"}]}
```

For tool-plan tasks `model_invocations` and `proposals` are empty lists.
Invocation metadata never contains prompt or response text or credentials.
Attempt `status` is one of `running`, `succeeded`, `failed`, `timed_out`,
`cancelled`, `interrupted`. Step `status` is one of `pending`, `running`,
`awaiting_approval`, `succeeded`, `failed`, `cancelled`.

### `GET /v1/tasks/{task_id}/steps` · `GET /v1/tasks/{task_id}/attempts`

→ `200 {"steps": [...], "count": n, "limit": …, "offset": …, "has_more": …}` ·
`200 {"attempts": [...], "count": n, ...}` (both paged envelopes). Unknown
task → `404`.

### `POST /v1/tasks/{task_id}/execute`

Enqueues the task if it is `created`, then executes it. Idempotent for
`waiting_approval` (returns the same `pending_approval_id`). For `running`
(another worker) or terminal tasks → `409 duplicate_execution`; when the agent
already runs `agent_max_concurrent_tasks` tasks → `409 agent_busy`
(`details.max_concurrent_tasks`), and the task stays `queued`.

→ `200`:

```json
{"task": {"status": "succeeded", "result": {"steps_executed": 1, "outputs": [{"message": "hi"}]}, ...},
 "completed": true,
 "tool_executions": [...],
 "pending_approval_id": null,
 "attempt": 1,
 "steps": [...],
 "next_attempt_at": null}
```

`tool_executions` lists the executions performed by **this** call; `steps` is
the full persisted checkpoint state; `next_attempt_at` is set when the task
was parked as `retry_scheduled`. Execution is refused with `409
dependencies_unsatisfied` while a dependency has not succeeded and with `409
task_not_runnable` before `not_before`.

For a **model task**, `task.result` is the normalized model payload:
`{"type": "model", "text": "...", "provider": "...", "model": "...",
"request_id": "req_…", "model_invocation_id": "minv_…", "finish_reason": "stop",
"usage": {...}, "proposals": [...], "tool_executions": n}`. A model task with
no tool proposals completes `succeeded`; with a safe proposal it executes the
proposal (still gated) and completes; with a sensitive proposal it returns
`waiting_approval` with `pending_approval_id`.

For a sensitive tool the response is `task.status = "waiting_approval"`,
`completed = false`, `pending_approval_id = "apr_…"`.

**Repeated sensitive calls.** Every sensitive tool invocation needs its own
approval. If a task plan calls the same sensitive tool twice, the first call
consumes the first approval at the invocation commit point (`status = "consumed"`)
and the second call returns another `waiting_approval` with a **new**
`pending_approval_id`. A consumed approval neither authorizes the second call nor
blocks a new approval request.
An approval is also bound to the exact arguments that were requested: an
approval for `{"title": "A"}` never authorizes a call with `{"title": "B"}`.

### `POST /v1/tasks/{task_id}/resume`

Resumes a `waiting_approval` task after its approval was decided. Still
pending → `200` with the same pending approval; approved → executes the step
(and either finishes or parks again for a subsequent sensitive step);
rejected/expired → task fails with `permission_denied`.
Not waiting → `409 duplicate_execution`. A task with no remaining steps (for
example after a rejection on the final step) also returns
`409 duplicate_execution` rather than re-failing. Resuming while the agent
runs another task → `409 agent_busy` (the task stays `waiting_approval`).

### `POST /v1/tasks/{task_id}/cancel`

Optional body `{"reason": "..."}`. Allowed from non-terminal states; cancels
pending approvals → `200 {"task": {... status: "cancelled"}}`. Terminal task →
`409 conflict`; a concurrent change to the task (for example the runtime
finishing it) → `409 conflict` with `expected_status` / `current_status`.

**Cancellation semantics.** Cancellation is cooperative: a tool step that is
already running is allowed to finish and is recorded; no further step starts;
the task stays `cancelled` even if the runtime reaches the end of the plan; and
the agent is restored from `busy` to `ready` (a suspension is preserved). See
[cancellation in LIFECYCLE.md](LIFECYCLE.md#cancellation).

### `POST /v1/tasks/{task_id}/retry`

Releases a `retry_scheduled` task immediately (`→ queued`) instead of waiting
for its backoff. → `200 {"task": {...}}`. A task in any other state → `409
conflict`. This never bypasses the approval gate: a retry re-runs the
permission/approval check and a sensitive step whose approval was spent asks
again. Terminal tasks are not re-runnable.

### `POST /v1/tasks/recover` — operator only

Header `X-Operator-Key` required and body `{"confirm": true}`. Recovers tasks
left `running` by a terminated executor: the open attempt is closed as
`interrupted`, unfinished steps return to `pending`, the agent is released and
the task is scheduled for retry or failed; an agent left `busy` without a
running task is returned to `ready`. → `200 {"recovered": [...],
"count": n}`. **Only call this when no executor is running against the
database** (stop the worker first); it cannot distinguish an orphan from a
task that is executing in another process.

## Queue and worker

### `GET /v1/queue?limit=…&offset=…` (`limit` 1..500, default 100)

→ `200`:

```json
{"runnable": [task, ...], "count": 1, "limit": 100, "offset": 0, "has_more": false,
 "stats": {"counts": {"queued": 2, "running": 1, ...}, "runnable": 1, "blocked": 1,
           "due_retries": 0, "agent_max_concurrent_tasks": 1},
 "blocked": [{"task_id": "tsk_…", "reason": "agent_busy", "unmet_dependencies": [], "not_before": null}],
 "due_retries": [task, ...],
 "has_more_by_list": {"runnable": false, "blocked": false, "due_retries": false},
 "scan_limit": 500, "truncated": false}
```

Dispatch order is priority (`urgent`, `high`, `normal`, `low`), then schedule,
then age. Blocked reasons, most severe first: `status_*` (the task is not
`queued`), `dependencies_unsatisfied`, `scheduled_for_later`, `agent_busy` (the
agent already runs `agent_max_concurrent_tasks` tasks). `limit` / `offset` page
each of the three lists independently; `has_more_by_list` reports them
separately (`has_more` is the OR). The scan reads at most `scan_limit` queued
tasks; `truncated` says whether older queued tasks were left out of this view.

### `GET /v1/worker`

→ `200 {"worker": {"running": bool, "recover_on_start": bool,
"poll_interval_seconds": n, "batch_size": n, "concurrency": n,
"agent_max_concurrent_tasks": n, "cycles": n, "started_at": …,
"last_report": {...} | null, "totals": {...}}}`.

A report also counts `skipped` — tasks another executor or a busy agent won
between the queue query and the claim. A skip is not an error.

### `POST /v1/worker/start` · `POST /v1/worker/stop` — operator only

Start/stop the in-process dispatch loop (it shares the runtime and database
with the API). The embedded worker never auto-recovers orphaned tasks.
`AGENT_CORE_WORKER_ENABLED=true` starts it with `python -m agent_core serve`.

## Approvals

### `GET /v1/approvals?task_id=…&status=…` · `GET /v1/approvals/{approval_id}`

→ `200 {"approvals": [...], "count": n, "limit": 100, "offset": 0, "has_more":
false}` (insertion order) · `200 {"approval": {...}}`. Reading lazily expires
overdue pending or approved approvals. Every approval carries
`risk` (`low` / `medium` / `high` / `critical`): the risk level of the tool at
the moment the approval was requested. For a granted tool, an approval is
requested when its `sensitive` flag is set **or** its risk is `high` or
`critical`; an ungranted tool is denied instead. Request creation validates
that the agent, session, and task belong to one owner. Delegated approvals also
expose a canonical `binding` document containing the mission/coordination,
step, resolved agent, actual tool, payload, resolved arguments, and requester/
session/task ownership. The legacy `tool_name` and `arguments` fields remain
available for compatibility; the binding is authoritative for delegated
dispatch. Internal consumption tokens are never included in API responses.

### `POST /v1/approvals/{approval_id}/decision` — operator only

Header `X-Operator-Key` required. Body `{"approve": true|false, "reason": "..."}`.
→ `200 {"approval": {... status: "approved"|"rejected", "decided_by": "operator"}}`.
Already decided → `409 conflict`; expired → `409 approval_expired`. The decision
is an atomic compare-and-set from `pending`: of several concurrent decisions on
one approval exactly one succeeds and the others receive `409 conflict`.
`rejected`, `cancelled`, `revoked`, `expired` and `consumed` approvals are immutable.
An approved but unconsumed approval may instead be revoked with the operator-only
`POST /v1/approvals/{approval_id}/revoke` route.

## Durable reasoning sessions

- `POST /v1/reasoning/sessions`
- `GET /v1/reasoning/sessions`
- `GET /v1/reasoning/sessions/{session_id}`
- `POST /v1/reasoning/sessions/{session_id}/continue`
- `POST /v1/reasoning/sessions/{session_id}/clarify`
- `POST /v1/reasoning/sessions/{session_id}/approve`
- `POST /v1/reasoning/sessions/{session_id}/cancel`
- `POST /v1/reasoning/sessions/{session_id}/recover`
- `GET /v1/reasoning/sessions/{session_id}/tools`
- `GET /v1/reasoning/sessions/{session_id}/iterations`
- `GET /v1/reasoning/sessions/{session_id}/events`
- `GET /v1/reasoning/sessions/{session_id}/budget`
- `GET /v1/reasoning/sessions/{session_id}/progress`

## Distributed worker nodes

Distributed mission dispatch is enabled with `AGENT_CORE_DISTRIBUTED_DISPATCH_ENABLED=true`.
Node credentials are separate from agent bearer tokens and are supplied in `X-Node-Token`;
registration, capacity changes, and health inspection require the operator key. Operators
register a node with `node_id`, a high-entropy `token`, `capacity`, and optional `agent_ids`.
Agent bindings are enforced when claiming canonical mission work. Worker operations also
require a valid API bearer token with the `missions:write` scope and the node credential.

- `POST /v1/nodes/register` — operator-only node registration/credential rotation.
- `POST /v1/nodes/heartbeat` — authenticated node liveness.
- `POST /v1/nodes/capacity` — operator-only capacity/state update.
- `POST /v1/nodes/dispatch` — lease work from the canonical mission queue (or an explicit generic queue).
- `POST /v1/nodes/ack` and `POST /v1/nodes/lease/renew` — renew current fenced lease.
- `POST /v1/nodes/complete` — complete work; canonical mission queue results are committed through `DistributedMissionDispatch` and persistent mission assignment state.
- `POST /v1/nodes/fail` — nack work, retry with backoff, or dead-letter on exhaustion.
- `POST /v1/nodes/disconnect` — authenticated drain; stops new leases.
- `GET /v1/nodes/health` — operator-only queue and dead-letter health.

Transport delivery is **at-least-once**, with idempotency keys and fencing for safe
result commits. A local SQLite transport or in-memory test broker is not evidence of
production multi-host readiness; no external broker or multi-host deployment is verified.

## Providers and models

### `GET /v1/providers`

→ `200 {"providers": [{"name": "mock", "config": {...public config...},
"health": {"provider": "mock", "status": "unknown|healthy|degraded|unavailable|disabled|credentials_missing",
"available": true, "unavailable_reason": null, "consecutive_failures": 0,
"failure_threshold": 3, "cooldown_until": null, "last_success_at": null,
"last_failure_at": null, "last_error": null, "last_latency_ms": null},
"models": [{"name": "mock-fast", "description": "...", "capabilities": {...}}]}], "count": n}`.

Public config includes `name`, `kind`, `base_url`, `timeout_seconds`,
`max_output_tokens`, `default_model`, `enabled`, `max_retries`,
`failure_threshold`, `cooldown_seconds`, `priority`, and
`api_key_configured` — never the API key or auth headers.

### `GET /v1/models`

→ `200 {"models": [{"provider": "mock", "model": "mock-fast", "description": "...",
"capabilities": {"max_context_tokens": 8192, "max_output_tokens": 1024,
"streaming": true, "structured_output": true, "tool_calls": true,
"input_cost_per_1k_tokens": 0.001, "output_cost_per_1k_tokens": 0.002},
"provider_available": true, "provider_status": "unknown"}], "count": n}`.

### `POST /v1/models/route` — dry-run routing explanation

Body: `{"provider"?: "name", "model"?: "name", "streaming"?: bool,
"structured_output"?: bool, "tool_calls"?: bool, "min_context_tokens"?: int,
"min_output_tokens"?: int, "max_output_tokens"?: int (default 1024)}`.
No provider is called.

→ `200 {"routing": {"request_id": "route_probe", "provider": "mock",
"model": "mock-fast", "source": "requested|default|fallback", "explanation": "...",
"candidates": [{"provider": "...", "model": "...", "source": "...",
"compatible": true, "reasons": []}]}}`.

No compatible provider → `409 no_compatible_provider`; a model exists but lacks
a required capability → `409 unsupported_capability`; both include
`details.candidates[]` with explicit `reasons` (e.g.
`missing_capability:streaming`). Invalid boolean/token fields → `400`.

### `POST /v1/chat` — synchronous chat reply (Control Panel)

Bearer required (the static `AGENT_CORE_API_TOKEN`, or a scoped agent token
with the `chat:write` scope); never public, and no CORS headers are added.
One synchronous user turn through the model router — the peer
`/v1/conversations` routes stay agent-to-agent only.

Body: `{"message": string (required, non-empty, max 8000 characters),
"model"?: string (max 128 characters), "conversation_id"?: string
(1–128 chars of A-Z a-z 0-9 . _ : -), "system_hint"?: string
(max 1000 characters)}`. Unknown fields are rejected; empty, oversized or
wrongly-typed fields → `400 validation_error`. An explicit `model` wins;
otherwise the persona chat policy primary (`gemini-3.5-flash-lite` when a
registered provider exposes it) is used, falling back to the router's
configured default. The system prompt is the locked server persona from
`agent_core/persona/` when one is configured; `system_hint` is appended as a
soft preference that cannot override it. The call is stateless:
`conversation_id` is echoed (or generated as `chat_…`) and no transcript is
persisted server-side.

→ `200 {"reply": string, "model": string, "provider": string,
"conversation_id": string, "latency_ms": number,
"tokens": {"input_tokens": int, "output_tokens": int,
"cached_input_tokens": int, "total_tokens": int}, "request_id": string}`

Errors are the standard `{"error": {"code", "message", "details"}}` envelope
with redacted messages (no upstream text, credentials or stack traces):
`401 unauthorized` without/with an invalid bearer token; `400` for invalid
input and for `provider_not_configured` when the selected provider has no
server-side credentials configured (set `GEMINI_API_KEY` on the server);
`409 no_compatible_provider` for an unknown model; `429
provider_rate_limited` (with `details.retry_after_seconds` when the provider
supplied one) or `budget_exceeded`; `503 provider_unavailable`,
`provider_timeout`, `provider_authentication_failed` or `circuit_open`;
`502` for other provider failures. A successful or failed turn records a
`model.response_received` / `model.request_failed` event (aggregate type
`chat`) carrying provider, model and token counts only — never message or
reply content.

## Tools, Events, Traces

- `GET /v1/tools` → `200 {"tools": [ToolSpec...], "count": n}` — every tool
  with `risk`, `requires_approval` and `enabled`
- `GET /v1/tools/{name}` → `200 {"tool": ToolSpec}` / `404 not_found`
- `PATCH /v1/tools/{name}` — operator only, see below
- `GET /v1/events?aggregate_id=…&type=…&limit=…&offset=…` → append-only event
  log, oldest first, paged envelope (`events`, `count`, `limit`, `offset`,
  `has_more`)
- `GET /v1/audit?category=…&cursor=…` — operator only, see below
- `GET /v1/traces?limit=…&offset=…` → recent in-memory spans (trace_id, name,
  duration_ms, attributes, recorded_at) in a paged envelope (key `spans`).
  Newest window: `offset` counts back from the newest span, the page keeps the
  newest `limit` spans, oldest → newest inside the page. Spans are bounded in
  memory and lost on restart.

### `PATCH /v1/tools/{name}` — operator only

Header `X-Operator-Key` required. Body `{"enabled": true|false}`.
→ `200 {"tool": ToolSpec}` with the new `enabled` value. Unknown tool → `404`;
a non-boolean `enabled` → `400`. A change emits `tool.enabled` or
`tool.disabled` (aggregate `tool`, payload `tool_name`, `enabled`, `risk`,
`actor`); setting the state it already has emits nothing.

A disabled tool stays registered and discoverable, but

* the registry refuses to execute it (`tool_disabled` failure, the tool body
  never runs), so a step task or a model proposal fails with
  `task.error.code = "tool_disabled"` — a hard failure, never retried;
* it cannot be granted to an agent (`409 tool_disabled`); grants made before
  it was disabled are kept and become effective again when it is re-enabled;
* it is not advertised to a model.

The enable state is process-local: it is not persisted and does not survive a
restart.

### `GET /v1/audit?category=…&cursor=…&limit=…&aggregate_type=…&aggregate_id=…` — operator only

Header `X-Operator-Key` required. A filtered, paged view of the append-only
event log — the same events the runtime emits, not a second store.

| `category` | Event types |
|---|---|
| `permissions` | `agent.registered`, `agent.permissions_changed`, `agent.model_config_changed`, `tool.enabled`, `tool.disabled`, `extension.activated`, `extension.deactivated` |
| `approvals` | `approval.requested`, `approval.decided`, `task.step_awaiting_approval`, `proposal.awaiting_approval`, `proposal.rejected` |
| `tools` | `tool.executed`, `tool.denied` |
| `memory` | `memory.created`, `memory.updated`, `memory.superseded`, `memory.deleted`, `memory.expired`, `memory.evicted`, `memory.access_denied` |
| `sessions` | `session.created`, `session.status_changed`, `session.expired` |
| `agent_lifecycle` | `agent.status_changed`, `agent.initialized`, `agent.ready`, `agent.degraded`, `agent.failed`, `agent.shutdown_requested`, `agent.shutdown_completed`, `agent.suspended`, `agent.archived` |
| `tasks` | `task.created`, `task.status_changed`, `task.attempt_started`, `task.attempt_finished`, `task.retry_scheduled`, `task.recovered`, `task.steps_created`, `task.step_started`, `task.step_succeeded`, `task.step_failed`, `task.step_cancelled`, `task.step_reset` |
| `budget` | `budget.reset` |
| `planning` | `plan.created`, `plan.revised`, `plan.started`, `plan.completed`, `plan.failed`, `plan.cancelled`, `plan.waiting_approval`, `plan.retry_scheduled` |

```json
{"events": [{"id": 41, "type": "tool.executed", "aggregate_type": "task",
             "aggregate_id": "tsk_…", "payload": {...}, "trace_id": "trc_…",
             "occurred_at": "2026-12-14T12:00:00Z"}],
 "count": 1, "category": "tools", "next_cursor": 41, "has_more": true,
 "limit": 100, "offset": 0}
```

* Omit `category` for the whole log. An unknown category → `400` with
  `details.allowed` listing the categories.
* `cursor` is the `id` of the last event already seen; the next page starts
  strictly after it. `next_cursor` is `null` on the last page and `has_more`
  says whether another page exists. A non-integer or negative cursor → `400`.
* `limit` is 1..1000 (default 100) and `offset` skips that many events of the
  cursor-relative result. Events are returned in `id` (insertion) order, oldest
  first. `next_cursor` is only meaningful together with `cursor`: prefer
  `cursor` when new events keep arriving.
* `aggregate_type` / `aggregate_id` narrow the result further (for example
  `aggregate_type=task&aggregate_id=tsk_…`).
* Event payloads can contain tool arguments, approval arguments and memory
  content, which is why the endpoint requires the operator key.
### `PUT /v1/budget/scopes/{scope_key}` — operator only

Header `X-Operator-Key` required. `scope_key` is `kind:identifier`, for example
`agent:research-1` or `task:t42`. Body:

- `reason` (string, required): why the limit changed. Stored in the audit trail.
- `max_total_tokens`, `max_input_tokens`, `max_output_tokens` (integer or `null`):
  hard caps. `null` means unlimited for that dimension.
- `max_cost_usd` (decimal string or `null`): hard cap, stored exactly.
- `warn_fraction` (number, 0 < x ≤ 1, default 0.8): warnings start at this fraction.

At least one dimension must be bounded. Invalid values return `400`. The limit is
enforced atomically on the next reservation. A call that would exceed it is refused
before any provider call, with `details` naming `scope_key`, `dimension`, `limit`,
`used`, `requested` and `remaining`.

→ `200 {"limit": {…}}`.

### `GET /v1/budget/report` — operator only

Header `X-Operator-Key` required. Read-only. Returns:

- `global`: configured limit and the full ledger snapshot (decimal strings for money).
- `scopes`: one entry per scope with a limit or recorded usage (`agent`, `task`,
  `role`, `supervisor`, `coordination`, `mission`, `provider`), with used, reserved,
  remaining, `exhausted`, and any `warning`.
- `by_provider_model`: settled usage grouped by provider, model and pricing version.
  Estimated and provider-reported costs are kept in separate fields.
- `usage_sources`: counts of `provider`, `estimated` and `unknown` usage. Estimates
  are never presented as provider-confirmed.
- `warnings`: limits at or above their warning fraction, before any refusal.
- `failed_or_cancelled`: released and uncertain reservations.

Unknown pricing shows as `unknown_cost_requests`; it is never converted to a zero
cost.

### `POST /v1/budget/reset` — operator only

Header `X-Operator-Key` required. Body `{"confirm": true}` (missing or false → `400`,
`details.field = confirm`). Clears every provider budget ledger record — settled
usage, reservations, uncertain marks and in-memory counters; the configured limits
(`AGENT_CORE_BUDGET_MAX_TOKENS`, `AGENT_CORE_BUDGET_MAX_COST_USD`,
`AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING`) are unchanged.

→ `200 {"removed": n, "budget": {"limits": {"max_tokens": …, "max_cost_usd": …,
"fail_on_unknown_pricing": …}, …ledger snapshot fields}}`.

Emits one `budget.reset` event (aggregate `budget`, payload `removed_records`,
`actor`, `limits`) so the reset is auditable. Use it for budget rollover or after
an incident; nothing resets the ledger automatically.

## Built-in tools and their schemas

| Tool | Sensitive | Risk | Input schema | Output |
|---|---|---|---|---|
| `echo` | no | `low` | `{message: string(1..2000)}` | `{message}` |
| `time.now` | no | `low` | `{}` | `{utc: ISO-8601}` |
| `math.evaluate` | no | `low` | `{expression: string(1..256)}` — `+ - * / // % **`, parentheses, numbers | `{result: number}` |
| `text.summarize` | no | `low` | `{text: string(1..10000), max_words?: int(1..100)}` | `{words, characters, preview}` |
| `mock.publish_report` | **yes** | `high` | `{title: string(1..200), body: string(1..5000), channel?: enum(mock-email, mock-slack, mock-webhook)}` | `{published, channel, title, body_length, simulated, task_id}` |
| `memory.remember` | no | `medium` | `{content: string(1..8000), kind?, key?, scope?: agent\|session, tags?, importance?, confidence?, data?, ttl_seconds?, on_conflict?}` | `{memory_id, created, superseded_id, key, scope, kind, version, expires_at}` |
| `memory.recall` | no | `low` | `{query: string(1..2000), limit?: int(1..20), kind?, tags?, scope?}` | `{memories: [{id, scope, kind, key, content, data, tags, importance, confidence, score, updated_at}], count}` |

`memory.remember` and `memory.recall` are registered on the container's tool
registry (not in `make_default_registry()`) and act as the executing agent in
the executing session; an agent must be granted them explicitly. See
[`docs/MEMORY.md`](MEMORY.md).

All schemas reject unknown properties. Risk levels are `low`, `medium`, `high`
and `critical`; a tool needs an operator approval when it is `sensitive` **or**
its risk is `high`/`critical` (`requires_approval`). `math.evaluate` parses with `ast` and
allows only numeric literals and arithmetic operators — no names, calls,
attributes, subscripting or comprehensions; exponent/base/result magnitudes are
bounded; division by zero is a structured error.

## Tool result / error contract

```json
{"ok": true,  "output": {...}, "error": null}
{"ok": false, "output": null, "error": {"code": "division_by_zero", "message": "...", "details": {...}}}
```

Tools never raise across the interface. Failure codes emitted by the registry:
`invalid_arguments` (input schema validation), `tool_disabled` (the tool is
disabled; its body never runs), `invalid_output` (a successful result does not
match the declared `output_schema`; `details.path` names the offending value
and the output itself is never echoed), `internal_tool_error` (unexpected
exception; message not leaked), `tool_timeout` (the call outlived its
`ToolSpec.timeout_seconds`, the registry default, or the remaining task
deadline; the late result is discarded), plus any `ToolError` code a tool
raises. A tool may mark a failure transient with
`ToolError(code, message, retryable=True)`; the task then retries when
attempts remain. `tool_disabled` and `invalid_output` are deterministic and
are never retried automatically.

Output validation runs on every successful result whose `ToolSpec` declares an
`output_schema`; the same JSON-Schema subset as input validation applies
(`type` may also be a list, for example `["string", "null"]`), and unknown
properties are rejected. A tool without an `output_schema` is not checked.

## Multi-Step Plans

A plan is a bounded (at most 20 steps), persisted, dependency-ordered list of
tool steps that passes a deterministic verifier before it may run, and is
executed by compiling it 1:1 to the canonical tool-plan task contract.  Start
with [`PLANNING_ENGINE.md`](PLANNING_ENGINE.md) for the design and the
verification rules.

Routes are bearer routes scoped `reasoning:read` (GET) / `reasoning:write`
(POST); with an agent token every plan is owner-scoped and a foreign plan is
indistinguishable from a missing one (`404`).

### `POST /v1/plans`

```json
{"goal": "non-empty <= 10000 chars",
 "steps": [{"id": "draft", "tool": "echo", "arguments": {"message": "..."},
            "depends_on": [], "expect": {"path": "message", "exists": true}},
           {"id": "publish", "tool": "mock.publish_report", "depends_on": ["draft"],
            "arguments": {"title": "T", "body": {"$from": "draft", "path": "message"}}}],
 "strategy": "auto | deterministic | model",
 "rationale": "optional rationale for explicit steps",
 "agent_id": "agt_…", "session_id": "ses_…",
 "provider": "optional model provider hint", "model": "optional model hint",
 "execution_mode": "sequential | dag | mission", "max_concurrent": 4,
 "auto_replan": false,
 "max_plan_tokens": 0, "max_plan_cost_usd": null, "max_plan_seconds": null,
 "goal_spec": {"constraints": ["…"], "success_criteria": ["…"]},
 "success_criteria": [{"type": "all_steps"}],
 "require_clarification": false}
```

`execution_mode = "mission"` runs every step as one durable mission. Each step
must name a `capability`; a plan with an undelegated step is refused with
`validation_error`. Execution returns `200` with the plan's mirrored status, and
the scheduler advances the mission. See [`PLANNING_ENGINE.md`](PLANNING_ENGINE.md) (section "Mission-backed execution")
for the lifecycle and limits. Status: implemented and HTTP-integrated; process-tested.

`execution_mode = "dag"` enables dependency scheduling.  Steps may also carry
`capability` (a worker capability) or `agent_id` (a specific worker) for
supervisor-mediated delegation, plus scheduling hints `priority`,
`estimated_seconds` and `resources`.  An agent token cannot delegate to a
different agent; operator-created plans persist that authority boundary and
automatic replanning cannot broaden it.

* `strategy` — `deterministic` (explicit `steps`, or the goal split on explicit
  separators into a linear chain of `echo` steps), `model` (a model-generated
  JSON plan repaired within the bounded budget), or `auto` (default: the model
  when a router is configured, falling back to the deterministic planner only
  when the model cannot be used at all).  Supplying `steps` always means
  `deterministic`.
* A step contract is the canonical one (`id`, `tool`, `arguments`,
  `depends_on`, `expect`) plus plan-level verification: dependencies must
  name existing steps and form an acyclic graph, and the tool must be
  registered, enabled, granted to the bound agent (when `agent_id` is given)
  and the arguments must match the tool's input schema.  In `sequential` mode
  dependencies must also point to **earlier** steps because the canonical
  runtime executes in declaration order; `dag` mode accepts forward references
  and executes topologically.  A `$from` reference leaf is tolerated wherever
  a value is allowed.
* An unrepairable candidate is **never** persisted or executed: the response
  is `422` with `error.code = "plan_invalid"` and `details` carrying `issues[]`
  (one `{code, message, step_id?, path?, tool?}` per verification failure),
  `attempts`, the per-attempt `transcript`, and `provider` / `model` when a
  model was used.
* `agent_id` and `session_id` must be supplied together; they bind the plan to
  that agent/session (execution can then omit them, and a different pair is
  rejected).

→ `201 {"plan": {...}}` — the plan document:

```json
{"id": "pln_…", "goal": "…", "status": "ready", "revision": 1,
 "strategy": "deterministic",
 "steps": [{"id": "draft", "tool": "echo", "arguments": {...},
            "depends_on": [], "expect": [...]}],
 "verification": {"ok": true, "issues": [], "normalized_order": false},
 "history": [{"revision": 1, "strategy": "deterministic", "rationale": "…",
              "step_count": 2, "verified": true, "feedback": null,
              "provider": null, "model": null, "repair_attempts": 0,
              "task_id": null, "outcome": null, "created_at": "…Z"}],
 "owner_agent_id": "agt_…", "agent_id": "agt_…", "session_id": "ses_…",
 "task_id": null, "pending_approval_id": null, "error": null, "result": null,
 "execution_mode": "dag", "max_concurrent": 4, "auto_replan": false,
 "delegation_allowed": true, "replanning_count": 0,
 "budget": {"max_tokens": 0, "max_cost_usd": null,
            "usage": {"tokens": 0, "cost_usd": 0},
            "revision_base_usage": {"tokens": 0, "cost_usd": 0}},
 "deadline_at": null, "goal_spec": {...}, "evaluation": null,
 "created_at": "…Z", "updated_at": "…Z"}
```

Status values: `ready`, `executing`, `waiting_approval`, `retry_scheduled`,
`completed`, `failed`, `cancelled`.  `completed`, `failed` and `cancelled` are
terminal; a `failed` or `cancelled` plan may be **revised** (a new revision
returns it to `ready` with a fresh deterministic task id), while a `completed`
plan cannot be revised.

### `GET /v1/plans?status=…&agent_id=…&limit=…&offset=…` · `GET /v1/plans/{plan_id}`

List is a paged envelope (`{"plans": [...], "count", "limit", "offset",
"has_more"}`); with an agent token only the caller's own plans are listed.
`GET /v1/plans/{plan_id}` returns `{"plan": {...}}`; unknown/foreign → `404`.

### `POST /v1/plans/{plan_id}/execute`

Body `{"agent_id"?: "agt_…", "session_id"?: "ses_…"}` (either or both may be
omitted when the plan is already bound).  The plan is re-verified against the
**live** registry state and the agent's current grants before anything runs
(a tool disabled or a grant revoked since creation → `422 plan_invalid`).  On
first execution the verified steps are compiled to a task
(`metadata = {plan_id, plan_revision, goal}`), enqueued and executed by the
canonical runtime; step checkpoints, permission/approval gates, retries and
`expect` gates are exactly those of a tool-plan task.  A second call resumes a
`waiting_approval` plan after the approval decision (the pending approval is
reported while undecided), or releases a `retry_scheduled` task: an explicit
execute forces the scheduled retry to run now.  Terminal plans → `409`;
concurrent execution → `409`.

→ `200 {"plan": {...}, "task_id": "tsk_…", "task_status": "…",
"completed": bool, "pending_approval_id": "apr_…" | null,
"tool_executions": [...]}`

For sequential plans the plan mirrors its canonical task: `completed` (with
`result = {steps_executed, outputs}`), `failed` (with `error`, e.g.
`expectation_failed` for a violated `expect` gate), `waiting_approval` (with
`pending_approval_id`), `retry_scheduled`, or `cancelled` when a concurrent
cancel won.  For DAG plans the response's `task_status` refers to a
representative step task; per-step outcomes are available from
`GET /v1/plans/{plan_id}/steps`, and the plan result contains the deterministic
`evaluation`.

### `POST /v1/plans/{plan_id}/revise`

Body `{"feedback"?: "<= 10000 chars", "steps"?: [...], "strategy"?: "…",
"rationale"?: "…", "provider"?: "…", "model"?: "…"}`.  Produces a new revision
(`revision = previous + 1`) with a verified step list — explicit `steps`, a
deterministic decomposition, or a model plan that receives the feedback and the
previous steps — and resets the plan to `ready` with `task_id = null`.  A plan
that is `executing`, `waiting_approval`, `retry_scheduled` or `completed` → `409`;
the revision budget is `MAX_PLAN_REVISIONS = 2` revisions after the first
(→ `409`, `details.code = "revision_limit"`).

→ `200 {"plan": {...}}` (the new revision, history carrying `feedback` and the
producing strategy/provider/model/repair count).

### `GET /v1/plans/{plan_id}/graph`

Returns the validated scheduling view for the current revision:
`200 {"plan_id", "revision", "graph": {...}}`.  `graph` contains
`topological_order`, resource-aware `batches`, the currently `parallelizable`
step ids, and `critical_path` (`path`, `makespan`, `earliest_start`,
`earliest_finish`, `slack`).  Invalid graphs return `valid: false` with
`missing_dependencies` or `cycles` rather than a partial schedule.

### `GET /v1/plans/{plan_id}/steps?revision=…`

Returns durable per-step execution state for the selected revision (the
current revision when omitted): `200 {"plan_id", "revision", "steps": [...],
"count"}`.  Each row includes `status` (`pending`, `running`, `succeeded`,
`failed`, `blocked`, `skipped`, `cancelled`, `waiting_approval`,
`retry_scheduled`), task/agent/approval linkage, checkpointed `output`,
structured `error`, `attempts`, timestamps and `preserved`.  The response also
carries `mission_id`: the durable mission that executes this revision for a
`mission` plan, or `null` for `sequential` and `dag` plans.

### `POST /v1/plans/{plan_id}/replan`

Body `{"feedback"?: "<= 10000 chars", "force"?: bool}`.  Explicitly invokes the
same bounded replanner used by automatic recovery.  Only the failed/blocked
subgraph and its descendants are replaced; successful steps and independent
pending branches are carried into the new revision.  The revision and
replanning bounds are enforced (`409` with `details.code = "revision_limit"`).
Default `force = true` permits an operator-initiated replan when
`auto_replan` is false; the plan's persisted delegation authority is still
respected.

### `POST /v1/plans/{plan_id}/recover`

Reconciles plan step rows with canonical task state after a process restart
and resumes interrupted execution where safe.  → `200 {"plan": {...},
"recovered_tasks": int, "task_id": "…"|null, "task_status": "…"|null,
"completed": bool}`.

### `POST /v1/plans/{plan_id}/cancel`

Body `{"reason"?: "…"}`.  Cancels an active plan and, when the linked task is
still non-terminal, cancels the task first (its pending approvals, proposals
and not-started steps are cancelled by the canonical task service).  A
terminal plan → `409`.  → `200 {"plan": {...}}`.

## Multi-agent coordination

### `POST /v1/supervisor/coordinate` — operator only

Body:

```json
{
  "steps": [
    {
      "step_id": "research",
      "required_capability": "echo",
      "payload": {"tool": "echo", "arguments": {"message": "hi"}},
      "depends_on": [],
      "idempotent": false,
      "required_tool": null,
      "required_role": null,
      "deadline_seconds": 60,
      "output_contract": {"json_object_keys": []}
    }
  ],
  "deadline_seconds": 300
}
```

* `steps` — 1..`max_steps` (default 16) objects. `step_id` defaults to `step_<n>`
  and must be unique. `required_capability` is mandatory. `payload` must be an
  object; it is scanned recursively for credential-like keys and values and must
  fit in 64 KiB. `depends_on` may reference only other steps in the same request.
  Cycles and unknown dependencies are rejected with `400` before any worker runs.
* `deadline_seconds` — run-level limit (0 < x ≤ 3600; default 300). Steps still
  pending when it expires are reported as `expired`/`cancelled`.
* `requires_approval` (optional boolean) and `allowed_handoffs` are accepted here as
  well as on the mission route. A flagged step parks with `409` and
  `error_code: "approval_pending"` before any worker runs. Its approval is bound to the
  coordination/mission, step, resolved agent, actual tool, payload, and resolved arguments.
  After an operator decision, repeat the request with the same `coordination_id` to resume;
  pending and approved state survives a process restart. A new recipient, handoff, or new
  invocation requires a fresh approval.
* Other unknown fields and wrongly-typed fields fail with `400 validation_error`. Unknown
  fields are rejected, never ignored, so a flag cannot look enforced when it is not.
* Each coordination is a durable mission. Its id is the `coordination_id` in the
  response; an optional `coordination_id` in the request selects that durable graph for
  resume. Terminal missions are eligible for the configured scheduler's retention prune
  (30 days by default, every 30 ticks); there is no HTTP prune endpoint. Library callers
  can also invoke `MissionStore.prune` directly.

Response: `200` when every step succeeded, `409` otherwise. Both carry:

```json
{
  "coordination_id": "coord_…",
  "supervisor_id": "supervisor",
  "succeeded": false,
  "failed_steps": ["leak"],
  "cancelled_steps": [],
  "expired_steps": [],
  "side_effect_steps": [],
  "waiting_steps": [],
  "duration_seconds": 0.01,
  "results": {
    "leak": {
      "agent_id": "none",
      "state": "failed",
      "succeeded": false,
      "verified": false,
      "attempts": 0,
      "error_code": "invalid_payload",
      "error": "…",
      "side_effects_possible": false
    }
  }
}
```

`results` never includes worker output or prompts. `side_effects_possible: true`
means a worker may have acted and the outcome is not confirmed; such steps are
never re-run automatically.


* `decision_policy` (optional) — an evidence and consensus policy: `min_specialists`,
  `min_voters`, `threshold`, `min_sources_per_key`, `min_quality`, `require_all_specialists`,
  `required_keys`, `research_capability`, `research_tool`, `max_research_rounds`,
  `research_requires_approval`. Unknown keys and invalid values return `400 validation_error`
  before any worker runs. Without it, `AGENT_CORE_DECISION_ENABLED` supplies defaults. When neither
  applies, the response reports `decision_status: not_evaluated` and `consensus_validated: false`.
* Response, when a policy applies: `decision_status: evaluated`, `consensus_validated: true`,
  `decision_policy_source` (`request` or `configured`), and `decision`, which includes `verdict`,
  `accepted`, `conclusion`, `conflicts`, `unsupported`, `abstentions`, `missing_specialists`,
  `voter_clusters`, `policy`, `decision_id`, `coordination_id`, and `trace_id`. A decision that is not
  accepted returns `409` with `succeeded: false`. The decision is never reported as accepted unless
  the policy was met.
* `review_policy` (optional) — an independent review gate on the decision. It needs a
  `decision_policy` (request or configured) and a `review_tool`, otherwise `400 validation_error`
  before any worker runs. Fields: `kinds` (`code`, `research`, `reasoning`, `security`, `factual`,
  `output_quality`; at most 6), `reviewers_per_kind` (1–5), `quorum` (≤ `reviewers_per_kind`),
  `approval_threshold` (in (0.5, 1.0]), `max_source_overlap` (in (0, 1]), `reviewer_capability`,
  `review_tool` (a registered tool the reviewers are granted), `max_resolution_rounds` (0–3), and
  `reviewer_weights` (agent id → positive weight). Unknown or invalid fields are refused.
* Reviewers are chosen from agents with `reviewer_capability`. A subject's own agents are never
  reviewers, and each review slot gets a different reviewer where one exists. A reviewer whose
  report copies the subject's sources, duplicates another reviewer, or is about another conclusion is
  excluded with a recorded reason. Correlated reviewers count as one vote.
* Response additions: `review_status` (`approved`, `rejected`, `disputed`, `no_quorum`, or
  `not_reviewed`), `consensus_accepted` (the consensus verdict before review), and
  `decision.review`, which holds the review verdict, excluded reports with reasons, clusters,
  dissent, and `resolution_rounds`. A decision is accepted only when consensus and review both
  accept it. A review that is disputed, rejected, or without quorum returns `409`, and the trace
  shows the unresolved claim keys.

### `GET /v1/supervisor/roster` — operator only

Returns `{"agents": [...]}`: `agent_id`, `role`, `health`, `capabilities`,
`max_concurrent`, `in_flight`, `successes`, `failures`, `mean_latency_seconds`.
Prompts, memory, and credentials are not included.

Both routes use the `supervisor:coordinate` scope for scoped tokens and the
operator key for operator access.

## Deep Integration Endpoints

| Method | Path | Auth | Description |
| :--- | :--- | :--- | :--- |
| `POST` | `/v1/tokens` | Operator | Issue a scoped HMAC-SHA256 agent token |
| `POST` | `/v1/tokens/revoke` | Operator | Revoke a token or JTI; persistent installations store only a SHA-256 digest |
| `GET` | `/v1/tokens/revocations` | Operator | List redacted revocation audit entries |
| `POST` | `/v1/goals` | Bearer | Create a reasoning goal |
| `GET` | `/v1/goals` | Bearer | List reasoning goals (paginated) |
| `POST` | `/v1/goals/{goal_id}/plan` | Bearer | Generate and optionally execute a reasoning plan |
| `POST` | `/v1/plans` | Bearer | Create a verified multi-step plan (`reasoning:write`) |
| `GET` | `/v1/plans` | Bearer | List plans (paginated; owner-scoped for agent tokens) |
| `GET` | `/v1/plans/{plan_id}` | Bearer | Read a plan with revisions and verification report |
| `POST` | `/v1/plans/{plan_id}/execute` | Bearer | Materialize and run a plan through the task runtime |
| `POST` | `/v1/plans/{plan_id}/revise` | Bearer | Replace a plan's steps with a new revision (bounded) |
| `GET` | `/v1/plans/{plan_id}/graph` | Bearer | Inspect DAG order, batches, and critical path |
| `GET` | `/v1/plans/{plan_id}/steps` | Bearer | Read durable per-step execution state |
| `POST` | `/v1/plans/{plan_id}/replan` | Bearer | Replan the failed subgraph within bounded revisions |
| `POST` | `/v1/plans/{plan_id}/recover` | Bearer | Recover interrupted plan tasks after a restart |
| `POST` | `/v1/plans/{plan_id}/cancel` | Bearer | Cancel an active plan and its task |
| `POST` | `/v1/workflows` | Bearer | Execute a tool-step workflow via `TaskService` |
| `GET` | `/v1/workflows` | Bearer | List persisted workflows (paginated) |
| `POST` | `/v1/workflows/{workflow_id}/cancel` | Bearer | Request cancellation of an active workflow |
| `POST` | `/v1/supervisor/coordinate` | Operator | Delegate a dependency graph of steps via `SupervisorAgent` (see [Multi-agent coordination](#multi-agent-coordination)) |
| `GET` | `/v1/supervisor/roster` | Operator | Non-sensitive worker roster: health, capabilities, capacity, success/failure counts |
| `GET` | `/v1/evaluation/report` | Bearer | Run behavioral `SystemEvaluator` report |
| `PUT` | `/v1/budget/scopes/{scope_key}` | Operator | Create or replace a hard budget limit for one scope (`agent:`, `task:`, `role:`, `supervisor:`, `coordination:`, `mission:`, `provider:`); requires `reason`; audited |
| `GET` | `/v1/budget/report` | Operator | Scoped budget and cost report: exact decimal cost, per scope and per provider/model, provider-reported vs estimated vs unknown usage, warnings and exhaustion |
| `POST` | `/v1/budget/reset` | Operator | Clear the provider budget ledger (`{"confirm": true}`) |

Token-authenticated requests: `POST /v1/tokens` is the only way to obtain a
scoped agent token. `POST /v1/tasks/{task_id}/execute` and
`POST /v1/tasks/{task_id}/resume` require the `agent:run` scope; operator
routes reject a scoped token even when it carries `operator:admin`.

## Missions and worker reports (Mission 5)

Full lifecycle, failure semantics, and limitations are in
[`MISSION_WORKERS.md`](MISSION_WORKERS.md). Operator endpoints need `X-Operator-Key`.
Worker endpoints need an agent token from `POST /v1/tokens` with `scopes: ["mission:work"]`.

### `POST /v1/missions` — operator only

Create a mission. Steps are stored durably, and nothing runs yet. `requires_approval` and
`allowed_handoffs` are accepted here and on `POST /v1/supervisor/coordinate`; both routes
use the same durable approval gate.

```json
{"steps": [
  {"step_id": "a", "required_capability": "deploy", "idempotent": true,
   "allowed_handoffs": ["review"]},
  {"step_id": "b", "required_capability": "deploy", "depends_on": ["a"],
   "requires_approval": true}
]}
```

Returns `201` with `mission_id`, `status`, and per-step `assignment_state`.

### `GET /v1/missions/{mission_id}` — operator only

Mission status, version, and each step's latest assignment state and agent.

### `POST /v1/missions/{mission_id}/run` — operator only

Advance the mission once. Dispatches ready steps, applies worker results, delivers answered
clarifications, applies approved handoffs, and pauses on approval or worker wait. Body:
optional `{"deadline_seconds": n}`. Returns `200` with `mission`, `succeeded`,
`waiting_steps`, `failed_steps` (includes waiting steps, as `coordinate` does), and
`results` (`state`, `error_code`, `error`, `output` for succeeded steps). A `409` means the mission
has already finished.

### `POST /v1/missions/{mission_id}/cancel` — operator only

Cancel the mission, every open, answered, or accepted request in it, and every
still-unconsumed approval attached to its gate task. Consumed approvals and
terminal mission state are not rewritten.

### `GET /v1/missions/{mission_id}/requests?kind=assignment|clarification|handoff` — operator only

Requests of the mission, in creation order. Payloads are included for the operator;
worker `output` is not.

### `GET /v1/missions/{mission_id}/requests/{request_id}/history` — operator only

Append-only state history: `seq`, `from_state`, `to_state`, `actor`, `detail`, `created_at`.

### `POST /v1/missions/{mission_id}/requests/{request_id}/answer` — operator only

Answer an open clarification: `{"answer": "text"}`. The answer is applied on the next `run`.
`409` if the clarification is not open (for example, expired or cancelled).

### `POST /v1/missions/{mission_id}/requests/{request_id}/cancel` — operator only

Cancel an open or answered clarification, or an accepted handoff. Body: optional `{"reason"}`.

### `GET /v1/missions/{mission_id}/steps/{step_id}/assignment` — worker

Returns the caller's own open or latest assignment for this step and its clarification (if
any). `403` if the step is not assigned to the calling agent or if a gated assignment no
longer has valid durable approval binding.

### `POST /v1/missions/{mission_id}/steps/{step_id}/result` — worker

```json
{"correlation_id": "r-1", "outcome": "succeeded", "output": "deployed"}
```

`outcome` is `succeeded` (requires non-empty `output`) or `failed` (optional `error`). Returns
`201`, or `200` with `replayed: true` for a repeated `correlation_id` and identical body.
`409` if a clarification or handoff is open for the step.

### `POST /v1/missions/{mission_id}/steps/{step_id}/clarifications` — worker

```json
{"correlation_id": "q-1", "question": "which region?"}
```

Pauses the step. Returns `201` (or `200` with `replayed`). `409` if one is already open.

### `POST /v1/missions/{mission_id}/steps/{step_id}/handoffs` — worker

```json
{"correlation_id": "h-1", "capability": "review", "reason": "needs a second look"}
```

`capability` must be listed in the step's `allowed_handoffs` (`403` otherwise) and must be
registered (`400`). The worker never names an agent. A loop returns `409` with
`details.reason: "loop"`. The Supervisor picks the recipient on the next `run`.

### `POST /v1/missions/{mission_id}/steps/{step_id}/heartbeat` — worker

Renews the lease on the step's open assignment and returns the new `lease_expires_at`. Only the
assigned worker may renew (`403` otherwise). The current assignment, its exact approval
binding, and its lease are revalidated before renewal. A lease that has already lapsed is
refused (`409`): the worker has lost the step and must not keep acting on it. The lease
length is `AGENT_CORE_MISSION_WORKER_LEASE_SECONDS`.

### `GET /v1/mission-scheduler` — operator only

Scheduler state for one process: whether it is running, its queue depth, counters (advanced,
failed, quarantined, leases expired, takeovers, reservations quarantined, pruned missions),
the last prune, and worker health per agent. Read-only.

### `GET /v1/missions/report` — operator only

Read-only operational report. Query: optional `window_seconds` (60 to 31536000, default
86400), which bounds the outcome and request counts by `updated_at`.

Returns `missions` (total, `by_status` for `active`, `completed`, `failed`, `cancelled`,
`needs_reconciliation`, `success_ratio` and `failure_ratio` over terminal missions only, and
`needs_reconciliation`), `requests` (counts by `kind.state`), `workers` (tracked workers,
lease expiries, heartbeats), `queue` and `counters` (the live scheduler view, the same data as
`GET /v1/mission-scheduler`), and `spend`.

`spend` is the budget ledger's own report, taken unchanged, with `available: true`. When no
budget ledger is configured it is `{"available": false, "reason": ...}` and the operational
counts are still returned. Counts describe state only; the report returns no identifiers or
payloads.

### `GET /v1/approvals/{approval_id}/history`

Every state change of one approval, from the persisted event log. Request, decision, and state
change events carry `binding_sha256` when a canonical binding exists. Assignment request history
also records `approval_id` and `approval_binding_sha256`; consumption tokens are never recorded
in API responses or event payloads.

### `POST /v1/approvals/{approval_id}/cancel` — operator only

Cancel one pending approval. Body: optional `{"reason"}`. A decided, consumed, or expired
approval is never rewritten; the call returns `409`. Use `revoke` for an approved but
unconsumed approval.

### `POST /v1/approvals/{approval_id}/revoke` — operator only

Revoke a pending or approved-but-unconsumed approval. Body: optional `{"reason"}`. The
resulting `revoked` state cannot be consumed or decided again.

### `POST /v1/approvals/expire` — operator only

Expire every pending or approved approval past its deadline. Returns `{"expired": n}`.


## Peer collaboration (Mission 4)

Agents collaborate only inside a persisted **conversation**. The Supervisor opens it with named
participants, a turn budget, and an optional deadline. Participants exchange peer messages in
it. Every route below is bounded by the participant rule: a non-participant gets `403` whether or
not the conversation exists, so the response cannot be used to probe for ids. The bus
(`AgentMessageBus`, backed by `ConversationStore`) enforces participation, open state, deadline,
turn budget, per-sender rate limit, payload size, and idempotency. The routes add authentication,
scope, and the artifact lifecycle.

Scopes: `conversation:read`, `conversation:write`, `artifact:read`, `artifact:share`, and
`supervisor:coordinate` (open and close conversations). Agent tokens need the scope; the operator
bearer has all of them.

Message statuses on the conversation path: `stored` (accepted; the recipient reads it from the
transcript), `denied` (refused; visible only to its sender), `expired` (past its deadline; visible
only to its sender), `duplicate` on the bus only (the HTTP `replayed` flag reports a repeated
`message_id`).

### `POST /v1/conversations` — supervisor

```json
{"participants": ["agent-a", "agent-b"], "max_turns": 12, "deadline_at": "2027-01-01T00:00:00Z"}
```

Returns `201` with `conversation`. At least two participants. Only the supervisor may open one
(the bus checks the caller id, not the route).

### `GET /v1/conversations/{conversation_id}`

Participant or supervisor. Returns the metadata and turn counts. Non-participant: `403`.

### `POST /v1/conversations/{conversation_id}/close` — supervisor

Body: optional `{"reason"}`. Closed conversations refuse further messages. Closing also revokes
every artifact grant made for the conversation's handoffs. Returns `closed` and
`artifact_grants_revoked`.

### `POST /v1/conversations/{conversation_id}/messages` — participant agent (`conversation:write`)

```json
{"recipient_id": "agent-b", "message_type": "request", "correlation_id": "c-1",
 "message_id": "m-1", "payload": {"text": "check X"}}
```

`message_type` is one of `request`, `reply`, `proposal`, `review`, `disagreement`,
`collaboration`. A handoff uses its own route. `correlation_id` is required (1–128 characters of
`A-Z a-z 0-9 . _ : -`). `message_id` is an idempotency key unique per sender. Repeating it returns
the stored outcome with `replayed: true`. Payloads are JSON objects, up to 64 KiB. The bus rate
limit is 120 messages per sender per minute by default; a refusal is `403` with code
`delegation_error`. Returns `201` with `message`, `status`, `replayed`, and `reply` when the
recipient answers in-process.

### `GET /v1/conversations/{conversation_id}/messages`

Participant or supervisor. The delivered transcript, oldest first. Refused and expired attempts
are excluded.

### `POST /v1/conversations/{conversation_id}/handoffs` — participant agent (`conversation:write`)

```json
{"recipient_id": "agent-b", "summary": "write the report", "correlation_id": "h-1",
 "artifact_ids": ["art_..."], "memory_refs": []}
```

Transfers the conversation to `recipient_id`, who must be a participant. The sender must be able
to read every artifact it names; the recipient then gets a read grant that ends at the earlier of
one hour or the conversation deadline, and ends when the conversation closes. Shared-memory
references are checked against the sender's namespace membership and carried in the payload; they
grant nothing. If the handoff message is refused, the grants made for it are revoked. Returns
`201` with the `HANDOFF` message and `artifact_grants`.

### `POST /v1/artifacts/{artifact_id}/grants` — producer agent or operator (`artifact:share`)

```json
{"agent_id": "agent-b", "expires_at": "2027-01-01T00:00:00Z", "scope_id": "optional"}
```

Only the producer or the operator may grant. `expires_at` must be in the future. Returns `201`.

### `DELETE /v1/artifacts/{artifact_id}/grants/{agent_id}` — producer agent or operator (`artifact:share`)

Revokes one grant. Returns `{"revoked": true|false}`.

### `GET /v1/artifacts/{artifact_id}` — producer, unexpired grantee, or operator (`artifact:read`)

Returns the artifact reference (id, digest, size, media type, producer, mission).

### `GET /v1/artifacts/{artifact_id}/content` — producer, unexpired grantee, or operator (`artifact:read`)

Returns the reference and `content_base64`. The digest is verified before anything is returned.

### Agent token restrictions (Mission 5)

- `POST /v1/agents` and `POST /v1/agents/{id}/status` refuse scoped agent tokens with 403
  `permission_denied` (`details.reason = agent_token_not_allowed`). The static operator bearer is still accepted.
- Any scoped agent token whose agent is `suspended` or `archived` is refused with 403
  `permission_denied` (`details.reason = agent_inactive`), whatever scopes the token carries.
- `POST /v1/tokens` records an `agent.token_issued` audit event (agent, scopes, TTL). The token is never recorded.
- `POST /v1/missions/{id}/steps/{step}/result`: a worker that did not take the assignment is refused with 403
  `not_assigned_agent`, even when it presents a known `correlation_id`. Replays are served only to the owner.
