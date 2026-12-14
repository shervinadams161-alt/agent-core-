# SELF Agent Core

Runtime foundation for registerable, permissioned agents: agents, sessions,
tasks, explicit lifecycle state machines, default-deny tool permissions,
operator approvals for sensitive operations, SQLite persistence, structured
events/tracing, and a versioned HTTP API.

**Phase 1 scope.** This repository implements the agent *control plane*
foundation. It deliberately contains **no AI model provider integration, no
model router and no multi-agent orchestrator** — those are later phases. The
built-in tools are safe, deterministic mock tools (`echo`, `time.now`,
`math.evaluate`, `text.summarize`, plus the sensitive `mock.publish_report`);
there is no shell execution and no host access.

## Quick start

```sh
python3 -m venv .venv
.venv/bin/pip install --quiet -r requirements-dev.txt

# 1. Run the vertical slice in-process and print a JSON report
.venv/bin/python -m agent_core demo --db var/demo.db

# 2. Run the HTTP API (binds 127.0.0.1:8430 by default)
.venv/bin/python -m agent_core serve --port 8430
# in another shell:
curl -s http://127.0.0.1:8430/v1/health

# 3. Run the test suite
.venv/bin/python -m pytest tests/unit -q
.venv/bin/python -m pytest tests/integration -q
```

With `AGENT_CORE_API_TOKEN` set, every non-public route requires
`Authorization: Bearer <token>`. Without a token the server refuses to bind
any non-loopback address. `AGENT_CORE_OPERATOR_KEY` (sent as `X-Operator-Key`)
is required for permission changes and approval decisions — setting it is
optional; it is **disabled** when unset.

Copy `.env.example` for the full set of environment variables.

## Repository layout

```
agent_core/
  agents/          agent definitions and lifecycle (register, get, configure, transition, grant)
  tasks/           task creation, plan validation, transitions, history, approvals
  sessions/        session lifecycle bound to an agent
  context/         execution context construction (structural; no prompts/memory)
  tools/           tool contracts, registry, schema validation, safe built-in tools
  permissions/     default-deny policy, sensitive-tool approval decisions
  events/          internal event contracts, persisted append-only event bus
  persistence/     SQLite database, migrations, repository interfaces + implementations
  runtime/         provider-independent executor (sequential plan runtime)
  observability/   structured JSON logging, trace contexts and spans
  api/             versioned /v1 HTTP API (stdlib ThreadingHTTPServer) + CLI
  lifecycle/       explicit state machines for agents, sessions, tasks
  bootstrap.py     composition root (dependency injection)
  config.py        typed env configuration with safe defaults
  errors.py        error taxonomy mapped to HTTP status codes
tests/
  unit/            fast tests (no sockets, no network)
  integration/     real-socket HTTP tests + restart recovery
docs/              ARCHITECTURE, API, LIFECYCLE, SECURITY, DEVELOPMENT, LIMITATIONS
.github/workflows/ ci.yml (lint, typecheck, unit, integration, vertical slice, security)
```

## The Phase 1 vertical slice

`python -m agent_core demo` (and the API tests) exercise the full workflow:

1. Register an agent with explicit tool grants.
2. Retrieve its configuration (effective permissions + tool schemas).
3. Create and activate a session.
4. Create a task for that agent in that session.
5. Validate the requested operation (plan contract) and permissions (default-deny).
6. Execute a safe mock tool through the tool registry (schema-validated).
7. Update task and agent states through the state machines.
8. Persist the task, its transitions, the tool execution and events.
9. Retrieve the execution history.

Restart the process against the same SQLite file and the state is still there
(`tests/integration/test_restart_recovery.py`).

## Documentation

| Document | Contents |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | module boundaries, dependency injection, data flow |
| [`docs/API.md`](docs/API.md) | HTTP API reference and interface contracts |
| [`docs/LIFECYCLE.md`](docs/LIFECYCLE.md) | state machines and transition rules |
| [`docs/SECURITY.md`](docs/SECURITY.md) | security model, trust boundaries, non-goals |
| [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md) | known limitations and missing functionality |
| [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md) | local setup, tests, CI, conventions |

## Constraints honored in Phase 1

- Runtime is **stdlib-only** (Python 3.11+): SQLite via `sqlite3`, HTTP via
  `http.server`. Dev tooling (pytest, ruff, mypy) is pinned in
  `requirements-dev.txt`; CI fails if `requirements.txt` gains a dependency.
- No secrets in source: tokens/operator keys come from environment variables
  only and are never logged or returned by the API.
- No shell execution, no host filesystem/network access from tools.
- No modifications to the `dev-environment` repository.
