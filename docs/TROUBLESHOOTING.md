# Troubleshooting guide

Common problems when configuring or running the runtime, its model router
and providers, how to diagnose them, and what the runtime is actually doing.

## Quick diagnosis checklist

1. `GET /v1/health` — is `model_providers` `ok` or `degraded`? The detail
   shows how many providers are available.
2. `GET /v1/providers` — per-provider public config, health (`status`,
   `available`, `unavailable_reason`, failure counts, cooldown), and models.
3. `POST /v1/models/route` with `{"provider": ..., "model": ...}` — dry-run the
   routing decision; the response explains each candidate's compatibility and
   reasons. No provider is called.
4. `GET /v1/tasks/{id}/history` — inspect `model_invocations` (status, error
   code/classification, attempts/retries, routing explanation) and `proposals`.
5. Server logs — structured JSON: `router.decision`, `router.retry`,
   `router.provider_failure`, `model.context_built`, `model.request_failed`,
   `model.routing_failed`; at DEBUG level the Anthropic provider also emits
   `provider.request` (provider/model/request id/message and tool counts — no
   prompt content, no headers). Prompt content is not logged.
6. `GET /v1/diagnostics` — one call for the instance: `status`, database,
   stuck tasks, worker, provider health and recent errors; `GET /v1/metrics`
   for counters, `GET /v1/agents/{id}/health` for one agent. See
   [`OBSERVABILITY.md`](OBSERVABILITY.md).

## Task fails with `no_compatible_provider`

The router found no usable candidate.

- **No provider registered.** By default a `mock` provider is registered. If
  you set `AGENT_CORE_MODEL_PROVIDER=anthropic` without
  `AGENT_CORE_ANTHROPIC_API_KEY`, no anthropic provider exists, so routing
  fails. Check `GET /v1/providers`.
- **Unknown model/provider name.** The requested model must exist on a
  registered provider with that exact name. See `GET /v1/models`.
- **Provider unavailable.** Disabled, missing credentials, or in a failure
  cooldown. `GET /v1/providers` shows `unavailable_reason`:
  - `disabled_by_configuration` — `AGENT_CORE_ANTHROPIC_ENABLED=false`;
  - `missing_credentials` — API key not set;
  - `cooldown_after_failures` — repeated failures tripped the cooldown; fix
    the underlying issue and wait for `cooldown_until`, or reset health.
- **No fallback configured.** Without `AGENT_CORE_PROVIDER_FALLBACKS`, an
  unavailable primary is an error by design (no silent substitution).

Inspect `details.candidates` on the failed invocation (or the error body) for
the exact per-candidate reasons.

## Task fails with `unsupported_capability`

A model exists for a candidate but lacks a required capability. The error
details list `missing_capability:streaming`, `missing_capability:tool_calls`,
`missing_capability:structured_output`, `missing_capability:max_context_tokens`,
or `max_output_tokens_exceeds_model_limit`.

- Streaming task on a non-streaming model: `AGENT_CORE_MODEL_STREAMING=true`
  requests streaming; pick a streaming-capable model (e.g. `mock-fast`, not
  `mock-basic`), or disable streaming.
- Output cap too high: `AGENT_CORE_MODEL_MAX_OUTPUT_TOKENS` (or the task's
  `max_output_tokens`) exceeds the model's limit (e.g. `mock-basic` allows
  256; `mock-fast` 1024; `mock-large` 4096).
- Tool calls required (the agent has granted tools) but the model doesn't
  support them: use a tool-capable model.

## Task fails with `budget_exceeded`

The provider budget ledger (`AGENT_CORE_BUDGET_MAX_TOKENS`,
`AGENT_CORE_BUDGET_MAX_COST_USD`) refused the call, or
`AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING=true` refused a call to a model
without pricing metadata. Inspect `GET /v1/diagnostics` → `budget`
(`used_tokens`, `reserved_tokens`, `remaining_tokens`/`remaining_cost_usd`,
`unknown_cost_requests`, `active_reservations`) and `GET /v1/config` →
`budget`. Raise the ceiling, declare pricing for the model, or — for budget
rollover — clear the ledger as operator with `POST /v1/budget/reset` and
`{"confirm": true}` (audited as `budget.reset`). The task error is not
retried; a task with attempts remaining still consumes none of them.

## Task fails with `context_overflow`

The prompt/history did not fit the context budget.

- Lower history or raise `AGENT_CORE_CONTEXT_MAX_TOKENS` (default 8000).
- Choose a truncation strategy: `drop_oldest` (default), `drop_oldest_user`
  (preserve newest user message), or `error` (never truncate; surface
  overflow). `AGENT_CORE_CONTEXT_TRUNCATION=error` makes overflow explicit
  rather than dropping history.
- A single message larger than the remaining budget always overflows — the
  runtime refuses to send an oversized prompt. Shorten the prompt or raise the
  budget.
- A large system prompt or many tool schemas count against the budget too
  (`fixed_tokens > prompt_budget` in the error details).

## Model task stays `waiting_approval`

That is correct for a **sensitive** tool proposal: nothing executes until an
operator decides. Check `GET /v1/tasks/{id}/history` (`proposals` shows
`awaiting_approval` with an `approval_id`) and `GET /v1/approvals?task_id=…`.
Decide with `POST /v1/approvals/{id}/decision` (`X-Operator-Key` required;
`{"approve": true}`), then `POST /v1/tasks/{id}/resume`. If the operator key is
not configured, decisions are disabled (401/403) — set
`AGENT_CORE_OPERATOR_KEY`.

Common mistakes:

- Approving an approval created for **different arguments** does not authorize
  a new call: approvals are bound to exact arguments. A mismatch triggers a
  fresh approval request rather than execution.
- A **consumed** approval is single-use; a second sensitive call needs a new
  approval.

## Task fails with `permission_denied`

The model proposed a tool that is not granted to the agent, or an approval was
rejected/expired/cancelled. The proposal history shows `denied` (or `rejected`)
and a denial is recorded as a failed `ToolExecution`. Grants are operator-only
(`PUT /v1/agents/{id}/permissions`); the model can never grant itself tool
access. Note: models are only *advertised* the agent's granted tools, but this
check is enforced again at execution time regardless.

## Anthropic provider: auth / rate limit / unavailable

Normalized error codes on the task and in `model_invocations.error_code`:

- `provider_authentication_failed` — 401/403 or missing key. Check
  `AGENT_CORE_ANTHROPIC_API_KEY`. Not retried (but fallback-eligible if
  configured).
- `provider_rate_limited` — 429. Retried with backoff honoring `Retry-After`
  up to the retry limit; check quota.
- `provider_timeout` — request exceeded `AGENT_CORE_MODEL_TIMEOUT_SECONDS`
  (or upstream 408/504). Retried; raise the timeout or retry count if needed.
- `provider_unavailable` — 5xx/529 or connection failure. Retried then fails;
  check the Anthropic status page or base URL (`AGENT_CORE_ANTHROPIC_BASE_URL`).
- `provider_invalid_request` — 400/404/422. Not retried, not fallback-eligible
  (the request itself is wrong — e.g. unknown model name or over the model's
  context window).
- `provider_invalid_response` — the provider returned something unparseable;
  fallback-eligible but not retried.
- `provider_stream_interrupted` — failure after partial streamed output. Not
  retried (partial output is never duplicated).

## Gemini provider: auth / rate limit / unavailable / invalid model

- **Auth (`provider_authentication_failed`)**: check `GEMINI_API_KEY` is set
  in the process environment and valid. Google rejects *unrestricted standard*
  keys for the Gemini API — restrict an old `AIza…` key to the Gemini API or
  create a new auth key (`AQ.…`) in Google AI Studio. An invalid-key message
  that arrives on HTTP 400 is still classified as `authentication`, and the
  key is redacted from the stored `cause`.
- **Invalid model (`provider_invalid_request`)**: the model id is not
  available to your key or is misspelled. This provider never substitutes a
  model. Check `available_model_names()` (read-only `GET /v1beta/models`) and
  set `AGENT_CORE_GEMINI_MODELS` / `AGENT_CORE_MODEL` to an available id.
- **Rate limit (`provider_rate_limited`, HTTP 429 / `RESOURCE_EXHAUSTED`)**:
  quota exhausted; wait `retry_after_seconds` or inspect your AI Studio
  quota.
- **Empty text with `finish_reason: length`**: `maxOutputTokens` was spent on
  thinking tokens; raise `max_output_tokens` or set
  `AGENT_CORE_GEMINI_THINKING_LEVEL=low`.
- **Real Gemini tests all skipped**: both `GEMINI_API_KEY` and
  `AGENT_CORE_REAL_GEMINI_TESTS=1` are required; see
  [`GEMINI.md`](GEMINI.md).

## Streaming issues

- Streaming with a non-streaming model fails with `unsupported_capability`.
- A stream failure after partial output raises `provider_stream_interrupted`
  and is not retried.
- A stream failure **before** any chunk falls back to the next compatible
  candidate when the error is fallback-eligible (the router logs
  `router.stream_fallback`; `RoutedStream.attempts` / `decision.source` show
  it). A failure after partial output raises `provider_stream_interrupted` and
  is never rerouted — check provider health and retry the task, or set
  `AGENT_CORE_MODEL_STREAMING=false` to use `generate()`.

## Provider shows `unavailable` (cooldown)

Repeated failures (default threshold 3) put a provider into a cooldown window
(default 30s). Wait for `cooldown_until`, or reset health (operator action in
code: `registry.reset_health(name)`). A single success clears consecutive
failures and any cooldown.

## Configuration errors at startup

`ConfigError` names the offending environment variable, e.g.
`AGENT_CORE_MODEL_TIMEOUT_SECONDS must be in (0, 600]`,
`AGENT_CORE_PROVIDER_FALLBACKS entries must be 'provider:model'`,
`AGENT_CORE_MODEL_STREAMING must be a boolean (true/false)`. See
[`CONFIGURATION.md`](CONFIGURATION.md) for bounds. `build_container` validates
configuration and provider env values; misconfiguration fails fast.

## `/v1/providers` shows no `api_key` (or missing provider)

Expected. Secrets are never returned — only `api_key_configured`.
`GET /v1/providers` returning an empty list means no provider is registered
(e.g. mock default disabled and no Anthropic key). `GET /v1/config` exposes
non-secret routing/context settings only.

## The model "wants" to call a tool but the task stops after one model call

Phase 2 has **no autonomous loop**: the model is called once per task; tool
results are recorded in the transcript and are available to a *subsequent*
task in the same session, but not fed back within the same task. This is
intentional scope, not a bug.

## Logs contain routing decisions but no prompt text

By design: prompt content is never logged by default, and invocation metadata
never stores prompt/response text or credentials. Routing/context logs contain
ids, counts, token estimates, provider/model names and explanations only.

## Task is `retry_scheduled` and not running

The last attempt failed with a retryable error and `max_attempts` allows
another attempt. `GET /v1/tasks/{id}` shows `attempt`, `max_attempts`,
`next_attempt_at` and the error; `GET /v1/tasks/{id}/attempts` shows every
attempt. The worker releases it when `next_attempt_at` is due
(`GET /v1/queue` → `due_retries`); `POST /v1/tasks/{id}/retry` releases it
now. If nothing picks it up, no worker is running: start
`python -m agent_core worker`, or `POST /v1/worker/start` with the operator
key. Only `task_timeout`, `tool_timeout`, `internal_tool_error`,
`runtime_error`, `interrupted`, `provider_rate_limited`, `provider_timeout`,
`provider_unavailable` and tool errors with `details.retryable = true` are
retried; a permission denial or a deterministic tool error never is.

## Task is `timed_out` or failed with `tool_timeout`

`timeout_seconds` on the task bounds the active execution time of one attempt;
`ToolSpec.timeout_seconds` bounds a single tool. A timed-out tool is contained,
not killed: it keeps running on a daemon thread and its late result is
discarded, so the tool must tolerate that (no unbounded writes). Raise the
timeout, or make the tool itself return promptly.

## Task fails with `tool_disabled`

The tool exists and may even be granted, but an operator disabled it
(`PATCH /v1/tools/{name}` with `{"enabled": false}`). The registry refuses it
before the tool body runs, so the task fails with
`task.error.code = "tool_disabled"` and is not retried. `GET /v1/tools` shows
`"enabled": false`; `GET /v1/agents/{id}/configuration` lists it under
`effective_permissions.disabled_tools`. Re-enable it with the operator key.
The state is process-local: after a restart the tool is enabled again.

A grant that names a disabled tool answers `409 tool_disabled` with
`details.tools`; `PUT /v1/agents/{id}/permissions` leaves the stored grants
unchanged in that case.

## Task fails with `invalid_output`

The tool ran and returned a result that does not match its declared
`output_schema`. `task.error.details.path` names the offending value (for
example `$.count` or `$.items[2]`); the output itself is never echoed. This is
a bug in the tool or a stale schema — fix the tool or the schema, it is a
deterministic failure and is never retried. Tools without an `output_schema`
are not checked.

## Task parks in `waiting_approval` for a tool that is not marked sensitive

The tool's risk level is `high` or `critical`. Approval is required for
`sensitive` tools **or** risk >= `high`; the approval records the level
(`risk` on the approval and in `approval.requested`). Lower the tool's risk in
its `ToolSpec` only if the tool really cannot cause harm — an extension tool is
always forced to at least `high`.

## `GET /v1/audit` returns `401` or `400`

The audit trail requires the operator key (`X-Operator-Key`); the bearer token
alone is not enough, and the endpoint is disabled when
`AGENT_CORE_OPERATOR_KEY` is unset (`operator_key_not_configured`). A `400`
with `details.field = "category"` means an unknown category — `details.allowed`
lists them; `details.field = "cursor"` means the cursor is not a non-negative
integer event id. Paging: pass `next_cursor` back as `cursor` until `has_more`
is `false`.

## Task stays `running` after a crash

The executor was terminated before finalizing. Start the dedicated worker
(`python -m agent_core worker`), which recovers orphans on its first cycle, or
call `POST /v1/tasks/recover` with the operator key and `{"confirm": true}`
after making sure no other executor is running against the database. Recovery
closes the attempt as `interrupted`, resets unfinished steps (succeeded steps
are kept), releases the agent and retries or fails the task.

## Execution is refused with `dependencies_unsatisfied` / `task_not_runnable`

`GET /v1/queue` lists blocked tasks with the reason and the unmet
dependencies. A dependency must reach `succeeded`; a cancelled or failed
dependency blocks the task permanently (create a new task instead).
`task_not_runnable` means `not_before` (or a retry backoff) is still in the
future.

## A memory tool is denied or missing

`memory.remember` and `memory.recall` are registered on the container's tool
registry, not in `make_default_registry()`, and an agent must be granted them
(`allowed_tools`). A denial shows up as `permission_denied` on the task and in
`GET /v1/events?type=memory.access_denied` with a `reason`:
`not_owner` (writing for another agent), `session_mismatch` (a session-scoped
record outside its session), `shared_requires_operator` (`shared` records are
writable only with the operator key), `no_agent_identity`. A tool call that
fails with `memory_unavailable` means the tool was constructed without a
memory service.

## Memory is not injected into a model task

The `model.context_built` log line reports `memory_records` and
`memory_tokens`. Zero records usually means nothing matches the prompt:
retrieval is lexical, so a record must share a term with the prompt (function
words do not count). Also check `AGENT_CORE_MEMORY_MAX_TOKENS` (`0` disables
injection; the section is also capped at a quarter of the prompt budget) and
`AGENT_CORE_MEMORY_RETRIEVAL_LIMIT`. Session-scoped records are only visible
inside their session, and other agents' records are never visible.

## A memory write returns `409 conflict`

`expected_version` did not match (`details.current_version` has the current
one) — re-read the record and retry. A `superseded` or `expired` record
cannot be edited. A keyed write without an explicit `on_conflict` supersedes
the previous record, which is why the old version is gone; use
`keep_existing` or `merge` when that is not wanted.

## Memory records disappeared

Retention: an agent keeps at most `AGENT_CORE_MEMORY_MAX_RECORDS_PER_AGENT`
non-shared active records; above the cap the lowest
`importance × confidence × recency` records are deleted (`memory.evicted`
events, reason `retention_cap`). Expired records become `expired` (visible in
`GET /v1/memories/{id}` and with `include_superseded=true`, hidden from
search).

## A session refuses new tasks (`session_expired`)

The session passed its `expires_at`. It is closed with reason `expired`
(`session.expired` event) and `POST /v1/tasks` answers `409` with
`details.reason = "session_expired"`. Create a new session. Expiry is lazy: it
is evaluated when a task is created, in every worker cycle and on
`POST /v1/sessions/expire` (operator key). Activity does not extend a
deadline; existing tasks of the session are not cancelled.

## Startup fails with `invalid production configuration`

`AGENT_CORE_ENV=production` requires `AGENT_CORE_API_TOKEN` and
`AGENT_CORE_OPERATOR_KEY`, and refuses `AGENT_CORE_LOG_LEVEL=DEBUG`. The
error names the variables to set and never a value. In production the
implicit `mock` provider is not registered either: configure a real provider
(`AGENT_CORE_ANTHROPIC_API_KEY` / `GEMINI_API_KEY`) or name mocks explicitly
with `AGENT_CORE_MOCK_PROVIDERS`. Use `AGENT_CORE_ENV=development` (the
default) for local work.

## Startup fails with a provider key format error

A key that is **present** must look like the provider's own format
(`sk-ant-…` for Anthropic; `AIza…` or `AQ.…` for Gemini), so a typo or a
wrong variable fails at startup instead of at the first model call. The
message names the variable and the opt-out, never the key. If a proxy issues
its own credentials, set `AGENT_CORE_ANTHROPIC_SKIP_KEY_VALIDATION=true` or
`AGENT_CORE_GEMINI_SKIP_KEY_VALIDATION=true`. A missing key is not an error —
the provider is simply not registered.

## Requests are rejected with `429 rate_limited`

`AGENT_CORE_API_RATE_LIMIT_PER_MINUTE` is set and the client exceeded its
one-minute window. `Retry-After` and `X-RateLimit-Reset` say how long to
wait; `X-RateLimit-Remaining` is `0`. The limiter runs before authentication
and counts unauthenticated requests too. It is in-memory, per process and
keyed by socket address — every client behind one proxy shares a window, and
counters reset on restart. Set the variable to `0` to disable it, or put a
limiter at the edge.

## Execution is refused with `agent_busy`

The agent already runs `agent_max_concurrent_tasks` tasks (default `1`), so
its next task stays `queued` until a slot frees. This is the normal
serialization of one agent; it is not a failure. `GET /v1/queue` shows the
task under `blocked` with reason `agent_busy`, `GET /v1/worker` counts it as
`skipped`, and `GET /v1/agents/{id}/health` shows `tasks.by_status.running`.
Wait for the running task, or raise `AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS`
if the agent's work is safe to parallelize. A task waiting for an approval
cannot be resumed while the agent runs another task.

## An agent stays `busy` with no running task

A crash between the agent and task writes can leave the agent `busy`. Task
recovery releases it: start the dedicated worker
(`python -m agent_core worker`) or call `POST /v1/tasks/recover` with the
operator key and `{"confirm": true}` after making sure no other executor is
running against the database. An agent that still has a running task is never
touched.

## A task is reported as stuck

`GET /v1/diagnostics` → `tasks.stuck` (and `GET /v1/agents/{id}/health` →
`tasks.stuck`, `reasons: ["stuck_tasks:<n>"]`) lists running tasks whose last
update is older than `stuck_after_seconds`
(`AGENT_CORE_DIAGNOSTICS_STUCK_TASK_SECONDS`, default 900; override per call
with `?stuck_after_seconds=`). A stuck task is not cancelled automatically:
look at `GET /v1/tasks/{id}/history`, then cancel it
(`POST /v1/tasks/{id}/cancel` — cooperative, the running tool call finishes)
or recover it if its executor is gone. A task waiting for an approval is not
stuck.

## An agent cannot be initialized (`tool_disabled` / `tool_not_registered`)

`POST /v1/agents/{id}/initialize` validates the grants before the agent
becomes `ready`: a grant naming an unknown tool (`404 tool_not_registered`) or
a disabled tool (`409 tool_disabled`, `details.tools`) fails and changes
nothing. Enable the tool (`PATCH /v1/tools/{name}` with the operator key) or
fix the grants (`PUT /v1/agents/{id}/permissions`), then initialize again. An
agent that is already `ready` needs no initialization — `POST
/v1/agents/{id}/status` is the manual transition.

## A list endpoint returns a different page than expected

Every list endpoint pages with `limit` (1..1000, default 100; memory search
1..100, default 10) and `offset`, and answers with `count`, `limit`, `offset`
and `has_more`. `count` is the number of items **on the page**, not the total.
Offset paging is not a snapshot: rows inserted before the offset shift the
page — use the `cursor` of `GET /v1/audit` when new events keep arriving.
`GET /v1/sessions/{id}/messages` and `GET /v1/traces` return the *newest*
window: `offset` counts back from the newest item, so page one is the most
recent `limit` items and `has_more` means older ones exist.

## A response has an unexpected `X-Request-Id`

Every response carries one. A supplied `X-Request-Id` is used when it matches
`[A-Za-z0-9._:-]{1,128}`; otherwise a fresh id is generated and the request is
refused with `400` (the rejected value is never echoed). The id is in every
log record of that request (`fields.request_id`) and is the `trace_id` of the
events it produced unless `X-Trace-Id` was supplied.
