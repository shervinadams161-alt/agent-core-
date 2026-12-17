# Remediation Plan

Plan, executed changes and verification for the findings in
[`REPOSITORY_INVESTIGATION.md`](REPOSITORY_INVESTIGATION.md). The reasoning
behind each decision is in [`TECHNICAL_RESEARCH.md`](TECHNICAL_RESEARCH.md).

- **Branch:** `arena/262a7a0f-agent-core`
- **Date:** 2026-12-15 (UTC)
- **Baseline:** 1 672 passed, 19 skipped; after the remediation (including the
  rate-limiter fix): 1 737 passed, 19 skipped

## 1. Work items

| ID | Item | Outcome |
|---|---|---|
| B-1 | Budget refusal surfaced as `runtime_error` | model task fails with `budget_exceeded`; invocation recorded as `not_sent`/`not_received`, `classification = budget` |
| B-2 | Budget limits not configurable/observable, no reset | `AGENT_CORE_BUDGET_MAX_TOKENS`, `AGENT_CORE_BUDGET_MAX_COST_USD`, `AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING`; wired into `BudgetLedger`; `budget` block in `/v1/config` and `/v1/diagnostics`; `POST /v1/budget/reset` (operator, `confirm`) + `budget.reset` audit event + `budget` audit category |
| B-3 | No default model ⇒ routing failure despite a usable provider | registry-aware default: prefer `mock`, else a single provider, else still `no_compatible_provider` |
| B-4 | Stale/undocumented entries in the authorization scope table | 11 stale keys removed; 11 bearer routes given explicit `operator:admin`; tests pin the table against `ROUTES` |
| B-5 | Session transitions dropped the request actor | `activate/idle/close/fail` accept `actor`; API records `agent:<id>` or `operator` |
| B-6 | Tool idempotency key ignored arguments | key includes a hash of the canonical resolved arguments |
| B-7 | Streaming fallback half-wired / docs inconsistent | pre-output fallback for fallback-eligible errors; partial output never rerouted |
| B-8 | Documentation drift | corrected atomicity, counts, operator routes, audit categories, stale stats, `.env.example`; new behaviours documented |
| B-9 | Investigation documents missing | `REPOSITORY_INVESTIGATION.md`, `TECHNICAL_RESEARCH.md`, `REMEDIATION_PLAN.md` created and linked from `README.md` |
| B-10 | Rate limiter reported `X-RateLimit-Reset: 61` on a fresh 60 s window on Python 3.12 | reset seconds computed as `window - elapsed` so a fresh window reports exactly `60`; deterministic regression tests with injected clocks |

## 2. Code changes

### Core

- `agent_core/config.py` — three `Settings` fields with env parsing
  (`_int`/`_float`/`_parse_bool`), validation (range, finite, boolean), and a
  `budget` block in `to_public_dict()`.
- `agent_core/bootstrap.py` — `BudgetLedger(BudgetLimits(...), database=db)`
  and `Diagnostics(..., budget_ledger=budget_ledger)`.
- `agent_core/providers/intelligence.py` — `BudgetSnapshot.to_dict()`,
  `BudgetLedger.limits` property, `BudgetLedger.reset()`, and `details.reason`
  on every `BudgetExceededError` (`token_budget`, `cost_budget`,
  `unknown_pricing`).
- `agent_core/providers/router.py` — `_provider_default_model`,
  `_auto_default_provider`, expanded `_requested_identity`; `stream()`
  rewritten with pre-output fallback, mutable `RoutedStream`, and budget
  settlement per attempt; `allow_stream_fallback` now defaults to `True` and is
  honoured.
- `agent_core/runtime/model_executor.py` — `except BudgetExceededError` branch
  that records the failed invocation and fails the task with `budget_exceeded`.
- `agent_core/runtime/executor.py` — `_idempotency_key(...)` with argument
  hashing; `_run_step` uses it.
- `agent_core/sessions/service.py` — `actor: str = "operator"` on
  `activate/idle/close/fail`, forwarded to `transition`.
- `agent_core/permissions/authorization.py` — `_EXACT` rewritten: 69 live
  entries, one per non-public route; no stale keys; the 11 bearer
  operational routes carry `operator:admin` explicitly.
- `agent_core/events/contracts.py` — `EventType.BUDGET_RESET` and the `budget`
  audit category.
- `agent_core/observability/diagnostics.py` — protocol for the ledger, optional
  `budget_ledger` argument, `_budget()` section, `budget` key in `snapshot()`
  (`null` when the database is unreachable).
- `agent_core/api/routes.py` — `_request_actor(request)`; session transition
  handlers pass it; `reset_budget` handler (operator key, `confirm` validation,
  reset, `budget.reset` event, response `{"removed", "budget"}`); route
  registered last to match the table order.
- `agent_core/api/openapi.py` — `POST /v1/budget/reset` spec appended in
  registration order (78 routes total: the six `/v1/plans` routes added by the multi-step planning engine after the original 72).
- `agent_core/observability/ratelimit.py` — `reset_seconds` is computed as
  `math.ceil(self._window - (now - started))` instead of
  `math.ceil(started + self._window - now)`. On the first request of a window
  `started == now`, and for some `time.monotonic()` values (for example
  `1000.0869388326295`) the old expression rounds to `60.000000000000114`,
  which `ceil` turned into `61` in `X-RateLimit-Reset` and `Retry-After`.

### Documentation

- `docs/API.md` — authentication table lists all 13 operator routes; `/v1/config`
  and `/v1/diagnostics` describe the `budget` block; error taxonomy row for
  `budget_exceeded`; `POST /v1/budget/reset` section; session transitions
  describe the actor; audit category table adds `budget`; Deep Integration
  table quoted as routes (`METHOD /path`) so the gate checks it and includes
  the reset endpoint.
- `docs/CONFIGURATION.md` — provider budget ledger section (three variables,
  bounds, unknown-pricing advisory, reset endpoint).
- `.env.example` — the three budget variables with their defaults; stale
  `AGENT_CORE_REASONING_=` lines replaced by a comment describing the real
  prefix keys.
- `docs/OBSERVABILITY.md` — diagnostics `budget` signal and the eighth audit
  category.
- `docs/SECURITY.md` — migration atomicity corrected; streaming rule corrected;
  operator-route count 13 with the scoped-token rule.
- `docs/ARCHITECTURE.md`, `docs/LIMITATIONS.md` — migration atomicity; streaming
  fallback rule; idempotency key with arguments; unknown-pricing advisory; eight
  audit categories (nine after the `planning` category).
- `docs/ROUTING.md` — candidate resolution table including the registry-aware
  default; streaming section rewritten; budget variables in the summary.
- `docs/TROUBLESHOOTING.md`, `docs/PROVIDERS.md`, `docs/GEMINI.md` — streaming
  fallback behaviour; `budget_exceeded` troubleshooting section.
- `docs/TASKS.md`, `docs/LIFECYCLE.md` — idempotency/result cache description;
  `budget_exceeded` model-task failure code.
- `README.md` — operator route description (13 routes); repository layout and
  documentation table include the three new documents.
- `docs/MANAGEMENT_CORE_AUDIT.md`, `docs/MANAGEMENT_CORE_ROADMAP.md`,
  `docs/FINAL_REPOSITORY_AUDIT.md` — counts and status updated with a note of
  what the remediation changed; W-6 marked resolved.
- `docs/REPOSITORY_INVESTIGATION.md`, `docs/TECHNICAL_RESEARCH.md`,
  `docs/REMEDIATION_PLAN.md` — created.

## 3. Test changes

New regression tests:

- `tests/unit/test_model_runtime.py::TestModelBudgetFailure` — budget refusal
  fails as `budget_exceeded` with the right invocation record; settings reach
  the ledger.
- `tests/unit/test_budget_ledger_persistence.py` — reset (persisted and
  in-memory), refusal reasons, snapshot serialisation.
- `tests/unit/test_router.py::TestRegistryAwareDefaults` — mock preference,
  single provider, ambiguity, provider without configured default model.
- `tests/unit/test_router.py::TestStreamFallback` — pre-output fallback with
  budget settlement, no reroute after partial output, non-eligible error,
  disable switch.
- `tests/unit/test_authorization.py::TestScopeTable`,
  `TestScopedTokenOnBearerRoutes` — table matches `ROUTES`; scoped tokens
  without `operator:admin` are refused on the 11 bearer admin routes;
  `operator:admin` reaches them; operator-key routes reject scoped tokens.
- `tests/unit/test_configuration.py::TestBudgetConfiguration` — defaults, env
  parsing, invalid values fail closed, public config block, zero is valid.
- `tests/unit/test_api_hardening.py::TestBudgetResetEndpoint` and the
  diagnostics budget assertions — operator key, confirmation, ledger cleared,
  audit event, audit category, `budget: null` when unreachable.
- `tests/unit/test_sessions.py` — actor recorded from method argument and from
  the API request.
- `tests/unit/test_ratelimit.py::TestDecisions::test_reset_seconds_on_a_fresh_window_is_exactly_the_window`
  and `test_reset_seconds_stays_correct_across_a_window_rollover` —
  deterministic `_Clock` values that failed under the old arithmetic report
  exactly 60 seconds on a fresh window.

Updated pins (justified):

- `tests/unit/test_openapi.py` — operator set 12 → 13 (`POST /v1/budget/reset`).
- `tests/unit/test_audit_api.py` — category set 7 → 8 (`budget`).
- `tests/integration/test_deep_integration_repairs.py` — idempotency key is
  computed through `SequentialRuntime._idempotency_key` and a different
  argument set is asserted to miss the cache.

## 4. Verification

Executed on the working tree after all changes (offline, Python 3.11.2; the
rate-limiter regression was additionally run on Python 3.12.16):

- `.venv/bin/python -m pytest tests -o 'addopts=' -q -ra -p no:cacheprovider`
  — **1 737 passed, 19 skipped** (baseline 1 672 passed, 19 skipped; the 19
  skips are the opt-in live-provider tests).
- `tests/unit` — **1 703 passed**; `tests/integration` — **34 passed, 19 skipped**.
- The full suite was also run on a locally built Python 3.12.16 interpreter:
  **1 737 passed, 19 skipped**.
- `.venv/bin/ruff format --check agent_core tests` — 189 files already
  formatted.
- `.venv/bin/ruff check agent_core tests` — all checks passed.
- `.venv/bin/mypy agent_core` — success, 112 source files.
- `git diff --check` — clean.

Pre-existing `scripts/` findings (`scripts/benchmark_unified.py` and
`scripts/run_pytest_compat.py`: formatting and lint) were left untouched to
keep the change scoped, as recorded in `FINAL_REPOSITORY_AUDIT.md`.

## 5. Remaining notes

- The dollar ceiling is advisory for providers without pricing metadata unless
  `AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING=true`; this is documented rather
  than papered over with invented pricing.
- `BudgetLedger.reset()` erases accounting history by design; it is an
  operator-only action and emits `budget.reset` so the action is itself
  recorded in the event log.
- No live provider call was made; the 19 skipped tests remain the precondition
  for any provider-related release claim.
