# HTTP API reference (`/v1`)

Base URL: `http://127.0.0.1:8430` (configurable via `AGENT_CORE_API_HOST` /
`AGENT_CORE_API_PORT`). All bodies are JSON. The endpoint inventory is also
served at `GET /v1/docs`.

## Authentication

| Surface | Requirement |
|---|---|
| `GET /`, `GET /v1/health`, `GET /v1/version` | public (no token) |
| everything else | `Authorization: Bearer <AGENT_CORE_API_TOKEN>` when a token is configured |
| `PUT /v1/agents/{id}/permissions`, `POST /v1/approvals/{id}/decision` | **also** `X-Operator-Key: <AGENT_CORE_OPERATOR_KEY>`; disabled (401) when the operator key is unset |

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
| 409 | `conflict`, `invalid_transition`, `duplicate_execution`, `approval_required`, `approval_rejected`, `approval_expired` | state conflicts; concurrent decision/transition races surface as `409 conflict` |
| 413 | `body_too_large` | body exceeds `AGENT_CORE_MAX_BODY_BYTES` (256 KiB default) |
| 500 | `internal_error` | unexpected; details logged server-side only, never returned |
| 502 | `tool_execution_failed` | reserved for tool runtime errors surfaced as exceptions |
| 503 | `*` | `/v1/health` when a check is failing |

`ValidationError` details include `path`/`field`/`reason` so clients can fix
the request without guessing. Task-level failures are **not** HTTP errors:
`POST /v1/tasks/{id}/execute` returns 200 with `task.status = "failed"` and
`task.error = {code, message}`. Judge task success on `task.status`.

### Health

`GET /v1/health` (public) → `200` when every check is ok/degraded, `503` if
any check is failing:

```json
{"status": "ok", "version": "0.1.0", "api": "v1",
 "checks": [{"name": "database", "status": "ok", "detail": "0 agent(s)"},
            {"name": "tool_registry", "status": "ok", "detail": "5 tool(s) registered"}]}
```

`GET /v1/version` → `{"name": "self-agent-core", "version": "0.1.0", "api": "v1"}`.
`GET /v1/docs` → endpoint inventory. `GET /v1/config` → effective config with
secrets reduced to presence flags.

## Agents

### `POST /v1/agents` — register

```json
{"name": "research-agent", "description": "optional", "version": "0.1.0",
 "capabilities": ["echo", "arithmetic"],
 "allowed_tools": ["echo", "math.evaluate"],
 "max_tool_calls_per_task": 10, "metadata": {}, "activate": true}
```

- `name`: `^[a-z0-9][a-z0-9_-]{0,63}$`, unique. `version`: `^[0-9A-Za-z][0-9A-Za-z.+-]{0,31}$`.
- `allowed_tools`: **default empty = deny all**. Every listed tool must exist
  in the registry (`404 tool_not_registered` otherwise).
- `max_tool_calls_per_task`: 0..1000, default 10.
- `activate=true` transitions `registered → ready`; `false` leaves it
  `registered` (cannot open sessions until activated).

→ `201 {"agent": {...}}`. Duplicate name → `409 conflict`.

### `GET /v1/agents` · `GET /v1/agents/{agent_id}`

→ `200 {"agents": [...], "count": n}` · `200 {"agent": {...}}`.
Unknown id → `404 not_found`.

### `GET /v1/agents/{agent_id}/configuration`

→ `200`:

```json
{"agent": {...},
 "effective_permissions": {"allowed_tools": ["echo", "math.evaluate"],
                           "max_tool_calls_per_task": 10, "default_policy": "deny"},
 "tool_schemas": [{"name": "echo", "description": "...", "input_schema": {...},
                   "output_schema": {...}, "sensitive": false, "version": "1.0", "tags": ["mock","safe"]}]}
```

`tool_schemas` lists only granted tools.

### `POST /v1/agents/{agent_id}/status` — lifecycle transition

Body `{"status": "suspended", "reason": "optional"}`. Valid transitions per
[LIFECYCLE.md](LIFECYCLE.md). Invalid → `409 invalid_transition`.

### `PUT /v1/agents/{agent_id}/permissions` — operator only

Header `X-Operator-Key` required. Body
`{"allowed_tools": ["echo"], "max_tool_calls_per_task": 5}` (the second is
optional). Replaces the allowlist wholesale; unknown tools → `404
tool_not_registered`. Emits `agent.permissions_changed`. **There is no agent
endpoint that calls this** — an agent cannot grant itself tools.

## Sessions

### `POST /v1/sessions`

`{"agent_id": "agt_…", "title": "optional ≤200 chars", "metadata": {}}` →
`201 {"session": {...}}` with `status = "created"`.
Unknown agent → 404. Suspended/archived agent → 409.

### `GET /v1/sessions?agent_id=…` · `GET /v1/sessions/{session_id}`

### `POST /v1/sessions/{session_id}/{activate|idle|close|fail}`

Optional body `{"reason": "..."}` → `200 {"session": {...}}`. Invalid
transition → `409 invalid_transition`. `close`/`fail` set `ended_at`.

## Tasks

### `POST /v1/tasks`

```json
{"agent_id": "agt_…", "session_id": "ses_…", "title": "≤200 chars",
 "input": {"tool": "echo", "arguments": {"message": "hi"}},
 "metadata": {}}
```

**Task input plan contract** (validated at creation; malformed → 400):

- single step: `{"tool": "<name>", "arguments": {...}}` (`arguments` defaults to `{}`)
- multi step: `{"steps": [{"tool": "...", "arguments": {...}}, ...]}` — 1..20 steps
- unknown keys at either level → 400; `tool` must be a non-empty string.

The session must belong to the agent, be open (not `closed`/`failed`), and the
agent must not be `suspended`/`archived` (→ 409). Task starts in `created`
and the creation transition is recorded.

→ `201 {"task": {...}}`.

### `GET /v1/tasks?agent_id=…&session_id=…` · `GET /v1/tasks/{task_id}`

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
 "approvals": [{"id": "apr_…", "tool_name": "mock.publish_report", "status": "approved", ...}]}
```

### `POST /v1/tasks/{task_id}/execute`

Enqueues the task if it is `created`, then executes it. Idempotent for
`waiting_approval` (returns the same `pending_approval_id`). For `running`
(another worker) or terminal tasks → `409 duplicate_execution`.

→ `200`:

```json
{"task": {"status": "succeeded", "result": {"steps_executed": 1, "outputs": [{"message": "hi"}]}, ...},
 "completed": true,
 "tool_executions": [...],
 "pending_approval_id": null}
```

For a sensitive tool the response is `task.status = "waiting_approval"`,
`completed = false`, `pending_approval_id = "apr_…"`.

**Repeated sensitive calls.** Every sensitive tool invocation needs its own
approval. If a task plan calls the same sensitive tool twice, the first call
consumes the first approval (`status = "consumed"`) and the second call returns
another `waiting_approval` with a **new** `pending_approval_id`. A consumed
approval neither authorizes the second call nor blocks a new approval request.
An approval is also bound to the exact arguments that were requested: an
approval for `{"title": "A"}` never authorizes a call with `{"title": "B"}`.

### `POST /v1/tasks/{task_id}/resume`

Resumes a `waiting_approval` task after its approval was decided. Still
pending → `200` with the same pending approval; approved → executes the step
(and either finishes or parks again for a subsequent sensitive step);
rejected/expired → task fails with `permission_denied`.
Not waiting → `409 duplicate_execution`. A task with no remaining steps (for
example after a rejection on the final step) also returns
`409 duplicate_execution` rather than re-failing.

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

## Approvals

### `GET /v1/approvals?task_id=…&status=…` · `GET /v1/approvals/{approval_id}`

Reading lazily expires overdue pending approvals.

### `POST /v1/approvals/{approval_id}/decision` — operator only

Header `X-Operator-Key` required. Body `{"approve": true|false, "reason": "..."}`.
→ `200 {"approval": {... status: "approved"|"rejected", "decided_by": "operator"}}`.
Already decided → `409 conflict`; expired → `409 approval_expired`. The decision
is an atomic compare-and-set from `pending`: of several concurrent decisions on
one approval exactly one succeeds and the others receive `409 conflict`.
`rejected`, `cancelled`, `expired` and `consumed` approvals are immutable.

## Tools, Events, Traces

- `GET /v1/tools` → `200 {"tools": [ToolSpec...], "count": n}`
- `GET /v1/tools/{name}` → `200 {"tool": ToolSpec}` / `404 not_found`
- `GET /v1/events?aggregate_id=…&type=…&limit=…` → append-only event log
- `GET /v1/traces?limit=…` → recent in-memory spans (trace_id, name, duration_ms, attributes)

## Built-in tools and their schemas

| Tool | Sensitive | Input schema | Output |
|---|---|---|---|
| `echo` | no | `{message: string(1..2000)}` | `{message}` |
| `time.now` | no | `{}` | `{utc: ISO-8601}` |
| `math.evaluate` | no | `{expression: string(1..256)}` — `+ - * / // % **`, parentheses, numbers | `{result: number}` |
| `text.summarize` | no | `{text: string(1..10000), max_words?: int(1..100)}` | `{words, characters, preview}` |
| `mock.publish_report` | **yes** | `{title: string(1..200), body: string(1..5000), channel?: enum(mock-email, mock-slack, mock-webhook)}` | `{published, channel, title, body_length, simulated, task_id}` |

All schemas reject unknown properties. `math.evaluate` parses with `ast` and
allows only numeric literals and arithmetic operators — no names, calls,
attributes, subscripting or comprehensions; exponent/base/result magnitudes are
bounded; division by zero is a structured error.

## Tool result / error contract

```json
{"ok": true,  "output": {...}, "error": null}
{"ok": false, "output": null, "error": {"code": "division_by_zero", "message": "...", "details": {...}}}
```

Tools never raise across the interface. Failure codes emitted by the registry:
`invalid_arguments` (schema validation), `internal_tool_error` (unexpected
exception; message not leaked), plus any `ToolError` code a tool raises.
