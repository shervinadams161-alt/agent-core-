# Development

## Requirements

- Python **3.11+** (uses `StrEnum`, `tomllib`-era typing, `X | Y` unions).
- No runtime dependencies — the runtime is stdlib-only (`sqlite3`,
  `http.server`). Dev tooling is pinned in `requirements-dev.txt`.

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
```

Environment variables (see `.env.example`): `AGENT_CORE_DB_PATH`,
`AGENT_CORE_API_HOST`, `AGENT_CORE_API_PORT`, `AGENT_CORE_API_TOKEN`,
`AGENT_CORE_OPERATOR_KEY`, `AGENT_CORE_LOG_LEVEL`, `AGENT_CORE_MAX_BODY_BYTES`,
`AGENT_CORE_APPROVAL_TTL_SECONDS`. Tokens/keys are never stored in source.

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
  runtime, persistence units, API handlers via the router in-process.
- `tests/integration/` — real HTTP over an ephemeral loopback port, and full
  state recovery across a fresh container on the same SQLite file.
- Every test uses a temporary SQLite database (`tmp_path`) and `log_level=ERROR`.
- `ManualClock` makes approval-expiry tests deterministic.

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

## Conventions

- Keep domain logic out of `api/`; handlers parse input and call one service.
- Persist through repository Protocols; do not import `sqlite3` outside
  `persistence/`.
- Validate at boundaries (`ValidationError` for bad input; `ConflictError` /
  `InvalidTransitionError` for state conflicts; `NotFoundError` for missing
  entities) and let `api/` map them to HTTP via `errors.http_status`.
- Never let a tool raise across the `Tool` boundary; return `ToolResult`.
- New migrations are **append-only** (add a new `Migration`, never edit an
  existing one).
- No secrets in code or committed state; no runtime dependencies without an
  explicit decision (the CI security job enforces this).
- Documentation lives in `docs/`; keep `docs/API.md` in sync with `routes.py`.
