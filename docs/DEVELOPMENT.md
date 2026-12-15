# Development

## Requirements

- Python **3.11+** (uses `StrEnum`, `tomllib`-era typing, `X | Y` unions).
- No runtime dependencies — the runtime is stdlib-only (`sqlite3`,
  `http.server`, and `urllib.request` for the real provider's HTTP client).
  Dev tooling is pinned in `requirements-dev.txt`.

## Setup

```sh
python3 -m venv .venv
.venv/bin/pip install --quiet -r requirements-dev.txt
```

## Running

```sh
# In-process vertical slice; prints a JSON report and exits
.venv/bin/python -m agent_core demo --db var/demo.db

# HTTP API on 127.0.0.1:8430 (override with --host/--port/--db or env vars)
.venv/bin/python -m agent_core serve --port 8430

# Background task worker as the sole executor for a database
# (--once runs a single cycle; --no-recover skips orphan recovery)
.venv/bin/python -m agent_core worker --db var/agent_core.db
```

Environment variables (see `.env.example` and `docs/CONFIGURATION.md`):
core settings (`AGENT_CORE_DB_PATH`, `AGENT_CORE_API_HOST`,
`AGENT_CORE_API_PORT`, `AGENT_CORE_API_TOKEN`, `AGENT_CORE_OPERATOR_KEY`,
`AGENT_CORE_LOG_LEVEL`, `AGENT_CORE_MAX_BODY_BYTES`,
`AGENT_CORE_APPROVAL_TTL_SECONDS`) plus Phase 2 model settings
(`AGENT_CORE_MODEL_PROVIDER`, `AGENT_CORE_MODEL`,
`AGENT_CORE_PROVIDER_FALLBACKS`, `AGENT_CORE_MODEL_TIMEOUT_SECONDS`,
`AGENT_CORE_MODEL_MAX_RETRIES`, `AGENT_CORE_MODEL_RETRY_BASE_DELAY_SECONDS`,
`AGENT_CORE_MODEL_STREAMING`, `AGENT_CORE_MODEL_MAX_OUTPUT_TOKENS`,
`AGENT_CORE_CONTEXT_MAX_TOKENS`, `AGENT_CORE_CONTEXT_TRUNCATION`,
`AGENT_CORE_MOCK_PROVIDERS`, `AGENT_CORE_ANTHROPIC_API_KEY`,
`AGENT_CORE_ANTHROPIC_BASE_URL`, `AGENT_CORE_ANTHROPIC_MODELS`,
`AGENT_CORE_ANTHROPIC_ENABLED`), plus the
Increment 4/5 settings (`AGENT_CORE_ENV`,
`AGENT_CORE_API_RATE_LIMIT_PER_MINUTE`,
`AGENT_CORE_DIAGNOSTICS_STUCK_TASK_SECONDS`,
`AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS`, `AGENT_CORE_WORKER_CONCURRENCY`).
Tokens/keys are never stored in source. With no provider configured a
deterministic offline `mock` provider is registered, so the runtime works
without any credentials (except under `AGENT_CORE_ENV=production`, which
requires a token and an operator key and never registers the implicit mock).

Quick smoke test with a token:

```sh
export AGENT_CORE_API_TOKEN=dev-token AGENT_CORE_OPERATOR_KEY=dev-operator
.venv/bin/python -m agent_core serve &
curl -s http://127.0.0.1:8430/v1/health
curl -s -X POST http://127.0.0.1:8430/v1/agents \
  -H "Authorization: Bearer dev-token" -H 'Content-Type: application/json' \
  -d '{"name":"demo","allowed_tools":["echo"]}'
```

## Tests

```sh
.venv/bin/python -m pytest tests/unit -q          # fast, no sockets/network
.venv/bin/python -m pytest tests/integration -q   # real-socket HTTP + restart recovery
.venv/bin/python -m pytest tests -q               # everything
```

- `tests/unit/` — state machines, agents, sessions, tools, permissions,
  runtime, persistence units, API handlers via the router in-process, plus
  Phase 2 suites: provider contracts/mock provider/retry
  (`test_providers_base.py`), Anthropic with fake HTTP transport
  (`test_anthropic_provider.py`), router selection/capability/fallback
  (`test_router.py`), context budget/truncation/redaction (`test_context.py`),
  model runtime lifecycle and proposal approval enforcement
  (`test_model_runtime.py`), proposals CAS (`test_proposals.py`), model API
  endpoints (`test_model_api.py`), configuration/env validation
  (`test_configuration.py`).
- Phase 3 suites: task plan, scheduling/queue, step checkpoints, retries,
  timeouts, worker, migration v3, API orchestration (`test_task_*.py`,
  `test_step_checkpoints.py`, `test_timeouts.py`, `test_worker.py`,
  `test_migration_v3.py`, `test_api_orchestration.py`) and memory / session
  expiry (`test_memory_store.py` — one contract suite run against both
  backends, `test_memory_retrieval.py`, `test_memory_service.py`,
  `test_memory_tools.py`, `test_memory_model_context.py`,
  `test_api_memory.py`, `test_session_expiry.py`, `test_migration_v4.py`),
  tool / permission hardening (`test_tool_risk.py`,
  `test_tool_governance.py`, `test_tool_output_validation.py`,
  `test_extensions.py`, `test_audit_api.py`, `test_migration_v5.py`),
  observability and API hardening (`test_redaction.py`, `test_metrics.py`,
  `test_ratelimit.py`, `test_statistics.py`, `test_pagination.py`,
  `test_openapi.py`, `test_api_hardening.py`,
  `test_environment_profile.py`), agent lifecycle / coordination
  (`test_agent_lifecycle.py`, `test_agent_concurrency.py`), authorization
  invariants (`test_authorization.py`) and documentation consistency
  (`test_docs_consistency.py` — the docs are compared with the route table,
  the environment variables, the settings defaults and the state machines).
- No test constructs a service directly: use the `tests/conftest.py` fixtures
  (`settings`, `container`, `manual_clock`, `clock_container`).
- `tests/integration/` — real HTTP over an ephemeral loopback port, full state
  recovery across a fresh container on the same SQLite file, and approval
  integrity. `test_live_provider_optional.py` (Anthropic) is skipped unless
  `AGENT_CORE_ANTHROPIC_API_KEY` and `AGENT_CORE_LIVE_PROVIDER_TESTS=1` are set.
- `tests/integration/real_gemini/` — **Group 2** opt-in real Gemini API tests
  (auth, basic request, metadata, streaming, error handling, runtime
  integration). Every test is **skipped** unless `GEMINI_API_KEY` **and**
  `AGENT_CORE_REAL_GEMINI_TESTS=1` are both set. Dedicated manual command:

  ```sh
  GEMINI_API_KEY=... AGENT_CORE_REAL_GEMINI_TESTS=1 \
    .venv/bin/python -m pytest tests/integration/real_gemini -v
  ```

  They never run automatically in CI (see the manual-only
  `.github/workflows/real-gemini.yml`). See [`GEMINI.md`](GEMINI.md). Gemini
  provider unit tests with fake HTTP (`test_gemini_provider.py`) run in the
  standard Group 1 suite with no key.
- Every test uses a temporary SQLite database (`tmp_path`) and `log_level=ERROR`.
  Provider tests use a deterministic fake `HttpTransport` (no network, no
  real credentials).
- `ManualClock` makes approval-expiry tests deterministic and provider health
  cooldown tests deterministic.
- `tests/conftest.py` sets `model_provider="mock"`, `model="mock-fast"` and
  builds the container with an empty provider env (`env={}`) so ambient
  environment variables never leak into tests.

## Lint and type check

```sh
.venv/bin/ruff format --check agent_core tests
.venv/bin/ruff check agent_core tests
.venv/bin/mypy
```

Configuration lives in `pyproject.toml` (line length 100, ruff rules
E/F/I/UP/B/SIM/RUF, mypy strict-ish with `disallow_untyped_defs`).

## CI

`.github/workflows/ci.yml` runs on push to `main`, every pull request and
`workflow_dispatch`, with `contents: read` permissions:

| Job | What it does |
|---|---|
| `lint` | `ruff format --check` and `ruff check` |
| `typecheck` | `mypy` |
| `unit` | `pytest tests/unit` on Python 3.11 and 3.12 |
| `integration` | `pytest tests/integration` (loopback HTTP + restart recovery) |
| `vertical-slice` | `python -m agent_core demo` and asserts the resulting JSON report |
| `security` | runtime deps stay empty, dev deps pinned, no committed secrets/state/keys, secret-pattern scan |

`real-gemini.yml` is a separate **`workflow_dispatch`-only** workflow (never
runs on push/PR) that runs `tests/integration/real_gemini` using the
`GEMINI_API_KEY` Actions secret when a maintainer starts it manually.

## Conventions

- Keep domain logic out of `api/`; handlers parse input and call one service.
- Persist through repository Protocols; do not import `sqlite3` outside
  `persistence/`.
- Validate at boundaries (`ValidationError` for bad input; `ConflictError` /
  `InvalidTransitionError` for state conflicts; `NotFoundError` for missing
  entities) and let `api/` map them to HTTP via `errors.http_status`.
- Never let a tool raise across the `Tool` boundary; return `ToolResult`.
- A tool that declares an `output_schema` must return that shape: the registry
  validates every successful result and turns a mismatch into `invalid_output`.
  Keep the declared schema and the implementation in the same commit.
- Tools that need host capabilities go through `ExtensionHost` (allowlist +
  capability grants + forced approval gate); do not register them directly on
  the built-in registry and do not relax the forced `sensitive` / risk >= `high`
  wrapper.
- Operator-only actions (grants, model config, agent shutdown, approval
  decisions, tool enable/disable, task recovery, session expiry, worker
  start/stop, the audit trail) stay behind `require_operator`;
  `tests/unit/test_authorization.py` checks that against the route table.
- New migrations are **append-only** (add a new `Migration`, never edit an
  existing one).
- No secrets in code or committed state; no runtime dependencies without an
  explicit decision (the CI security job enforces this). Provider credentials
  come from env/secrets only; tests use fake HTTP transports and never real
  keys.
- Provider code lives in `agent_core/providers/`: implement the `ModelProvider`
  protocol, normalize every error into a `ProviderError` subclass, never log
  or persist credentials or prompt content. New providers need no router
  changes (see `docs/PROVIDERS.md`).
- Model-generated tool calls are **proposals**: persist them and gate them
  through `check_tool_permission` + approvals; never execute provider output
  directly. Do not weaken approval argument binding, single-use approvals, or
  terminal-state immutability when extending the model runtime.
- Do not log prompt content by default and never persist prompt/response text
  in `model_invocations`; keep routing explanations and metadata secret-free.
- Documentation lives in `docs/`; keep `docs/API.md` in sync with `routes.py`,
  and keep PROVIDERS/ROUTING/CONFIGURATION/REQUEST_LIFECYCLE/TROUBLESHOOTING
  accurate as the model layer evolves. Clearly mark implemented vs planned.
  `tests/unit/test_docs_consistency.py` fails when a documented endpoint,
  variable, default or transition no longer matches the code.
