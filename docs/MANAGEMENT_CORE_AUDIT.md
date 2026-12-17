# Management Core Audit

Audit date: 2026-12-14. Auditor: the Agent Mode session working on branch
`arena/769e6526-agent-core`. Every finding below is based on direct inspection
of the repository, the open pull request and the existing documentation. Where
a statement was verified by running code, the command and its result are given.

## 1. Scope and method

The mission brief asks for an audit of "the existing architecture" and refers to
existing Gemini and Anthropic integrations. The repository state required a
preliminary finding before anything else could be audited.

### 1.1 Repository state (verified)

| Fact | Evidence |
|---|---|
| `main` contains a single file, `README.md` (`# agent-core-`, 14 bytes) | `git ls-tree -r main` → 1 file |
| The implementation is **not** on `main`; it lives on branch `arena/e1ce0f85-agent-core` (head `15621d9`) and is proposed by open pull request **#1** ("Agent Core: Phase 1 + 1.1 + 2 + Gemini supplement"), 20 commits, 114 files | `git ls-remote origin`, `gh pr view 1` |
| This session's branch `arena/769e6526-agent-core` was created from the same empty base commit `f6da917` | `git log --oneline` before any change |
| The PR head builds and passes its own checks | re-run in this session, see §1.3 |

**Decision taken.** Rather than recreate a parallel implementation on an empty
branch (which would violate "do not recreate existing functionality
unnecessarily" and "support existing Gemini and Anthropic integrations"), this
branch was fast-forwarded to the PR #1 head `15621d9`. No commit was made on
any other branch and PR #1 was not modified. Phase 3 work is therefore a
continuation of the PR #1 architecture, not a rewrite.

### 1.2 What was inspected

All 61 source modules (`agent_core/`, 13,149 lines), all 34 test modules
(9,206 lines), all 12 documents in `docs/`, both workflows in
`.github/workflows/`, `pyproject.toml`, `requirements*.txt`, `.env.example`
and the full migration history.

### 1.3 Baseline verification (executed in this session)

The PR head was exported to a scratch directory and checked with the pinned
tool chain (Python 3.11.2, pytest 8.3.4, ruff 0.8.6, mypy 1.14.1):

| Check | Command | Result |
|---|---|---|
| Format | `ruff format --check .` | 92 files already formatted |
| Lint | `ruff check .` | All checks passed |
| Types | `mypy` | Success: no issues found in 61 source files |
| Tests | `python -m pytest tests` | **495 passed, 19 skipped** in 4.02 s |

The 19 skips are the opt-in live suites: 18 real-Gemini tests
(`tests/integration/real_gemini/`, gated on `GEMINI_API_KEY` **and**
`AGENT_CORE_REAL_GEMINI_TESTS=1`) and 1 live-Anthropic test
(`tests/integration/test_live_provider_optional.py`). **No live provider test
was executed** — this sandbox has no provider credentials. The PR description
reports the same numbers; they are reproduced here independently.

### 1.4 Connected apps

Linear, Notion and Supabase were enabled for this conversation. Read-only calls
to each connector (`list_projects`, `get_projects`, `search`) were rejected by
the connector layer with JSON-schema validation errors before reaching the
apps, so **no external artefact (roadmap, schema, database) could be confirmed
or used**. Nothing in this audit depends on them, and no write was attempted.

## 2. Architecture as found

Layered, dependency-injected, stdlib-only runtime (Python ≥ 3.11; SQLite via
`sqlite3`, HTTP via `http.server`, provider HTTP via `urllib.request`).

```
api/ (/v1 HTTP, CLI)
  └─ bootstrap.Container  ── composition root, the only place objects are built
       ├─ agents/  sessions/  tasks/ (service, approvals, proposals, plan)
       ├─ runtime/ (SequentialRuntime + ModelTaskRunner + RuntimeSupport)
       ├─ providers/ (base, mock, anthropic, gemini, registry, router, retry, http, config)
       ├─ context/ (structural builder + model context/budget/redaction)
       ├─ tools/  permissions/  events/  observability/
       └─ persistence/ (SqliteDatabase, append-only migrations, repositories)
lifecycle/  errors.py  models.py  clock.py  ids.py  config.py
```

Durable guarantees that are already implemented and must be preserved:

* explicit state machines for agents, sessions, tasks (`lifecycle/machines.py`);
* compare-and-set writes for task status, approvals and proposals;
* default-deny tool permissions with exact-argument, single-use operator
  approvals (`permissions/policy.py`, `tasks/approvals.py`);
* every model tool call is a persisted **proposal** that passes the same gate
  before execution (`tasks/proposals.py`, `runtime/model_executor.py`);
* no prompt text or credentials in `model_invocations`; secret redaction before
  content reaches a model (`context/model_context.py`);
* no silent model substitution (`providers/router.py`).

## 3. Findings by management core

Status legend: **Done** (implemented and tested), **Partial** (works but has
gaps named below), **Missing** (no implementation).

### A. Agent lifecycle management — Partial

| Requirement | Status | Evidence / gap |
|---|---|---|
| Creation and registration | Done | `agents/service.py::register` (name/version validation, unique name) |
| Initialization | Partial | `activate=True` moves `registered → ready`; there is no explicit initialize hook or readiness check against the tool registry at activation time |
| Shutdown | Missing | No graceful stop: nothing cancels or drains an agent's tasks, no `shutdown` operation |
| Status tracking | Done | `AgentStatus` machine, `agent.status_changed` events |
| Health tracking | Missing | No per-agent health view (active tasks, recent failures, last activity) |
| Configuration management | Done | `configuration()`, `update_permissions()`, `update_model_config()` (operator-only) |
| Isolation | Partial | Tasks/sessions are scoped by `agent_id` (FK `RESTRICT`), but agent status writes are **not** compare-and-set (`AgentService._transition` → `uow.agents.update` is read-modify-write), so a concurrent suspend can be clobbered by the runtime's `busy → ready` release |
| Lifecycle error handling | Done | invalid transitions raise `InvalidTransitionError` with allowed targets |
| Multiple instances and coordination | Missing | Agents are independent; no cross-agent dependency or coordination primitive |

### B. Task management — Partial

| Requirement | Status | Evidence / gap |
|---|---|---|
| Creation and execution state | Done | `tasks/service.py`, plan validation at creation (`tasks/plan.py`) |
| Scheduling | Missing | `POST /v1/tasks/{id}/execute` runs inline; no queue, no scheduler, no `not_before` |
| Priorities | Missing | `Task` has no priority |
| Dependencies | Missing | `StepPlan` has only `tool` + `arguments`; no step ids, no task dependencies |
| Cancellation | Done | cooperative, checked at every step boundary (`runtime/executor.py`) |
| Retry policies | Missing | "a failed task is terminal" (`docs/LIMITATIONS.md`); `RetryPolicy` exists for provider calls only |
| Timeout handling | Missing | `TaskStatus.TIMED_OUT` is declared but **never produced** (stated in `LIMITATIONS.md`) |
| History and execution metadata | Done | `task_transitions`, `tool_executions`, `approvals`, `model_invocations`, `tool_proposals` |
| Failure recovery | Partial | approval hand-off resumes a task; a task left `running` by a crash is never recovered; resume position is derived from the `tool_calls` counter, not from persisted per-step state |
| Queue management | Missing | no queue object, no runnable-task query, no worker |

### C. Session management — Partial

| Requirement | Status | Evidence / gap |
|---|---|---|
| Persistent sessions | Done | `sessions` table, `SessionService` |
| Lifecycle | Done | `created/active/idle/closed/failed` machine |
| Expiration | Missing | no TTL, no idle expiry, no activity timestamp |
| Context association | Done | `ConversationService` transcript, dedupe by `(session_id, dedupe_key)` |
| Recovery after restart | Done | `tests/integration/test_restart_recovery.py` (state, pending approval, resume after restart) |
| Isolation | Done | one agent per session; task creation rejects a foreign session |
| History and metadata | Done | `messages` table, session `metadata` |

### D. Memory management — Missing

The only memory is the bounded per-session transcript (500 messages, 32,000
characters each, `sessions/conversation.py`). There is no long-term store, no
structured record, no retrieval or ranking, no conflict resolution, no
retention or expiry, no memory permissions and no pluggable backend. The
README and `LIMITATIONS.md` both state this explicitly. **Nothing in this area
is claimed to work.**

### E. Model and provider management — Partial (strongest core)

| Requirement | Status | Evidence / gap |
|---|---|---|
| Provider registration / configuration | Done | `providers/registry.py`, `providers/config.py` (typed, validated, env-only credentials) |
| Model discovery | Partial | Gemini implements read-only `GET /v1beta/models`; Anthropic has a static catalogue; discovery is not exposed through the API |
| Capability metadata | Done | `ModelCapabilities`, per-model `ModelSpec` |
| Health checks | Partial | failure counters + cooldown in memory only; state is lost on restart |
| Request routing | Done | deterministic `ModelRouter.plan` with explanations, no silent substitution |
| Retry and fallback | Done | bounded exponential backoff, retry-after honoured, explicit `FallbackPolicy` |
| Rate-limit handling | Partial | reacts to provider 429 (`ProviderRateLimitError`, `retry_after_seconds`); no client-side limiter or quota accounting |
| Token and usage tracking | Partial | per-invocation usage persisted; no aggregated statistics |
| Error normalization | Done | seven classifications in `errors.py` |
| Gemini / Anthropic compatibility | Done | `providers/gemini.py`, `providers/anthropic.py` over stdlib HTTP + SSE, unit-tested with fake transports |

### F. Execution orchestration — Partial

| Requirement | Status | Evidence / gap |
|---|---|---|
| Multi-step execution | Done | up to 20 sequential steps (`MAX_STEPS`) |
| Execution state tracking | Partial | task-level only; no persisted step state |
| Step dependencies | Missing | steps are a flat list |
| Checkpoints | Partial | approval hand-off is a checkpoint; completed steps are inferred from `tool_calls`, not stored |
| Recovery and retry | Missing | no task-level retry; no crash recovery |
| Cancellation | Done | cooperative; in-flight tool runs to completion |
| Structured reports | Partial | `ExecutionReport` = task + completed flag + executions + pending approval id |
| Controlled tool invocation | Done | permission → approval → schema validation → execution, identical for plan steps and model proposals |
| Observable states | Partial | task transitions are observable; step attempts are not |

### G. Permission and approval management — Partial (strong)

| Requirement | Status | Evidence / gap |
|---|---|---|
| Centralized policies | Done | pure `check_tool_permission` |
| Risk classification | Missing | binary `sensitive` flag only; no risk levels |
| Human approval workflow | Done | request → decide → consume, atomic CAS |
| Approval expiration | Done | TTL, lazy expiry on every read/decide/cancel |
| Audit trails | Partial | security-relevant events exist in the append-only `events` table; there is no audit query or category model |
| Least privilege | Done | default-deny; model only sees granted tools |
| Sensitive operation handling | Done | exact-argument binding, single-use approvals, terminal states immutable |

### H. Tool management — Partial

| Requirement | Status | Evidence / gap |
|---|---|---|
| Registration and discovery | Done | `ToolRegistry`, `GET /v1/tools` |
| Metadata and schemas | Done | `ToolSpec` with input/output schema, tags, version |
| Input validation | Done | JSON-Schema subset, unknown properties rejected |
| Permission requirements | Done | grant + `sensitive` flag |
| Execution timeouts | Missing | tools run synchronously without a bound |
| Error handling | Done | structured `ToolResult` failures; unexpected exceptions become `internal_tool_error` |
| Execution logs | Done | `tool_executions` rows (including denials) + events |
| Enable/disable | Missing | registry has no enable state |
| Output validation | Missing | `output_schema` is declared but never checked |
| Extension interface | Missing | no manifest, host or capability model for future browser/filesystem/terminal/external tools |

### I. Configuration and secret management — Partial

| Requirement | Status | Evidence / gap |
|---|---|---|
| Centralized configuration | Done | `config.py::Settings`, provider config |
| Environment-specific settings | Missing | one profile; no development/test/production distinction |
| Secret isolation | Done | credentials from env only; `to_public_dict` reduces them to booleans |
| API key validation | Missing | only presence is checked; a malformed key fails at first call |
| Safe loading / validation | Done | `Settings.validate`, `ProviderConfig.validate`, fail-fast `ConfigError` |
| No hardcoded credentials / no secrets in logs | Done, with a gap | CI secret scan exists; `JsonLogger` redacts by **key name** only, so a credential-shaped value inside a free-text field would be logged |
| No secrets in Git history | Done | verified: no `.env`, key material or database files are tracked |

### J. Logging, monitoring and observability — Partial

| Requirement | Status | Evidence / gap |
|---|---|---|
| Structured logs | Done | one JSON object per line |
| Execution traces | Partial | in-memory bounded deque; lost on restart; no exporter |
| Task execution metrics | Missing | no counters, durations or histograms |
| Provider usage statistics | Missing | no aggregation of `model_invocations` |
| Error tracking | Partial | failure events exist; no error roll-up |
| Health endpoints | Done | `GET /v1/health` (database, tool registry, providers) |
| Audit events | Partial | see G |
| Diagnostic reports | Missing | no diagnostics endpoint or report |

### K. API and internal communication — Partial

| Requirement | Status | Evidence / gap |
|---|---|---|
| Consistent contracts | Partial | JSON envelopes are consistent; request validation is ad hoc per handler (`_body_str`, `_body_int`, …) |
| Standardized errors | Done | `{"error": {"code", "message", "details"?}}`, no internals leaked |
| Version compatibility | Done | everything under `/v1`; `GET /v1/version` |
| Authentication / authorization boundaries | Partial | one shared bearer token + operator key for permission and approval changes; no per-agent identity, no rate limiting |
| Internal event communication | Done | persisted `EventBus` with subscriber fan-out |
| API documentation | Partial | `docs/API.md` + `GET /v1/docs` inventory; no machine-readable contract, no pagination |

## 4. Cross-cutting inconsistencies and technical debt

1. **Duplicated constant** — `TERMINAL_TASK_STATUSES` is defined twice
   (`tasks/service.py`, `runtime/support.py`) and `lifecycle.machines` already
   owns `TERMINAL_TASK_STATES`.
2. **Non-atomic multi-writes** — `SqliteDatabase.transaction()` exists but is
   never used: a task status write, its `task_transitions` row and its event
   are three separate autocommitted statements.
3. **Agent status writes are not compare-and-set** (see A).
4. **Resume offset from a counter** — `start_index = task.tool_calls`
   (`runtime/executor.py`) is an inference, not a checkpoint.
5. **Untyped collaborator** — `TaskService(proposals: Any | None)`.
6. **Import-cleanliness hacks** — `runtime/model_executor.py` ends with
   `_ = (ModelMessage, replace, …)` to silence unused imports;
   `providers/router.py` appends to `__all__` after the fact.
7. **Logger redaction is key-name based only** (see I).
8. **Event repository lacks type-set filtering and cursoring**, which an audit
   query needs.
9. **No pagination** on any list endpoint.
10. **In-memory-only state** for provider health and traces.

## 5. Test and CI assessment

Existing (verified passing): 488 unit tests and 7 integration tests; fake
transports for provider HTTP; restart-recovery integration test; approval
atomicity, cancellation, persistence, configuration, router and redaction
suites. CI (`.github/workflows/ci.yml`) runs seven jobs: format+lint, mypy,
unit tests on 3.11 and 3.12, integration tests, a vertical-slice demo and a
security job (stdlib-only dependency surface, pinned dev requirements, no
committed secrets or runtime state, high-confidence secret scan).
`.github/workflows/real-gemini.yml` is `workflow_dispatch` only.

Gaps relative to the mission's testing requirements:

* no multi-agent or concurrent-execution tests;
* no queue, scheduling, retry, timeout or crash-recovery tests (the features
  do not exist);
* no memory tests (the feature does not exist);
* no API contract test tying the route table to the documentation;
* no test that the logger never emits credential-shaped values.

## 6. Conclusion

The control plane (agents, sessions, tasks, permissions, approvals, tools,
providers, routing, persistence, events, API) is implemented, coherent and
tested. The management systems that a complete agent platform needs on top of
it — **memory**, **task scheduling/priority/dependency/timeout/retry/queue**,
**step-level orchestration with checkpoints**, **risk classification and audit
query**, **tool enable/disable/timeouts/extension interface**, **metrics and
diagnostics**, **environment profiles and key validation** — are absent or
partial. They are specified in `docs/MANAGEMENT_CORE_ROADMAP.md` and
implemented incrementally in Phase 3.

## 7. Update after Increment 1 (2026-12-14)

Sections 1–6 are the baseline audit of PR #1 head `15621d9` and are left
unchanged. This section records what Increment 1 of the roadmap changed.

| Area | Baseline | After Increment 1 |
|---|---|---|
| B. Task management | Partial — no priority, dependencies, retry, timeout, queue or recovery | Priorities, `not_before`, task dependencies, per-task timeout, bounded retries with backoff, attempt history, `TaskQueue`, `TaskWorker`, crash recovery. Cancellation and history were already present. Still open: per-agent serialization, re-running terminal tasks, multi-process workers |
| F. Execution orchestration | Partial — sequential plans, no step dependencies or checkpoints | Step ids, step dependencies, `$from` references, persisted step checkpoints (`task_steps`), resume/retry from checkpoints, task/tool timeouts producing `timed_out`, reports with `attempt` / `steps` / `next_attempt_at`. Model tasks have a deadline but no multi-turn loop (unchanged) |
| Debt 1 (duplicated constant) | open | fixed — `runtime/support.py` imports `TERMINAL_TASK_STATES` |
| Debt 2 (non-atomic multi-writes) | open | fixed for task creation, task transitions, attempt start and step creation (re-entrant `transaction()`); event emission stays outside those transactions |
| Debt 3 (agent status CAS) | open | fixed — `AgentRepository.update_status` is compare-and-set; operator transitions and runtime release can no longer overwrite each other silently |
| Debt 4 (resume offset from a counter) | open | fixed — resume uses persisted step checkpoints; the counter is only a legacy backfill source |
| Debt 5 (`TaskService(proposals: Any)`) | open | fixed — typed as `ProposalService \| None` |
| Debt 6 (import-cleanliness hacks) | open | unchanged |
| Debt 7–10 | open | unchanged |

Test status after Increment 1 (executed in this session, offline): 625 passed,
19 skipped; `ruff format --check`, `ruff check` and `mypy` clean. New suites:
task plan, scheduling/queue, step checkpoints, retries, timeouts, worker,
migration v3, API orchestration, and a real process-kill crash-recovery
integration test.

## 8. Update after Increment 2 (2026-12-14)

Sections 1–6 remain the baseline audit of PR #1 head `15621d9`. This section
records what Increment 2 of the roadmap changed (see
`docs/MANAGEMENT_CORE_ROADMAP.md` and `docs/MEMORY.md`).

| Area | Baseline | After Increment 2 |
|---|---|---|
| C. Session management | Partial — no TTL, no idle expiry, no activity timestamp | `expires_at` / `last_activity_at` on sessions (migration v4), `SessionService.expire_due` (worker cycle, `POST /v1/sessions/expire`), expired sessions closed with `session.expired` and refusing new tasks. Still open: idle timeouts, sliding expiry |
| D. Memory management | Missing — only the bounded per-session transcript | `MemoryRecord` with scopes, keys, kinds, tags, importance/confidence and expiry; `MemoryStore` with SQLite and in-memory backends; explicit permissions; conflict policies and optimistic concurrency; lazy expiry and a per-agent retention cap; BM25 + signal ranking; `memory.remember` / `memory.recall` tools; budgeted, delimited memory section in model tasks; `/v1/memories` endpoints. Still open: semantic retrieval, summarisation, a memory-specific audit view |
| I. Configuration | Partial | Four validated settings for memory and session TTL; `to_public_dict()` reports `memory` and `sessions` |
| K. API | Partial | Seven new endpoints; the endpoint inventory and the router are checked against each other by a test |

Test status after Increment 2 (executed in this session, offline): 813
passed, 19 skipped; `ruff format --check`, `ruff check` and `mypy` clean.
New suites: memory store (both backends), retrieval, service, tools, model
context, API, session expiry, migration v4, and the Phase 3 configuration
settings (which also cover the Increment 1 retry/worker settings).

## 9. Update after Increment 3 (2026-12-14)

Sections 1–6 remain the baseline audit of PR #1 head `15621d9`. This section
records what Increment 3 of the roadmap changed (see
`docs/MANAGEMENT_CORE_ROADMAP.md`).

| Area | Baseline | After Increment 3 |
|---|---|---|
| G. Risk classification | Missing — binary `sensitive` flag only | `RiskLevel` on `ToolSpec`; approval required for `sensitive` **or** risk `high`/`critical`; the level is recorded on the approval and in `approval.requested` (migration v5, `approvals.risk`). The level is declared, not inferred |
| G. Audit trails | Partial — events exist, no audit query | `GET /v1/audit` (operator key): seven categories initially (`agent_lifecycle` added in Increment 4, `budget` added by the remediation), exclusive cursor, `aggregate_type` / `aggregate_id` filters. Payloads are returned as emitted, which is why the endpoint is operator-only |
| H. Execution timeouts | Missing | Closed in Increment 1 (registry-bounded execution, `tool_timeout`); unchanged here |
| H. Enable/disable | Missing | Registry enable state with audited changes (`tool.enabled` / `tool.disabled`, `PATCH /v1/tools/{name}`); a disabled tool cannot execute or be newly granted and is not advertised to a model. Process-local, not persisted |
| H. Output validation | Missing — `output_schema` declared but never checked | Every successful result is validated against a declared `output_schema`; a mismatch is an `invalid_output` failure carrying the path, not the output |
| H. Extension interface | Missing | `ExtensionManifest` + `ToolExtension` + `ExtensionHost`: explicit allowlist, capability grants, namespaced names, all-or-nothing activation, every tool forced sensitive with risk at least `high`, audited. No extension is shipped; the host is not a sandbox |
| Debt 8 (event repository filtering/cursor) | open | fixed — type-set filter, `aggregate_type` filter and exclusive `after_id` cursor in the repository and the event bus |
| Debt 6, 7, 9, 10 | open | unchanged |

Test status after Increment 3 (executed in this session, offline): 996
passed, 19 skipped; `ruff format --check`, `ruff check` and `mypy` clean.
New suites: tool risk (policy matrix and runtime), tool governance (registry,
grants, runtime, model runner, API), output validation, extension host,
audit API and repository filtering, migration v5, and the extension settings
in `test_configuration.py`.

## 10. Update after Increment 4 (2026-12-14)

Sections 1–6 remain the baseline audit of PR #1 head `15621d9`. This section
records what Increment 4 of the roadmap changed (see
`docs/MANAGEMENT_CORE_ROADMAP.md` and `docs/OBSERVABILITY.md`).

| Area | Baseline | After Increment 4 |
|---|---|---|
| I. Configuration and secret management | Partial — no profiles, no key validation, key-name-only log redaction | `AGENT_CORE_ENV` profiles (`production` requires an API token and an operator key, refuses `DEBUG`, no implicit mock provider); provider key format validated at startup with an explicit opt-out; centralized redaction by field name **and** credential-shaped value, plus exact-match replacement of registered secrets; `to_public_dict(include_paths=…)` |
| J. Logging, monitoring and observability | Partial — JSON logs, in-memory tracer, no metrics or diagnostics | In-process metrics with Prometheus exposition, persisted statistics aggregated from the database at scrape time, `GET /v1/metrics`, `GET /v1/metrics/prometheus`, `GET /v1/diagnostics` (stuck tasks, provider health, recent errors, public configuration without `db_path`); request identity (`X-Request-Id` validated, echoed, logged, used as trace id) |
| K. API and internal communication | Partial — no paging, no request id, no rate limiting, hand-maintained inventory | `limit` / `offset` paging with a common envelope and a stable total order on every list endpoint (newest-window paging for messages and traces; audit keeps its cursor); `GET /v1/openapi.json` generated from the route table with a router/table parity test; optional per-client rate limiter with `429`, `Retry-After` and `X-RateLimit-*` |
| Debt 7 (key-name-only logger redaction) | open | fixed — `observability/redaction.py` is the single source of truth for logs, model context and diagnostics |
| Debt 9 (no pagination) | open | fixed — `api/pagination.py`; every list endpoint pages |
| Debt 3 (agent status writes) | fixed in Increment 1 | strengthened — configuration writes are column-scoped and can no longer overwrite a concurrent status change |
| Debt 2, 4, 5, 6, 8, 10 | — | unchanged (10 is partly addressed: provider health and traces are still in-memory, but persisted statistics now come from the database) |

Test status after Increment 4 (executed in this session, offline): the
Increment 4 suites pass on their own — redaction (61), metrics (19), rate
limiting (13), persisted statistics (15), pagination (48), OpenAPI/route
parity (21), API hardening (36), environment profile and key validation (55);
`ruff format --check`, `ruff check` and `mypy` clean. The full-suite count
after Increment 5 is recorded in §11.

## 11. Update after Increment 5 (2026-12-14)

Sections 1–6 remain the baseline audit of PR #1 head `15621d9`. This section
records what Increment 5 of the roadmap changed (see
`docs/MANAGEMENT_CORE_ROADMAP.md`, `docs/LIFECYCLE.md` and `docs/TASKS.md`).

| Area | Baseline | After Increment 5 |
|---|---|---|
| A. Agent lifecycle management | Partial — state machine and operator transitions only; no initialization, shutdown, health or lifecycle view; no per-agent serialization | `AgentLifecycleService`: `POST /v1/agents/{id}/initialize` (validates grants against the registry), operator-only idempotent `POST /v1/agents/{id}/shutdown` (cancels the agent's non-terminal tasks with their approvals, then suspends or archives), `GET /v1/agents/{id}/health`, `GET /v1/agents/{id}/lifecycle`; eight lifecycle event types and the `agent_lifecycle` audit category; per-agent concurrency limit enforced inside the atomic claim (`409 agent_busy`), worker thread pool, queue blocked reasons, orphaned-agent recovery |
| B. Task management | "Still open: per-agent serialization" (after Increment 1) | Closed — `AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS` (default 1) in the claim statement; `running_count(s)`, `status_counts`, `count_queued`; paged task list. Still open: multi-process workers, re-running terminal tasks |
| F. Execution orchestration | "the worker executes one task at a time" | `AGENT_CORE_WORKER_CONCURRENCY` (1..32) with a thread pool; a claim that loses a race is a `skipped` outcome, not an error. Still open: isolation between concurrent tasks |
| G. Audit trails | six categories | seven — `agent_lifecycle` added for initialization, shutdown, degraded and failed transitions (the remediation later added an eighth, `budget`, for `budget.reset`; the multi-step planning engine added a ninth, `planning`, for `plan.*` events) |

Test status after Increment 5 (executed in this session, offline): 1334
passed, 19 skipped; `ruff format --check`, `ruff check` and `mypy` clean.
New suites: `test_environment_profile.py`, `test_agent_lifecycle.py`,
`test_agent_concurrency.py`, in addition to the Increment 4 suites listed in
§10.

## 12. Update after Increment 6 (2026-12-14)

Sections 1–6 remain the baseline audit of PR #1 head `15621d9`. Increment 6
changed no runtime code: it is documentation, verification and delivery (see
`docs/MANAGEMENT_CORE_ROADMAP.md`).

| Area | Before | After Increment 6 |
|---|---|---|
| H. Tool management | Partial — gate implemented, no tool reference | `docs/TOOLS.md` documents the contract, the gate order, the failure codes, the argument-schema subset, the built-ins, grants, governance and extension admission, each checked against the code |
| K. API and internal communication | `docs/API.md` maintained by hand | `tests/unit/test_docs_consistency.py` compares every document with the route table, the environment variables, the settings defaults and the state machines; the 78 routes are documented and none is invented |
| G. Permission and approval management | operator routes behind `require_operator` | `tests/unit/test_authorization.py` pins the thirteen operator-only routes, the bearer requirement on every other route and the disabled state when no operator key is configured |
| I. Configuration and secret management | — | security review recorded in `docs/SECURITY.md`; `.env.example` lists the `AGENT_CORE_GEMINI_API_KEY` alias; test-only variables are marked as such in `docs/CONFIGURATION.md` |
| Migrations not atomic | open | resolved in the remediation — each migration and its version row commit in one transaction (`test_migration_failure_rolls_back_ddl_and_retry_succeeds`); docs updated in `docs/LIMITATIONS.md` and `docs/SECURITY.md` |

Test status after Increment 6 (executed in this session, offline, Python
3.11.2): 1553 passed, 19 skipped, 0 failed; `ruff format --check` (149 files),
`ruff check` and `mypy` (83 source files) clean. The 19 skips are the opt-in
live-provider tests; no real provider request was executed.
