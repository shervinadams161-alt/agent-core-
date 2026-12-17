# Repository Investigation

- **Date:** 2026-12-15 (UTC)
- **Branch:** `arena/262a7a0f-agent-core` (base `52ba9cb`)
- **Scope:** read-only investigation of the repository before remediation; every
  finding below was reproduced in-process with the offline providers and
  temporary SQLite databases. No live provider request was made.
- **Baseline at investigation time:** 1 672 passed, 19 skipped; `ruff format
  --check` clean; `ruff check` clean for `agent_core` and `tests` (23
  pre-existing findings in two `scripts/` files); `mypy agent_core` clean
  (112 source files). After the remediation (commit `a6c5d7e`) plus the
  rate-limiter regression fix the suite is 1 737 passed, 19 skipped (the 19
  skips are the opt-in live-provider tests; none was executed).

## 1. Repository shape

| Area | Where | What it is |
|---|---|---|
| Composition root | `agent_core/bootstrap.py` | builds the `Container`: settings, database, migrations, repositories, services, router, workflow engine, API server |
| Configuration | `agent_core/config.py` | frozen `Settings` dataclass, `from_env` parsing, `validate`, `to_public_dict` |
| Errors | `agent_core/errors.py` | error taxonomy mapped to HTTP status codes; `BudgetExceededError` (429, `budget_exceeded`) already existed |
| Providers | `agent_core/providers/` | `ModelProvider` protocol, offline `MockProvider`, `AnthropicProvider`, `GeminiProvider`, `ProviderRegistry`, `ModelRouter`, pricing catalog, retry policy, `CircuitBreaker`, `BudgetLedger`, `ProviderPerformanceTracker` |
| Runtime | `agent_core/runtime/` | `SequentialRuntime` (tool plans), `ModelTaskRunner` (model tasks), shared `RuntimeSupport`, worker loop |
| Persistence | `agent_core/persistence/` | `SqliteDatabase` (WAL, one connection, `BEGIN IMMEDIATE` transaction helper), migrations v1–v8 |
| HTTP API | `agent_core/api/` | hand-rolled router/server, declarative `ROUTES` table in `openapi.py`, route handlers in `routes.py` |
| Auth | `agent_core/permissions/` | static bearer/operator key checks, scoped HMAC agent tokens (`TokenAuthority`), `AuthorizationPolicy.required_scope` |
| Events | `agent_core/events/` | typed `EventType`, `AUDIT_CATEGORIES`, append-only event log |
| Observability | `agent_core/observability/` | JSON logger with redaction, in-memory metrics, `Diagnostics`, in-memory `Tracer` |
| Domains | `agents/`, `sessions/`, `tasks/`, `memory/`, `reasoning/`, `workflow/`, `multi_agent/`, `extensions/`, `tools/`, `lifecycle/` | explicit state machines and services |

The repository is stdlib-only at runtime (`requirements.txt` is empty by
design). Tests are split into `tests/unit` (in-process, no sockets) and
`tests/integration` (real-socket HTTP, restart recovery, opt-in live-provider
tests that skip without credentials).

## 2. Findings investigated

Each finding has an identifier used throughout the remediation documents.

### B-1 — Budget refusal surfaced as `runtime_error`

`ModelTaskRunner._invoke_model` caught `NoCompatibleProviderError`,
`UnsupportedCapabilityError` and `ProviderError`, but not `BudgetExceededError`.
A refusal raised by `BudgetLedger.reserve` therefore fell through to
`_fail_unexpected`, which records the invocation as an unexpected exception
and fails the task with `task.error.code = "runtime_error"`.

Reproduced in-process: with `BudgetLedger` exhausted, executing a model task
produced `task.error.code == "runtime_error"` and the invocation record carried
`classification = "runtime_error"` instead of any budget classification. The
`budget_exceeded` code itself already existed in `errors.py` (HTTP 429) and was
already a non-retryable code in the runtime error table; only the model-task
edge was missing.

### B-2 — Budget limits were not configurable and not observable

`bootstrap.py` constructed `BudgetLedger(database=db)` without `BudgetLimits`,
so the compiled-in default (`100 000` tokens, `10.0` USD, unknown pricing
allowed) was the only option. There was:

- no `Settings` field and no `AGENT_CORE_*` variable for the ceilings;
- no `budget` block in `GET /v1/config` (`to_public_dict`);
- no `budget` section in `GET /v1/diagnostics` and no `to_dict` on
  `BudgetSnapshot`;
- no way to clear the ledger after a rollover or incident — an exhausted
  ledger stayed exhausted for the lifetime of the database;
- `BudgetExceededError` raised without a machine-readable `details.reason`.

A probe confirmed the ledger refuses the 33rd call at the compile-time default
and that the dollar ceiling silently does not apply to models without pricing
(the default pricing catalog has no entries for Anthropic or Gemini; the mock
provider declares pricing).

### B-3 — No default model configured meant routing failure even with one provider

`ModelRouter._requested_identity` returned `(None, None, "default")` when the
request named neither provider nor model and no configured default existed.
`_evaluate` then produced an empty candidate list and routing raised
`NoCompatibleProviderError`, even when exactly one provider was registered or
when the offline `mock` provider was present. `POST /v1/models/route` showed
`configured_providers` populated but no candidates.

The existing tests pin that an empty registry and ambiguous non-mock providers
still raise `no_compatible_provider`, so the fix had to be registry-aware and
conservative rather than a blanket "first provider wins".

### B-4 — Authorization scope table drift

`AuthorizationPolicy._EXACT` contained 11 keys that no longer correspond to any
route in the route table: they named a goal-detail path, a statistics path, a
memory-search path, a worker-status path, several agent and task sub-resource
paths (permissions summary, model-config read, executions, proposals,
approvals, enqueue) that were removed or renamed, and a legacy agent update
path. Conversely, 11 bearer-authenticated routes fell through
to the `"operator:admin"` default in `required_scope` instead of being given
an explicit scope, so a scoped agent token without `operator:admin` was
rejected there for the wrong reason and the table did not describe the live
surface. No test compared the scope table against `ROUTES`.

### B-5 — Session transitions dropped the request actor

`SessionService.activate/idle/close/fail` did not accept an actor and always
recorded the `transition()` default `"operator"`. Every API-driven transition
— including one made by a scoped agent token — was therefore audited as
`actor = "operator"`. `expire_due` correctly records `"system"`.

### B-6 — Tool idempotency key ignored the arguments

`SequentialRuntime._run_step` built the idempotency key as
`f"{agent.id}:{task.id}:{index}:{step.tool}"` — agent, task, step position and
tool name, but not the resolved arguments. Two invocations of the same step
position and tool with different arguments (for example after a manual retry
with an edited plan, or a `{"$from": ...}` reference that resolves to a new
value) would share one cache entry and the second would silently reuse the
first result. The key is stored in `tool_idempotency` (migration v6) and is
looked up before execution.

### B-7 — Streaming fallback was documented and half-wired

The `ModelRouter` constructor accepted `allow_stream_fallback` and stored it,
but `stream()` never read it: only the first compatible candidate was tried,
and any pre-output failure propagated. Documentation described this as a known
limitation ("reserved and unused") in `ROUTING.md`, `LIMITATIONS.md`,
`TROUBLESHOOTING.md`, `SECURITY.md`, `PROVIDERS.md`, `GEMINI.md`, consistent
with the code and inconsistent with the non-streaming path which does fall
back on fallback-eligible errors.

### B-8 — Documentation drift

Verified inconsistencies against the code:

| Claim in docs | Code |
|---|---|
| "migrations are not atomic" (`ARCHITECTURE.md`, `LIMITATIONS.md`, `SECURITY.md`, `MANAGEMENT_CORE_AUDIT.md`, `MANAGEMENT_CORE_ROADMAP.md`) | `apply_migrations` runs each migration and its `schema_migrations` row in one transaction (`test_migration_failure_rolls_back_ddl_and_retry_succeeds` pins it) |
| "ten operator-only routes" (`SECURITY.md`, `MANAGEMENT_CORE_AUDIT.md`, `MANAGEMENT_CORE_ROADMAP.md`, `README.md`, `API.md`) | 13 routes carry `auth="operator"` including `/v1/sessions/expire`, `/v1/tools/{name}`, `/v1/audit`, `/v1/tokens`, `/v1/supervisor/coordinate`; the pinned test set was 12 and `API.md` listed only 7 in its authentication table |
| "62 routes" (`MANAGEMENT_CORE_AUDIT.md`) | 71 before the remediation (72 after adding the budget reset route) |
| "six categories" / "seven categories" for audit (`MANAGEMENT_CORE_AUDIT.md`, `LIMITATIONS.md`) | 7 before the remediation (8 after adding the `budget` category) |
| stale verification statistics in `MANAGEMENT_CORE_AUDIT.md` and `MANAGEMENT_CORE_ROADMAP.md` (1 553 passed, 149 files, 83 source files, 65 doc-consistency tests, 154 authorization tests) | 1 672 passed, 112 source files, 189 formatted files, 95 and 201 tests respectively at baseline |
| "Deep Integration Endpoints" table in `API.md` | rows were not written as `METHOD /path`, so they were not checked by the documentation gate |
| `.env.example` contained two placeholder lines (`# AGENT_CORE_REASONING_=`, a bare prefix) that documented nothing | replaced by the documented reasoning keys listed as comments |
| `TASKS.md` / `LIMITATIONS.md` "no idempotency key or result cache" | step checkpoints and `tool_idempotency` exist since migration v6 |
| `FINAL_REPOSITORY_AUDIT.md` W-6 "unknown pricing not configurable" | resolved by B-2 |
| `ROUTING.md` candidate resolution table did not describe the no-default case | B-3 changes it |
| `API.md` `/v1/config` block list omitted `budget`; `/v1/diagnostics` JSON sample omitted `budget` | B-2 adds it |

### B-9 — Missing investigation documents

`docs/REPOSITORY_INVESTIGATION.md`, `docs/TECHNICAL_RESEARCH.md` and
`docs/REMEDIATION_PLAN.md` did not exist. The documentation gate requires the
README to link every file in `docs/`, so any new document has to be linked
from `README.md` and must itself obey the documentation rules (no invented
route, no invented variable, resolvable relative links).

## 3. Constraint map (what the remediation could not break)

Read from the test suite before editing:

- `tests/unit/test_docs_consistency.py`: every route in `ROUTES` is named in
  `API.md`; no document names a `METHOD /v1/...` that is not in `ROUTES`; every
  `AGENT_CORE_*` variable the runtime names is documented in `CONFIGURATION.md`
  and listed in `.env.example`; documented defaults match
  `Settings.from_env({})`; lifecycle and tool tables match the code; relative
  links resolve; the README names every file in `docs/`.
- `tests/unit/test_authorization.py`: the handler for every operator route
  contains `require_operator(`; the handler for every non-operator route does
  not; every non-public route answers `401` without a token; every operator
  route answers `401` without the operator key and when no key is configured.
- `tests/unit/test_openapi.py`: `build_router(container).routes() ==
  route_keys()` (same order), no duplicate method/path, and the operator set is
  pinned explicitly.
- `tests/unit/test_model_runtime.py`: `c.router.defaults == ("mock",
  "mock-fast")`, the `no_compatible_provider` invocation shape, provider
  retries (3 attempts / 2 retries), context overflow accepting `runtime_error`
  in one legacy test, and `_with_script` swapping `model_runner._router`.
- `tests/unit/test_router.py`: unknown model raises `no_compatible_provider`;
  empty registry raises with `configured_providers == []`; explicit fallback
  only via `FallbackPolicy`.
- `tests/unit/test_budget_ledger_persistence.py`: reservation, settlement,
  uncertain state, `BEGIN IMMEDIATE` atomicity across connections, rollback.
- `tests/unit/test_audit_api.py`: the exact category set is pinned.
- `tests/integration/test_deep_integration_repairs.py`: the persisted
  idempotency key is asserted directly against `SqliteToolIdempotencyStore`.
- `tests/unit/test_api_hardening.py`: diagnostics sections and degraded/failing
  rules, including an unreachable database.

## 4. Method

1. Read every module under `agent_core/`, cross-checked with the declarative
   `ROUTES` table and the documentation.
2. Ran the full suite, `ruff format --check`, `ruff check` and `mypy` to record
   the baseline.
3. Probed the four behavioural defects (budget refusal, budget limits,
   registry-aware default, idempotency key collision) with in-process scripts
   against temporary SQLite databases.
4. Ran consistency scripts comparing `ROUTES` with router registrations, the
   handler AST, `AuthorizationPolicy._EXACT` and the documentation tables.
5. Recorded the constraints above so that documentation and tests would be
   updated only where the implementation intentionally changed.

The resulting decisions and the reasoning behind them are in
[`TECHNICAL_RESEARCH.md`](TECHNICAL_RESEARCH.md); the executed plan is in
[`REMEDIATION_PLAN.md`](REMEDIATION_PLAN.md).
