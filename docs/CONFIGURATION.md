# Configuration reference

All configuration comes from environment variables (or programmatic `Settings`
/ `ProviderConfig` objects in tests). Every value has a safe default; invalid
values fail fast with `ConfigError` naming the offending variable
(`Settings.from_env` and `build_container` validate; `ProviderConfig.validate`
validates provider settings).

Secrets (API token, operator key, provider API keys) are read from the
environment only. They are never logged, never returned by the API (reduced to
`*_configured` booleans), and never persisted. `.env.example` contains names
and non-secret defaults only — never commit a real key.

## Core runtime (`agent_core/config.py`)

| Variable | Default | Bounds / notes |
|---|---|---|
| `AGENT_CORE_ENV` | `development` | `development` \| `test` \| `production` (case-insensitive); see [Environment profiles](#environment-profiles) |
| `AGENT_CORE_DB_PATH` | `var/agent_core.db` | SQLite file path; parent directory created on startup |
| `AGENT_CORE_API_HOST` | `127.0.0.1` | Non-loopback binds require `AGENT_CORE_API_TOKEN` |
| `AGENT_CORE_API_PORT` | `8430` | `0..65535` (`0` = ephemeral) |
| `AGENT_CORE_API_TOKEN` | unset | Bearer token for all non-public routes |
| `AGENT_CORE_OPERATOR_KEY` | unset | `X-Operator-Key` for permission/model-config changes, tool enable/disable, the audit trail and approval decisions; **disabled when unset** |
| `AGENT_CORE_LOG_LEVEL` | `INFO` | `DEBUG`/`INFO`/`WARNING`/`ERROR` |
| `AGENT_CORE_MAX_BODY_BYTES` | `262144` | `>= 1024` |
| `AGENT_CORE_APPROVAL_TTL_SECONDS` | `900` | `1..86400` |
| `AGENT_CORE_API_RATE_LIMIT_PER_MINUTE` | `0` | `0..1000000`; requests per minute per client address; `0` disables the limiter (in-memory, per process) |
| `AGENT_CORE_DIAGNOSTICS_STUCK_TASK_SECONDS` | `900` | `60..86400`; a running task idle for longer is reported as stuck by `GET /v1/diagnostics` and `GET /v1/agents/{id}/health` (each call may override it with `stuck_after_seconds`) |

## Environment profiles

`AGENT_CORE_ENV` selects how strict startup is. The value is trimmed and
lower-cased; anything other than `development`, `test` or `production` is a
`ConfigError` listing the allowed values.

| Profile | Rules |
|---|---|
| `development` (default) | Permissive. The implicit offline `mock` provider is registered when no real provider is configured. |
| `test` | Same rules as `development`; used by test harnesses. |
| `production` | Startup **fails** unless `AGENT_CORE_API_TOKEN` and `AGENT_CORE_OPERATOR_KEY` are configured and `AGENT_CORE_LOG_LEVEL` is not `DEBUG`. The implicit `mock` provider is never registered — an explicit `AGENT_CORE_MOCK_PROVIDERS` still is. |

The error names the variables to set and never a value. `Settings.validate()`
(and therefore `from_env` and `build_container`) applies the profile rules;
`validate_profile()` can be called on its own. `GET /v1/config` reports the
active profile as `env`.

## Task orchestration and worker (`Settings`)

| Variable | Default | Bounds / notes |
|---|---|---|
| `AGENT_CORE_TASK_RETRY_BASE_DELAY_SECONDS` | `1` | `0..3600`; first retry backoff; doubles per attempt |
| `AGENT_CORE_TASK_RETRY_MAX_DELAY_SECONDS` | `300` | between the base delay and `86400`; backoff cap |
| `AGENT_CORE_WORKER_ENABLED` | `false` | Boolean; `serve` starts the embedded worker |
| `AGENT_CORE_WORKER_POLL_INTERVAL_SECONDS` | `1` | `(0, 60]`; idle sleep between dispatch cycles |
| `AGENT_CORE_WORKER_BATCH_SIZE` | `10` | `1..100`; tasks dispatched per cycle |
| `AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS` | `1` | `1..100`; tasks one agent may run at the same time. The default serializes each agent; the limit is enforced inside the atomic claim, so it holds across threads and processes sharing the database |
| `AGENT_CORE_WORKER_CONCURRENCY` | `1` | `1..32`; worker threads that may execute tasks concurrently. The per-agent limit still applies inside the pool |

Per-task values (`priority`, `depends_on`, `not_before`, `timeout_seconds`,
`max_attempts`) are set on the task itself (`POST /v1/tasks`). A tool may
declare `ToolSpec.timeout_seconds`; `ToolRegistry(default_timeout_seconds=…)`
sets a default for tools that do not.

With `worker_concurrency > 1` the worker dispatches a cycle's runnable tasks
on a thread pool. A task whose agent is already busy is refused by the claim
(`AgentBusyError`) and counted as `skipped` in the worker report — it is not
an error and it stays queued for the next cycle. See [`TASKS.md`](TASKS.md).

## Memory and session expiry (`Settings`)

| Variable | Default | Bounds / notes |
|---|---|---|
| `AGENT_CORE_MEMORY_MAX_RECORDS_PER_AGENT` | `500` | `1..100000`; cap on an agent's own (non-shared) active records; above it the lowest `importance × confidence × recency` records are evicted |
| `AGENT_CORE_ARTIFACT_ROOT` | `var/artifacts` | Directory for the local artifact blob backend (content-addressed, sha256). Keep it outside version control (`var/` is git-ignored) |
| `AGENT_CORE_MISSION_RESUME_MAX_AGE_SECONDS` | unset (no expiry) | Refuse to resume a mission whose newest checkpoint is older than this many seconds (`CheckpointExpiredError`). Range `(0, 31536000]`. Unset keeps resume unrestricted |
| `AGENT_CORE_MISSION_REQUEST_TTL_SECONDS` | `3600` | Lifetime of an open mission request: a worker assignment (lease), clarification, or handoff. Expired requests fail or pause their step (see `MISSION_WORKERS.md`). Range `1..2592000` |
| `AGENT_CORE_MISSION_SCHEDULER_ENABLED` | `true` | Start the background mission scheduler with `serve`. It advances missions after worker reports, answers, handoffs, lease expiries and approvals, without an operator calling `run` |
| `AGENT_CORE_MISSION_SCHEDULER_CONCURRENCY` | `4` | Missions advanced in parallel by one scheduler. Range `1..64` |
| `AGENT_CORE_MISSION_SCHEDULER_POLL_INTERVAL_SECONDS` | `1` | Idle interval between scheduler cycles. Range `0.01..60` |
| `AGENT_CORE_MISSION_CLAIM_LEASE_SECONDS` | `30` | How long a scheduler holds a mission claim. A process that dies mid-advance leaves a claim that expires; another scheduler then takes the mission over. Range `1..3600` |
| `AGENT_CORE_MISSION_MAX_ATTEMPTS` | `5` | Consecutive failed advances before a mission is quarantined. A new event re-arms it. Range `1..100` |
| `AGENT_CORE_MISSION_BACKOFF_BASE_SECONDS` | `1` | Base of the exponential backoff between failed advances. Range `0..3600` |
| `AGENT_CORE_MISSION_BACKOFF_MAX_SECONDS` | `300` | Cap of the failure backoff. Range `0..86400` |
| `AGENT_CORE_DISTRIBUTED_DISPATCH_ENABLED` | `false` | Deliver mission assignments to bound worker nodes through the durable transport. Off keeps local execution. Nodes need migration 20 and an operator binding per agent |
| `AGENT_CORE_DISTRIBUTED_LEASE_SECONDS` | `30` | Lease a node holds on a delivered step. Renew with heartbeats. Range `1..3600` |
| `AGENT_CORE_DISTRIBUTED_MAX_ATTEMPTS` | `3` | Delivery attempts for an idempotent step before dead-letter. Non-idempotent steps always get one attempt. Range `1..100` |
| `AGENT_CORE_DISTRIBUTED_NODE_TIMEOUT_SECONDS` | `30` | A node with no heartbeat for this long is unavailable, and its leases are reclaimed. Range `1..86400` |
| `AGENT_CORE_MISSION_PARKED_POLL_MAX_SECONDS` | `30` | Longest gap between safety polls of a mission waiting on a worker or an approval. Range `1..86400` |
| `AGENT_CORE_MISSION_WORKER_LEASE_SECONDS` | `60` | Worker lease: an assignment with no heartbeat for this long is expired. Workers renew with `POST .../heartbeat`. Range `1..86400` |
| `AGENT_CORE_MISSION_MAX_REDISPATCH` | `2` | Extra dispatches of an idempotent step after its assignment expires, each to another worker when one exists. Range `0..10` |
| `AGENT_CORE_MISSION_MAX_ACTIVE` | `1000` | Backpressure: creating a mission is refused (409) while this many are active. Range `1..1000000` |
| `AGENT_CORE_MISSION_RETENTION_SECONDS` | `2592000` (30 days) | Finished missions last updated longer ago than this are pruned in bounded batches. Active missions are never pruned. Set empty to disable pruning. Range `60..3000000000` |
| `AGENT_CORE_MISSION_PRUNE_BATCH` | `100` | Maximum missions pruned per prune pass. Range `1..10000` |
| `AGENT_CORE_BUDGET_RESERVATION_STALE_SECONDS` | `3600` | A budget reservation still open after this long, left by a dead process, is quarantined as `uncertain` (it stays charged until reconciled). Range `1..2592000` |
| `AGENT_CORE_ARTIFACT_MAX_BYTES` | `262144` | `1..67108864`; per-artifact size cap. Larger outputs stay inline in the step result and no artifact is created |
| `AGENT_CORE_MEMORY_MAX_TOKENS` | `1024` | `0..32000`; budget of the `<stored_memory>` section in model tasks (also capped at a quarter of the prompt budget); `0` disables injection |
| `AGENT_CORE_MEMORY_RETRIEVAL_LIMIT` | `8` | `1..50`; records retrieved per model task |
| `AGENT_CORE_SESSION_TTL_SECONDS` | `0` | `0..31536000`; default lifetime of new sessions (`0` = no expiry); a session can override it with `ttl_seconds` / `expires_at` |

Per-record values (`scope`, `kind`, `key`, `tags`, `importance`,
`confidence`, `expires_at` / `ttl_seconds`, `on_conflict`) are set on the
record (`POST /v1/memories` or the `memory.remember` tool). See
[`MEMORY.md`](MEMORY.md).

## Tool extensions (`Settings`)

| Variable | Default | Bounds / notes |
|---|---|---|
| `AGENT_CORE_EXTENSION_ALLOWLIST` | empty | Comma-separated extension names that `ExtensionHost` may activate; each must match `^[a-z0-9][a-z0-9_.-]{0,63}$`. **Empty means no extension can be activated** |
| `AGENT_CORE_EXTENSION_CAPABILITIES` | empty | Comma-separated capabilities an extension may declare: `filesystem`, `network`, `browser`, `terminal`, `external_service`, `memory`; an unknown value is a `ConfigError`. An extension that declares a capability outside this set is refused |

Both are reported by `GET /v1/config` under `extensions`. The allowlist is the
durable counterpart to the process-local enable state: a tool disabled with
`PATCH /v1/tools/{name}` is enabled again after a restart, an extension that is
not on the allowlist can never be activated. Activating an extension is a
programmatic call (`container.extensions.activate(extension)`); no extension
ships with this repository.

## Model routing and provider selection (`Settings` + `providers/config.py`)

| Variable | Default | Bounds / notes |
|---|---|---|
| `AGENT_CORE_MODEL_PROVIDER` | unset | Default provider name (must match a registered provider to route successfully) |
| `AGENT_CORE_MODEL` | unset | Default model name |
| `AGENT_CORE_PROVIDER_FALLBACKS` | empty | Explicit `provider:model,provider:model` list; empty = **no substitution**; malformed entries raise `ConfigError` |
| `AGENT_CORE_MODEL_TIMEOUT_SECONDS` | `30` | `(0, 600]`; per-request provider timeout |
| `AGENT_CORE_MODEL_MAX_RETRIES` | `2` | `0..10`; retries per retryable provider error (attempts = retries + 1) |
| `AGENT_CORE_MODEL_RETRY_BASE_DELAY_SECONDS` | `0.25` | `0..60`; exponential backoff base (cap `retry_max_delay_seconds`, default 4s per provider) |
| `AGENT_CORE_MODEL_STREAMING` | `false` | Boolean (`1/true/yes/on` or `0/false/no/off`); requests streaming from capable models |
| `AGENT_CORE_MODEL_MAX_OUTPUT_TOKENS` | `1024` | `1..32000`; default output cap and a routing requirement |
| `AGENT_CORE_CONTEXT_MAX_TOKENS` | `8000` | `>= 64`; total prompt+reserve budget |
| `AGENT_CORE_CONTEXT_TRUNCATION` | `drop_oldest` | `drop_oldest` \| `drop_oldest_user` \| `error` |

## Providers

### Mock provider

| Variable | Default | Notes |
|---|---|---|
| `AGENT_CORE_MOCK_PROVIDERS` | `mock` (when no other provider is configured) | Comma-separated provider names to register as deterministic mocks |

### Anthropic provider (real)

Registered only when `AGENT_CORE_ANTHROPIC_API_KEY` is set.

| Variable | Default | Notes |
|---|---|---|
| `AGENT_CORE_ANTHROPIC_API_KEY` | unset | Secret. Supplied via environment/secrets only |
| `AGENT_CORE_ANTHROPIC_BASE_URL` | `https://api.anthropic.com` | Must be `http(s)://…` |
| `AGENT_CORE_ANTHROPIC_MODELS` | built-in defaults | Comma-separated model names; unknown names get conservative 200k/64k capabilities |
| `AGENT_CORE_ANTHROPIC_ENABLED` | `true` | Boolean; `false` registers the provider disabled (unavailable) |
| `AGENT_CORE_ANTHROPIC_SKIP_KEY_VALIDATION` | `false` | Boolean; accept a key that is not in Anthropic's format (a proxy that issues its own credentials) |

### Gemini provider (real — Google AI Studio)

Registered only when `GEMINI_API_KEY` (or the `AGENT_CORE_GEMINI_API_KEY`
alias) is set. See [`GEMINI.md`](GEMINI.md) for setup and the opt-in real test
suite.

| Variable | Default | Notes |
|---|---|---|
| `GEMINI_API_KEY` | unset | Secret. Supplied via environment/secrets only; also accepted as `AGENT_CORE_GEMINI_API_KEY` |
| `AGENT_CORE_GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com` | Must be `http(s)://…` |
| `AGENT_CORE_GEMINI_MODELS` | built-in defaults | Comma-separated model names; unknown names get conservative 1M/64K capabilities |
| `AGENT_CORE_GEMINI_ENABLED` | `true` | Boolean; `false` registers the provider disabled (unavailable) |
| `AGENT_CORE_GEMINI_THINKING_LEVEL` | unset | `minimal` \| `low` \| `medium` \| `high` \| `xhigh` (sent as `thinkingConfig.thinkingLevel`) |
| `AGENT_CORE_REAL_GEMINI_TESTS` | unset | `1` opts in to the real Gemini integration tests (together with `GEMINI_API_KEY`); never set in CI. Read by `tests/integration/real_gemini`, not by the runtime |
| `AGENT_CORE_REAL_GEMINI_MODEL` | catalogue default | Model id for real tests only; read by `tests/integration/real_gemini`, not by the runtime |
| `AGENT_CORE_GEMINI_SKIP_KEY_VALIDATION` | `false` | Boolean; accept a key that is not in Google's format (a proxy that issues its own credentials) |

### Provider key format validation

A key that is **present** must look like the provider's own format, so a typo
or a wrong variable fails at startup instead of at the first model call:

| Provider | Accepted format |
|---|---|
| Anthropic | `^sk-ant-[A-Za-z0-9_-]{16,}$` |
| Gemini | `^AIza[0-9A-Za-z_-]{30,}$` (API key) or `^AQ\.[0-9A-Za-z_-]{20,}$` (authorization key) |

A malformed key raises `ConfigError` naming the variable and the
`*_SKIP_KEY_VALIDATION` opt-out; the message and details never contain the key
or any part of it. The check is about **format only** — a well-formed key can
still be wrong, and only the provider can tell. A missing key is not an error:
from the environment the provider is simply not registered. A programmatically
injected `ProviderConfig` without a key is valid and its provider reports
`credentials_missing`. Mock providers are never checked. The skip flag itself
must be a boolean, otherwise it is a `ConfigError`.

Per-provider programmatic `ProviderConfig` fields (not all exposed as env
vars in Phase 2): `timeout_seconds`, `max_output_tokens`, `max_retries`,
`retry_base_delay_seconds`, `retry_max_delay_seconds`, `failure_threshold`
(1..100, default 3), `cooldown_seconds` (0..3600, default 30), `priority`,
`enabled`. Validation rejects unknown kinds, missing base URL for real
providers, bad schemes, out-of-range numbers.

## Per-agent model configuration

Agents have `system_prompt` (default `""`, max 16000 chars),
`preferred_provider` and `preferred_model` (non-empty string or null). Set at
registration (`POST /v1/agents`) or updated by an operator via
`PUT /v1/agents/{agent_id}/model-config`. A task's own `provider`/`model`
overrides the agent preference; the agent preference overrides global
defaults.

## Per-task model input

A model task's `input` is:

```json
{"prompt": "required, non-empty, <= 32000 chars",
 "provider": "optional non-empty string",
 "model": "optional non-empty string",
 "max_output_tokens": "optional integer 1..32000"}
```

Invalid input is rejected at task creation (`400 validation_error`). Unknown
extra keys are ignored by the parser; see `tasks/plan.py`.

## Context budget details

`ContextBudget(max_context_tokens, reserve_output_tokens, strategy)`:
`prompt_budget = max_context_tokens - reserve_output_tokens` (reserve defaults
to the configured max output tokens, capped below the context size). A request
with an explicit `max_output_tokens` narrows the prompt budget to
`max_context_tokens - max_output_tokens`.

Truncation strategies when history exceeds the budget:

- `drop_oldest` — drop oldest messages until it fits (newest kept);
- `drop_oldest_user` — drop older messages from the front but never drop the
  newest user message;
- `error` — raise `ContextOverflowError` instead of truncating.

If the fixed part (system prompt + tool definitions) alone exceeds the budget,
or a single remaining message is too large, `ContextOverflowError` is raised
and the model task fails with `context_overflow`.

## Secret redaction

Redaction is centralized in `observability/redaction.py`, which is used by the
JSON logger, the model context builder and the diagnostics endpoint. It has
two independent layers:

* **key-based** — a field whose *name* looks like a credential is replaced as
  a whole (`api_key`, `x-goog-api-key`, `authorization`, `cookie`, `token`,
  `secret`, `password`, `operator_key`, …). Names are normalised first
  (lower case, punctuation collapsed), so `X-Api-Key` and `x_api_key` are the
  same. A bare `key` is deliberately kept (memory records have a `key`
  field), and so are `max_output_tokens` and `token_count`.
* **value-based** — a string that *looks* like a credential is replaced
  wherever it appears: `sk-ant-…`, `sk-…`, `gh[pousr]_…`, `xox[baprs]-…`,
  `AKIA…`, `AIza…`, `AQ.…`, `Bearer …`, `Basic …`, a URL carrying a password
  or a `token=`/`api_key=` query parameter; and every secret registered with
  `register_secrets` (the API token, the operator key and the provider keys,
  each at least 6 characters) is replaced by exact match.

Before any text/arguments from the transcript or system prompt are sent to a
model, `SecretRedactor` additionally replaces known secret values with
`[redacted]`:

- values of environment variables whose names match
  `API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_KEY|OPERATOR_KEY`
  (length ≥ 6), plus the configured API token / operator key;
- credential-shaped strings: `sk-…`, `sk-ant-…`, `gh[pousr]_…`, `xox[baprs]-…`,
  `AKIA…`, `Bearer <token>`.

The redactor is applied to message content, tool-call arguments, the system
prompt and the memory section injected into it. It is a best-effort safety
net, not a guarantee: do not put secrets in prompts or memory records, and
rely on environment-based configuration for credentials.

## Configuration validation

- `Settings.from_env(env)` parses and calls `Settings.validate()`, raising
  `ConfigError` on malformed integers/floats, unknown truncation strategy,
  malformed fallback pairs, or out-of-range values.
- `Settings.validate_for_bind()` additionally enforces the non-loopback token
  rule; `create_server` and the CLI call it.
- `build_container` calls `settings.validate()` and builds providers with
  `provider_configs_from_env`, which raises `ConfigError` on invalid provider
  env values and on a provider key that is present but malformed.
- `to_public_dict()` is the only configuration shape returned over HTTP:
  secrets are reduced to `*_configured` booleans. `to_public_dict(include_paths=False)`
  also omits `db_path`; `GET /v1/diagnostics` uses that form.
- Missing credentials for a real provider are not a crash: from the
  environment the provider is not registered at all (the implicit `mock`
  provider takes its place unless `AGENT_CORE_ENV=production`); a
  programmatically injected `ProviderConfig` without a key is registered and
  reports `status=credentials_missing`, `available=false`, and routing excludes
  it (with an explicit reason).

## Reasoning Engine (`AGENT_CORE_REASONING_`)

`AGENT_CORE_REASONING_` is the optional environment prefix used by `ReasoningConfig.from_env()`.

## Deep Integration Settings
| Variable | Default | Description |
| :--- | :--- | :--- |
| `AGENT_CORE_TOKEN_SIGNING_SECRET` | unset | Dedicated HMAC-SHA256 signing secret for scoped agent tokens (separate from `AGENT_CORE_API_TOKEN`). |
| `AGENT_CORE_EMBEDDING_PROVIDER` | `deterministic_hash` | `deterministic_hash` uses a local unigram/character-trigram feature hash; `none` disables embedding retrieval and embedding-based duplicate consolidation while retaining BM25. No network provider is implemented. |
| `AGENT_CORE_HYBRID_MEMORY_ENABLED` | `true` | Enable hybrid BM25 + embedding retrieval in model context building. With provider `none`, retrieval is BM25-only. |
| `AGENT_CORE_HYBRID_MEMORY_SEMANTIC_WEIGHT` | `0.35` | Finite weight in `[0.0, 1.0]` for embedding similarity in hybrid scoring. |


## Advanced multi-step planning

`agent_core/planning/` uses these bounded limits for DAG execution, capability
based delegation and automatic replanning.  The plan-level token/cost/time
limits are optional; `0`/unset means that only the global provider budget
ledger applies.  A plan can also override its token/cost/time budget at
creation time.

| Variable | Default | Description |
| :--- | :--- | :--- |
| `AGENT_CORE_PLANNING_MAX_CONCURRENT_TASKS` | `4` | Upper bound for a plan's DAG batch size (`1..32`). |
| `AGENT_CORE_PLANNING_MAX_DECOMPOSITION_DEPTH` | `3` | Maximum accepted `goal_spec.decomposition_depth` (`1..8`). |
| `AGENT_CORE_PLANNING_MAX_REPLANNING_ITERATIONS` | `2` | Maximum automatic/manual replanning iterations per plan (`0..10`). |
| `AGENT_CORE_PLANNING_MAX_STEP_ATTEMPTS` | `1` | Task attempts for each materialized plan step (`1..5`). |
| `AGENT_CORE_PLANNING_MAX_PLAN_TOKENS` | `0` | Default plan-scoped token ceiling (`0..1000000000`; `0` = no plan ceiling). |
| `AGENT_CORE_PLANNING_MAX_PLAN_COST_USD` | unset | Default plan-scoped USD ceiling (`0..1000000`). |
| `AGENT_CORE_PLANNING_MAX_PLAN_SECONDS` | unset | Default plan wall-clock deadline in seconds (`0 < value <= 604800`). |

## Provider budget ledger (`Settings`, migration v7)

The router reserves budget before each provider call and commits it afterwards
through `BudgetLedger`; usage survives restarts in the `provider_budget_ledger`
table and is exposed by `GET /v1/diagnostics` (`budget`) and the public
configuration snapshot (`budget`).

| Variable | Default | Bounds / notes |
|---|---|---|
| `AGENT_CORE_BUDGET_MAX_TOKENS` | `100000` | `0..1000000000`; cumulative token ceiling across settled and reserved calls. `0` rejects every call with `budget_exceeded` |
| `AGENT_CORE_BUDGET_MAX_COST_USD` | `10` | finite `0..1000000`; cumulative estimated/actual cost ceiling. `0` rejects every call with `budget_exceeded` |
| `AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING` | `false` | boolean; when `true`, a call whose price cannot be estimated fails closed with `budget_exceeded` (`details.reason = unknown_pricing`). When `false` (default) **expensive calls to models without pricing metadata are not counted against the dollar ceiling** — only `AGENT_CORE_BUDGET_MAX_TOKENS` still bounds them, so the cost ceiling is advisory until pricing is declared or this flag is enabled |

A call over either ceiling fails the model task with `task.error.code =
budget_exceeded` (the invocation is recorded with `request_status = not_sent`,
`response_status = not_received`); it is never retried. The ledger can be
cleared only by the operator (`POST /v1/budget/reset` with `{"confirm": true}`,
body `{"removed": n, "budget": <snapshot>}`, `budget.reset` audit event); the
reset is deliberately not automatic.

## Evidence and consensus decisions (decision settings)

Review (`review_policy`) has no environment variables. It is set per request, and the
defaults are listed in `docs/MULTI_AGENT_DECISIONS.md`.

These settings define the default `DecisionPolicy` applied when `AGENT_CORE_DECISION_ENABLED=true`
and a coordination or plan request does not supply its own `decision_policy`. A request policy
always overrides these defaults. Mission and plan policies are persisted with the record, so
resume never depends on the caller re-sending them (see `docs/MULTI_AGENT_ARCHITECTURE.md`).

When `AGENT_CORE_DECISION_ENABLED` is `false` (default) and a request sends no policy, no
consensus is claimed: the response reports `decision_status: not_evaluated`,
`consensus_validated: false`, `decision_policy_source: none`, and `decision: null`.

| Variable | Default | Meaning |
|---|---|---|
| `AGENT_CORE_DECISION_ENABLED` | `false` | Apply the configured policy when a request sends none. Boolean |
| `AGENT_CORE_DECISION_MIN_SPECIALISTS` | `2` | Minimum specialist reports required before a decision is evaluated. Integer `>= 1` |
| `AGENT_CORE_DECISION_MIN_VOTERS` | `2` | Minimum independent voter clusters required for consensus. Integer `>= 1` |
| `AGENT_CORE_DECISION_THRESHOLD` | `0.6667` (2/3) | Share of support a conclusion needs to win. Float in `(0, 1]` |
| `AGENT_CORE_DECISION_MIN_SOURCES_PER_KEY` | `2` | Distinct sources required per claim key. Integer `>= 1` |
| `AGENT_CORE_DECISION_MIN_QUALITY` | `0.2` | Minimum evidence quality. Float in `[0, 1]` |
| `AGENT_CORE_DECISION_REQUIRE_ALL_SPECIALISTS` | `false` | Boolean; when `true`, a single missing specialist blocks acceptance |
| `AGENT_CORE_DECISION_REQUIRED_KEYS` | unset | Comma-separated claim keys that must have accepted evidence |
| `AGENT_CORE_DECISION_RESEARCH_CAPABILITY` | unset | Capability used for bounded research rounds. Unset disables research |
| `AGENT_CORE_DECISION_RESEARCH_TOOL` | unset | Tool a research worker runs. Required when a research capability is set |
| `AGENT_CORE_DECISION_MAX_RESEARCH_ROUNDS` | `1` | Hard bound on research rounds per decision. Integer `0..10` (validated by `DecisionPolicy`) |
| `AGENT_CORE_DECISION_RESEARCH_REQUIRES_APPROVAL` | `false` | Boolean; research steps go through the approval gate. Without a gate they fail closed (`approval_gate_missing`) |

**Missing-policy contract.** Without a policy (request or configured), coordination runs and
returns its worker results unchanged, but no decision is produced. Nothing is marked as
validated or accepted. Invalid policy values are rejected with `validation_error` (HTTP 400) before any
worker runs, and a configuration error fails at startup.

## Runtime wiring: model pacing, persona and workspace tools (`Settings`)

Everything here is optional and off by default. The settings are read by
`agent_core/runtime_wiring.py` and exposed on the `Container`.

| Variable | Default | Meaning |
|---|---|---|
| `AGENT_CORE_RATE_LIMIT_ENABLED` | `false` | Boolean; pace model calls per `(provider, model)` and back off after a 429/503. Separate from the HTTP API limit, `AGENT_CORE_API_RATE_LIMIT_PER_MINUTE` |
| `AGENT_CORE_RATE_LIMIT_MIN_INTERVAL_SECONDS` | `0` | Minimum seconds between calls to one model. Must not exceed 30, the limiter's maximum interval; negative values count as `0` |
| `GEMINI_API_KEYS` | unset | Secret. Comma-separated Gemini API keys wired into `GeminiProvider` via `KeyCooldownPool` (rotating healthy keys on HTTP 429/503, rate-limit, or unavailable errors while honoring numeric `Retry-After`). Single `GEMINI_API_KEY` usage remains 100% backwards compatible |
| `AGENT_CORE_PERSONA_FILE` | unset | Path to a persona JSON file, loaded at startup |
| `AGENT_CORE_ADAPTIVE_MEMORY_PATH` | unset | JSON file that stores adaptive preferences. With a persona and no path they are kept in memory only |
| `AGENT_CORE_WORKSPACE_ROOT` | `var/workspace` | Directory used by the workspace tools and the execution router |
| `AGENT_CORE_BROWSER_PROFILE_DIR` | unset | Chromium profile directory. Unset means the browser tools return `browser_unavailable` |
| `AGENT_CORE_ENABLE_WORKSPACE_TOOLS` | `false` | Boolean; register the 10 workspace and browser tools. `workspace_shell` and every browser action except `browser_state` need operator approval |
