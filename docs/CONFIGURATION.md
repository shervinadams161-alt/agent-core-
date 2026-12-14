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
| `AGENT_CORE_DB_PATH` | `var/agent_core.db` | SQLite file path; parent directory created on startup |
| `AGENT_CORE_API_HOST` | `127.0.0.1` | Non-loopback binds require `AGENT_CORE_API_TOKEN` |
| `AGENT_CORE_API_PORT` | `8430` | `0..65535` (`0` = ephemeral) |
| `AGENT_CORE_API_TOKEN` | unset | Bearer token for all non-public routes |
| `AGENT_CORE_OPERATOR_KEY` | unset | `X-Operator-Key` for permission/model-config changes, tool enable/disable, the audit trail and approval decisions; **disabled when unset** |
| `AGENT_CORE_LOG_LEVEL` | `INFO` | `DEBUG`/`INFO`/`WARNING`/`ERROR` |
| `AGENT_CORE_MAX_BODY_BYTES` | `262144` | `>= 1024` |
| `AGENT_CORE_APPROVAL_TTL_SECONDS` | `900` | `1..86400` |

## Task orchestration and worker (`Settings`)

| Variable | Default | Bounds / notes |
|---|---|---|
| `AGENT_CORE_TASK_RETRY_BASE_DELAY_SECONDS` | `1` | `0..3600`; first retry backoff; doubles per attempt |
| `AGENT_CORE_TASK_RETRY_MAX_DELAY_SECONDS` | `300` | between the base delay and `86400`; backoff cap |
| `AGENT_CORE_WORKER_ENABLED` | `false` | Boolean; `serve` starts the embedded worker |
| `AGENT_CORE_WORKER_POLL_INTERVAL_SECONDS` | `1` | `(0, 60]`; idle sleep between dispatch cycles |
| `AGENT_CORE_WORKER_BATCH_SIZE` | `10` | `1..100`; tasks dispatched per cycle |

Per-task values (`priority`, `depends_on`, `not_before`, `timeout_seconds`,
`max_attempts`) are set on the task itself (`POST /v1/tasks`). A tool may
declare `ToolSpec.timeout_seconds`; `ToolRegistry(default_timeout_seconds=…)`
sets a default for tools that do not.

## Memory and session expiry (`Settings`)

| Variable | Default | Bounds / notes |
|---|---|---|
| `AGENT_CORE_MEMORY_MAX_RECORDS_PER_AGENT` | `500` | `1..100000`; cap on an agent's own (non-shared) active records; above it the lowest `importance × confidence × recency` records are evicted |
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
| `AGENT_CORE_REAL_GEMINI_TESTS` | unset | `1` opts in to the real Gemini integration tests (together with `GEMINI_API_KEY`); never set in CI |
| `AGENT_CORE_REAL_GEMINI_MODEL` | catalogue default | Model id for real tests only |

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

Before any text/arguments from the transcript or system prompt are sent to a
model, `SecretRedactor` replaces known secret values with `[redacted]`:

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
  env values.
- Missing credentials for a real provider are not a crash: the provider is
  registered but reports `status=credentials_missing`, `available=false`, and
  routing excludes it (with an explicit reason).
