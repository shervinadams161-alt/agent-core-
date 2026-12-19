# Architecture

> **Mission 4 reconciliation (2026-12-18).** The canonical wiring and current
> limitations are audited in [`INTEGRATION_STATUS.md`](INTEGRATION_STATUS.md)
> and [`MISSION4_FINAL_REPORT.md`](MISSION4_FINAL_REPORT.md). Earlier phase
> notes are historical context, not a claim of production readiness.

> **Phase 3 note (2026-12-14).** This document describes the Phase 1/2
> architecture that this branch builds on. The management-core audit
> (`docs/MANAGEMENT_CORE_AUDIT.md`) and the Phase 3 roadmap
> (`docs/MANAGEMENT_CORE_ROADMAP.md`) record what is being added on top of it;
> the sections below are updated as each increment lands. Increment 1 (task
> orchestration core) has landed — see
> [Phase 3 layer](#phase-3-layer-task-orchestration-increment-1) — Increment 2
> (memory core and session expiry) — see
> [Phase 3 layer: memory](#phase-3-layer-memory-and-session-expiry-increment-2)
> and [`MEMORY.md`](MEMORY.md) — Increment 3 (tool governance, extensions and
> audit), Increment 4
> ([observability and API hardening](#phase-3-layer-observability-and-api-hardening-increment-4),
> [`OBSERVABILITY.md`](OBSERVABILITY.md)) and Increment 5
> ([agent lifecycle and coordination](#phase-3-layer-agent-lifecycle-and-coordination-increment-5),
> [`TASKS.md`](TASKS.md)).

SELF Agent Core is a layered, dependency-injected runtime. Every boundary is
a typed Protocol so implementations can be replaced (and tests can inject
fakes) without touching the core. The core remains independent of any specific
AI model provider: Phase 2 adds a provider abstraction (`agent_core/providers/`)
and a model-backed task runner (`runtime/model_executor.py`) that plug into the
existing task lifecycle without weakening Phase 1 guarantees.

## Module boundaries

```
                        ┌───────────────────────────────────────────┐
                        │               api/ (HTTP /v1)             │
                        │  server.py  router.py  routes.py  cli.py  │
                        └───────────────┬───────────────────────────┘
                                        │ calls services via container
        ┌───────────────────────────────┼──────────────────────────────────┐
        │                               │                                  │
┌───────▼────────┐            ┌─────────▼────────┐               ┌─────────▼────────┐
│    agents/     │            │    sessions/     │               │     tasks/       │
│ AgentService   │            │ SessionService   │               │ TaskService      │
│ register/get/  │            │ create/activate/ │               │ create/enqueue/  │
│ configure/     │            │ idle/close/fail  │               │ transition/      │
│ transition/    │            │                  │               │ history          │
│ grant          │            └────────┬─────────┘               │ approvals.py     │
└───────┬────────┘                     │                         └───────┬──────────┘
        │                              │                                 │
        │              ┌───────────────▼─────────────────────────────────▼──────┐
        │              │                    runtime/                            │
        │              │   AgentRuntime (Protocol) · SequentialRuntime          │
        │              │   claims queued tasks atomically, runs tool plan,      │
        │              │   checks permissions, parks for approval, records all  │
        │              └──┬────────────┬─────────────┬───────────────┬──────────┘
        │                 │            │             │               │
        │     ┌───────────▼──┐  ┌──────▼──────┐ ┌────▼─────────┐ ┌───▼──────────┐
        │     │ permissions/ │  │  tools/     │ │  context/    │ │ observability│
        │     │ policy.py    │  │ registry,   │ │ ContextBuilder│ │ logging,     │
        │     │ default-deny │  │ validation, │ │ ExecutionContext│ tracing   │
        │     │ approvals,   │  │ governance, │ │              │ │              │
        │     │ risk levels  │  │ extensions, │ │              │ │              │
        │     │              │  │ builtin     │ │              │ │              │
        │     └──────────────┘  └─────────────┘ └──────────────┘ └──────────────┘
        │
┌───────▼───────────────────────────────────────────────────────────────────────┐
│ persistence/  Database (Protocol) · SqliteDatabase · migrations · repositories │
│   SqliteUnitOfWork → agents, sessions, tasks, transitions, approvals,          │
│                      tool_executions, events                                   │
└───────────────────────────────────────────────────────────────────────────────┘

lifecycle/  StateMachine + transition tables for agents, sessions, tasks
events/     EventType constants, Event, EventBus (persist + fan-out)
```

### Phase 2 layer: model router & providers

```
                    ┌──────────────────────────────────────────────────┐
                    │                runtime/ (Phase 2)                │
                    │  SequentialRuntime  — tool-plan tasks            │
                    │  ModelTaskRunner    — model tasks {"prompt":...} │
                    │  RuntimeSupport     — shared lifecycle helpers   │
                    └───────┬───────────────────────┬──────────────────┘
                            │                       │
              ┌─────────────▼────────┐   ┌──────────▼─────────────┐
              │  context/            │   │  providers/            │
              │  ModelContextBuilder │   │  ModelRouter (plan,    │
              │  ContextBudget       │   │   generate, stream,    │
              │  TruncationStrategy  │   │   fallback, retries)   │
              │  SecretRedactor      │   │  ProviderRegistry      │
              └─────────┬────────────┘   │   + health tracking    │
                        │                └─────┬─────────┬──────────┘
                        │                      │         │
              ┌─────────▼──────────┐  ┌────────▼───┐ ┌───▼────────────┐
              │ sessions/          │  │ providers/ │ │ providers/     │
              │ ConversationService│  │ mock.py    │ │ anthropic.py   │
              │ (transcript)       │  │ MockProvider│ │ (Messages API  │
              └─────────┬──────────┘  └────────────┘ │  via urllib)   │
                        │                            └───────┬────────┘
              ┌─────────▼──────────┐                         │
              │ tasks/proposals.py │                providers/http.py
              │ ProposalService    │                (HttpTransport Protocol,
              │ (CAS transitions)  │                 UrllibTransport, SSE)
              └────────────────────┘
```

Persistence additions (migration v2 `model_router_and_providers`): `messages`
(session transcript, unique `(session_id, dedupe_key)`), `model_invocations`
(metadata only — no prompt/response text, no credentials), `tool_proposals`
(model-generated tool calls awaiting the permission/approval gate), plus
`system_prompt` / `preferred_provider` / `preferred_model` columns on `agents`.

### Phase 3 layer: task orchestration (Increment 1)

```
                    ┌────────────────────────────────────────────────┐
                    │  runtime/worker.py — TaskWorker                 │
                    │  loop: release due retries → execute runnable   │
                    │  (TaskQueue order) → sleep                      │
                    └───────────────┬────────────────────────────────┘
                                    │
            ┌───────────────────────▼────────────────────────┐
            │ tasks/queue.py — TaskQueue                      │
            │ runnable / blocked / due_retries / stats        │
            │ (priority → schedule → age; no in-memory state) │
            └───────────────────────┬────────────────────────┘
                                    │
┌───────────────────────────────────▼─────────────────────────────────────┐
│ tasks/service.py — TaskService                                          │
│ create (scheduling metadata) · transition (CAS + history, atomic)       │
│ claim_for_execution (dependencies + schedule + atomic claim)             │
│ begin_attempt / finish_attempt · schedule_retry / release_retry / retry │
│ recover_interrupted_tasks                                               │
├───────────────────────────────────┬─────────────────────────────────────┤
│ tasks/steps.py — StepService      │ tasks/plan.py                       │
│ task_steps checkpoints (CAS)      │ step id / depends_on / $from refs   │
│ next_ready · outputs · reset      │ resolve_arguments (before the gate) │
└───────────────────────────────────┴─────────────────────────────────────┘
```

- **Scheduling metadata** on `Task`: `priority`, `depends_on`, `not_before`,
  `timeout_seconds`, `max_attempts`, `attempt`, `next_attempt_at`.
- **Task state machine** gains `retry_scheduled` (non-terminal):
  `running → retry_scheduled → queued` (when the backoff is due or an operator
  forces it) and `retry_scheduled → cancelled`. `timed_out` is now produced.
- **Step checkpoints** (`task_steps`): one row per plan step with `status`,
  `attempt`, `approval_id`, `execution_id`, `output`, `error` and timing. The
  executor asks `StepService.next_ready` for the first non-terminal step whose
  dependencies all succeeded, resolves `$from` references against checkpointed
  outputs, then runs the unchanged permission/approval gate on the **resolved**
  arguments. Resume and retry never re-run a `succeeded` step.
- **Attempts** (`task_attempts`): one row per execution attempt
  (`running`, `waiting_approval` is implicit while parked, `succeeded`,
  `failed`, `timed_out`, `cancelled`, `interrupted`). The counter and the row
  commit in one transaction.
- **Timeouts**: `timeout_seconds` bounds the active execution time of one
  attempt (approval waits do not count). The deadline is checked before every
  step and bounds every tool call; `ToolSpec.timeout_seconds` and a registry
  default can be tighter. A call that outlives its deadline runs on a daemon
  thread whose late result is discarded.
- **Queue and worker**: `TaskQueue` is a read view over persisted rows (the
  database is the queue). `TaskWorker` is an in-process loop
  (`python -m agent_core worker`); claiming stays an atomic compare-and-set, so
  a task is never executed twice.
- **Crash recovery**: a task left `running` by a terminated executor is
  recovered by the dedicated worker on start (attempt closed as `interrupted`,
  unfinished steps reset, agent released, then retry or failure). The worker
  embedded next to the API does not auto-recover, because an API call may be
  executing a task; `POST /v1/tasks/recover` is an explicit operator action.

Persistence additions (migration v3 `task_scheduling_and_orchestration`): the
task columns above, `task_attempts` and `task_steps`.

### Phase 3 layer: memory and session expiry (Increment 2)

```
        ┌───────────────────────────────┐   ┌──────────────────────────────┐
        │ runtime/model_executor.py     │   │ tools/memory.py              │
        │ ModelTaskRunner               │   │ memory.remember / .recall    │
        │ retrieves matching records,   │   │ (executing agent + session)  │
        │ appends <stored_memory> to    │   └──────────────┬───────────────┘
        │ the system instructions       │                  │
        └───────────────┬───────────────┘                  │
                        │                                  │
                        ▼                                  ▼
        ┌──────────────────────────────────────────────────────────────────┐
        │ memory/service.py — MemoryService                               │
        │ validation · conflict policy (supersede/keep_existing/merge)    │
        │ optimistic concurrency · lazy expiry · retention cap · events   │
        ├──────────────────────┬───────────────────────┬──────────────────┤
        │ memory/permissions.py│ memory/retrieval.py   │ memory/store.py  │
        │ MemoryActor, explicit│ BM25 + importance +   │ MemoryStore      │
        │ access decisions     │ confidence + recency  │ Protocol         │
        └──────────────────────┴───────────────────────┴────────┬─────────┘
                                                                │
                    ┌───────────────────────────────────────────▼─────────┐
                    │ persistence/memory_store.py — SqliteMemoryStore      │
                    │ memory.store.InMemoryMemoryStore (tests, ephemeral)  │
                    └─────────────────────────────────────────────────────┘

        sessions/service.py — SessionService: expires_at / last_activity_at,
        expire_due (worker cycle, POST /v1/sessions/expire), expired
        sessions refuse new tasks (TaskService.create)
```

- **Records** (`MemoryRecord`): owner agent, optional session, scope
  (`agent` / `session` / `shared`), kind, optional key, content, structured
  `data`, tags, importance, confidence, source, status
  (`active` / `superseded` / `expired`), version, `supersedes_id`, timestamps
  and `expires_at`. See [`MEMORY.md`](MEMORY.md) for the full rules.
- **Permissions** are explicit and total (`memory/permissions.py`): the owner
  reads and writes its own records (a `session` record only inside its
  session), `shared` records are readable by every agent and writable only by
  an operator, an operator may do anything. Search applies the read rule to
  every candidate before scoring.
- **Retrieval** (`memory/retrieval.py`): BM25 over key, content, tags and
  flattened `data`, combined with importance, confidence and recency;
  deterministic ordering; a query with searchable terms returns only matches.
- **Store** (`memory/store.py`): a `MemoryStore` Protocol with
  `SqliteMemoryStore` and `InMemoryMemoryStore`. Memory is not part of
  `UnitOfWork`; the SQLite store shares the application's connection and takes
  part in `db.transaction()`.
- **Model integration**: matching, permitted records are appended to the
  system instructions as a budgeted `<stored_memory>` section — never to the
  transcript — with the delimiter neutralised in record content and the same
  secret redaction as any other prompt content.
- **Tools**: `memory.remember` and `memory.recall` are registered on the
  container's registry and gated like any other tool.
- **Session expiry**: `Session.expires_at` / `last_activity_at`;
  `SessionService.expire_due` closes overdue sessions (reason `expired`,
  event `session.expired`); `TaskService.create` refuses an expired session
  and closes it on the spot; the worker sweeps every cycle.

Persistence additions (migration v4 `memory_and_session_expiry`): table
`memories` (partial unique index on active keys), `sessions.expires_at` and
`sessions.last_activity_at`.

### Phase 3 layer: tool governance and extensions (Increment 3)

```
        ┌──────────────────────────────┐        ┌───────────────────────────────┐
        │ api/routes.py                │        │ tools/governance.py           │
        │ GET/PATCH /v1/tools/{name}   │───────▶│ ToolGovernanceService         │
        │ GET /v1/audit                │        │ audited enable/disable        │
        └──────────────┬───────────────┘        └───────────────┬───────────────┘
                       │                                        │ set_enabled + event
                       │                                        ▼
                       │                        ┌───────────────────────────────┐
        ┌──────────────▼───────────────┐        │ tools/registry.py             │
        │ events/contracts.py          │        │ ToolRegistry                  │
        │ AUDIT_CATEGORIES             │        │ enable state · input/output   │
        │ events/bus.py + repositories │        │ validation · bounded execution│
        │ type-set filter + cursor     │        └───────────────▲───────────────┘
        └──────────────────────────────┘                        │ register (forced
                                                                │ sensitive, risk >= high)
                                                ┌───────────────┴───────────────┐
                                                │ tools/extensions.py           │
                                                │ ExtensionManifest             │
                                                │ ToolExtension (Protocol)      │
                                                │ ExtensionHost                 │
                                                │ allowlist · capabilities      │
                                                └───────────────────────────────┘
```

- **Risk levels** (`tools/base.py`): `RiskLevel` (`low`, `medium`, `high`,
  `critical`) on `ToolSpec`; `ToolSpec.requires_approval` is true for
  `sensitive` tools and for risk `high`/`critical`.
  `permissions/policy.py` gates on `requires_approval` (the grant is still
  checked first and is never waived) and returns the risk on the decision;
  `tasks/approvals.py` copies it onto the approval and into
  `approval.requested`.
- **Enable state** (`tools/registry.py`): a process-local set of disabled tool
  names. A disabled tool is still registered and discoverable, but `execute`
  fails with `tool_disabled` before the tool body runs, `AgentService` refuses
  to grant it, and `ModelTaskRunner` does not advertise it.
  `tools/governance.py` is the audited door to that state (`tool.enabled` /
  `tool.disabled`).
- **Output validation**: `ToolRegistry.execute` validates every successful
  result against a declared `output_schema`; a mismatch becomes an
  `invalid_output` failure whose details carry the path, not the output.
- **Extensions** (`tools/extensions.py`): an `ExtensionManifest` (name,
  version, description, capabilities) and a `ToolExtension` Protocol
  (`manifest`, `tools()`). `ExtensionHost.activate` refuses an extension that
  is not on the allowlist or declares a capability that is not allowed,
  requires tool names to be namespaced under the extension name, wraps every
  tool so it is forced `sensitive` with risk at least `high`, and emits
  `extension.activated`. Activation is all-or-nothing. The host admits code,
  it does not sandbox it; no extension ships with the repository.
- **Audit**: `AUDIT_CATEGORIES` (`events/contracts.py`) maps a category to
  event type names; the event repository filters on a type set and an
  exclusive `after_id` cursor; `GET /v1/audit` pages over the result.

Persistence additions (migration v5 `approval_risk_level`):
`approvals.risk` (`NOT NULL DEFAULT 'high'`, so approvals created before risk
levels existed backfill to the conservative level).

### Phase 3 layer: observability and API hardening (Increment 4)

```
   request ──▶ api/server.py handle()
                 1. request id   observability/context.py   (validate / generate / bind / echo)
                 2. rate limit   observability/ratelimit.py (optional, before auth and routing)
                 3. auth + route api/router.py              (returns the route template)
                 4. handler     api/routes.py               (paged lists via api/pagination.py)
                 5. metrics     observability/metrics.py    (count + duration by route template)

   GET /v1/metrics ──▶ metrics.snapshot()            in-process counters / gauges / histograms
                   └─▶ statistics.snapshot()         GROUP BY aggregates over SQLite
   GET /v1/metrics/prometheus ──▶ both, text exposition
   GET /v1/diagnostics ──▶ observability/diagnostics.py (status, storage, entities, stuck tasks,
                                                     worker, providers, tools, recent errors,
                                                     public configuration without db_path)
   GET /v1/openapi.json ──▶ api/openapi.py ROUTES (the table api/routes.py registers from)
```

- **Request identity** (`observability/context.py`): `X-Request-Id` is
  validated or generated, bound to a `contextvars` variable, echoed on every
  response and attached to every log record; it is the trace id of the
  request's events unless `X-Trace-Id` is supplied.
- **Rate limiting** (`observability/ratelimit.py`): optional fixed window per
  client, in memory, before authentication and routing.
- **Metrics** (`observability/metrics.py`) hold only what the database cannot
  know; **statistics** (`observability/statistics.py`) aggregate the domain
  figures from persisted rows at scrape time, so they survive a restart and
  cannot drift. Labels are bounded sets (method, route template, status,
  outcome, provider, model, tool, error code).
- **Redaction** (`observability/redaction.py`) is the single source of truth
  for the logger, the model context builder and diagnostics: by field name and
  by credential-shaped value, plus the secrets registered at startup.
- **Pagination** (`api/pagination.py`): `limit` / `offset` with one envelope;
  repositories order by a unique key (`timestamp_order_sql` makes stored
  ISO-8601 text sort chronologically). Messages and traces are newest-window
  lists.
- **OpenAPI** (`api/openapi.py`): the route table is data; the router is
  registered from it and a test asserts they are identical, in order.
- **Profiles** (`config.py`): `AGENT_CORE_ENV`; `production` fails closed and
  `bootstrap.py` passes `include_mock_default=not settings.is_production`.
- **Provider key validation** (`providers/config.py`): format checked at
  startup, explicit opt-out for proxies, the key never in the error.

### Phase 3 layer: agent lifecycle and coordination (Increment 5)

```
        ┌──────────────────────────────┐        ┌───────────────────────────────┐
        │ api/routes.py                │        │ agents/lifecycle.py           │
        │ POST .../initialize          │───────▶│ AgentLifecycleService         │
        │ POST .../shutdown (operator) │        │ initialize · shutdown         │
        │ GET  .../health · /lifecycle │        │ health · lifecycle            │
        └──────────────┬───────────────┘        └───────┬───────────────┬───────┘
                       │                                │               │
                       │                    agents/service.py     tasks/service.py
                       │                    validate grants       cancel tasks + approvals
                       │                    status transition     recover_orphaned_agents
                       ▼                                │               │
        ┌──────────────────────────────┐                ▼               ▼
        │ agents/events.py             │        ┌───────────────────────────────┐
        │ agent.initialized · ready ·  │        │ tasks/queue.py                │
        │ degraded · failed · shutdown │        │ runnable · blocked (agent_busy)│
        │ _requested/_completed        │        │ due_retries · view            │
        └──────────────────────────────┘        └───────────────┬───────────────┘
                                                                │
                                                ┌───────────────▼───────────────┐
                                                │ persistence/repositories.py   │
                                                │ claim(max_running_per_agent)  │
                                                │ reclaim_for_resume(…)         │
                                                └───────────────▲───────────────┘
                                                                │
                                                ┌───────────────┴───────────────┐
                                                │ runtime/worker.py             │
                                                │ ThreadPoolExecutor            │
                                                │ _dispatch → skipped on busy   │
                                                └───────────────────────────────┘
```

- `AgentLifecycleService` composes the existing services; it adds guarded
  sequences and lifecycle events, not a new state machine.
- The per-agent limit is part of the claim statement
  (`UPDATE tasks … WHERE id = ? AND status = 'queued' AND (SELECT COUNT(*) …) < ?`),
  so it holds across threads and processes; the loser gets `AgentBusyError`.
- The worker uses a thread pool only when a cycle has more than one runnable
  task; `_dispatch` never raises and turns a lost claim into a `skipped`
  outcome.
- A configuration write (`AgentRepository.update_config`) is column-scoped:
  it never touches `status`, which stays compare-and-set.

### Mission-backed plan execution (Mission 1)

A plan with `execution_mode = "mission"` runs as one durable mission. The layering
is:

```
plan API ──► PlanExecutor ──► MissionPlanBridge ──► MissionService.create / run
                                    ▲                        │
                                    │ observer (after each   ▼
                                    │ state change)     MissionScheduler
                                    └──── mirror ◄──── (the only advancer)
```

Rules that the code enforces:

* **One advancer.** Only `MissionScheduler` advances a mission after its first
  start. The bridge calls `MissionService.run` once to start it. It never runs a
  step, and it has no timer of its own.
* **One state machine per execution.** The mission row is the authority. The plan's
  step runs and plan status are a read model, rebuilt from the mission each time it
  changes. They are written only through the store's compare-and-set.
* **One link.** `plan_missions` (migration 19) maps `(plan_id, revision)` to exactly
  one mission. The check, the mission creation, and the link insert run in one
  `BEGIN IMMEDIATE` transaction, so concurrent starts in one process or across
  processes create one mission.
* **Approval goes through the mission.** A step whose tool or delegation requires
  approval uses `DelegationApprovalGate` and the mission's durable gate context.
  The bridge does not implement a second approval system. The canonical binding
  covers coordination/mission, step, resolved agent, actual tool, original payload,
  resolved arguments, and requester/session/task owner; legacy delegated row fields
  remain readable but cannot authorize an unbound invocation.

What this does not change: `sequential` and `dag` plans keep their existing paths.
The mission layer is not the only route for delegated work. It is the route a plan
opts into.

### Mission 2 approval and dispatch boundary

The coordinator and durable mission paths share one lifecycle:

```
DelegatedStep(requires_approval)
  -> durable gate context (requester/session/task)
  -> pending Approval row + canonical invocation binding
  -> operator decision (approved/rejected)
  -> exact commit consumption + one-time dispatch capability
  -> fenced mission assignment -> worker continuation or result
```

`multi_agent/approval_binding.py` constructs the binding, while
`multi_agent/approval_gate.py` performs exact lookup and commit. Legacy
`delegate:<capability>` rows and their old arguments remain compatible, but an
approved row without a concrete exact binding is denied. A pre-dispatch release
requires the original one-time token, and its token/deadline predicates are checked
in the atomic update. Attempt termination also retires the token in memory and SQLite.
`gate_context.py` and `mission_gate_contexts` persist the
owner across processes; migration 22 adds approval bindings, assignment approval
metadata, and consumption tokens, and migration 23 adds `coordination_gate_contexts`.
Approval request/decision/state events carry the binding digest; assignment history links the
approval id and digest without recording the consumption token.

`MissionRequestStore` is the durable assignment boundary. It refuses missing or
mismatched approval identity and requires the immutable mission definition to
remain present and exact. Only the same authorized assignment is a continuation;
a new agent, handoff, or re-dispatch after lease expiry consumes a fresh approval.
Worker and distributed paths revalidate that authorization before reading,
reporting, renewing, completing, or failing work.

`DistributedMissionDispatch` treats the assignment as the source of truth. A
transport message is current only when its request id, agent, definition, payload,
idempotency key, node binding, and open lease still match. This check covers
result, heartbeat, and failure operations; a superseded failure closes only the
delivery and never mutates the assignment. Independent node processes can use a
database-only `MissionRequestStore` to validate the consumed approval row; they do
not need an in-memory approval service. Sensitive registry execution additionally
requires a single-use runtime capability, so direct registry calls fail closed.

### Responsibility of each module

| Module | Responsibility | Does **not** do |
|---|---|---|
| `agents/` | Register agents, fetch config, transition lifecycle, operator-only tool grants, guarded initialize / shutdown / health / lifecycle stream (`lifecycle.py`), lifecycle events (`events.py`) | Execute tasks |
| `sessions/` | Session lifecycle bound to one agent (deadlines, `expire_due`); `ConversationService` for the persisted transcript (ordered, deduplicated, no system role) | Own tasks; call models; extend a deadline on activity |
| `memory/` | Memory records: explicit access rules, retrieval ranking, store protocol, validation, conflict policies, expiry, retention, events | Store bytes (that is the store); inject itself into prompts (that is `runtime/`) |
| `tasks/` | Task creation (input plan validation, scheduling metadata), lifecycle transitions, append-only transition log, history, approval lifecycle, attempts and retries, step checkpoints (`steps.py`), queue view (`queue.py`) | Run tools |
| `multi_agent/` | Supervisor coordination, durable missions/scheduler, exact delegation approval bindings and gate contexts, assignments, handoffs, and distributed dispatch fencing | Execute tools directly or treat an old assignment as authorization for a new invocation |
| `context/` | Build a read-only `ExecutionContext` (identity, grants, schemas, budget) | Store state, call models |
| `tools/` | Tool contract (`Spec`, `Result`, `ToolError`, `RiskLevel`), registry with enable state, JSON-schema-subset validation of inputs **and** outputs, bounded execution (timeouts), audited governance (`governance.py`), extension admission (`extensions.py`), safe built-ins, memory tools (`memory.py`); see [`TOOLS.md`](TOOLS.md) | Decide permissions; sandbox extension code |
| `permissions/` | Pure default-deny decision: grant required, approval required for `sensitive` or risk >= `high` tools; reports the tool's risk | Persist approvals (that is `tasks/approvals.py`) |
| `events/` | Typed event contracts, audit categories, persisted append-only event log (type-set filter, cursor), subscriber fan-out | Business decisions |
| `persistence/` | SQLite handle, ordered idempotent migrations, repository interfaces and implementations, SQLite memory store (`memory_store.py`) | Business rules |
| `runtime/` | Execute a queued task: tool plans via `SequentialRuntime` (step checkpoints, attempts, deadlines); model tasks via `ModelTaskRunner` (context → route → call → normalize → persist → gate proposals); background dispatch via `TaskWorker` | Define provider protocols; store credentials |
| `providers/` | `ModelProvider` protocol, request/response models, `MockProvider`, `AnthropicProvider`, `GeminiProvider` (Google AI Studio; both stdlib HTTP + SSE), `ProviderRegistry` with health, `ModelRouter` (deterministic selection, capabilities, explicit fallback, bounded retries), retry policy, HTTP transport abstraction | Contain agent/task business rules; decide permissions |
| `context/` | Phase 1 structural `ExecutionContext` + Phase 2 `ModelContextBuilder` (token budget, truncation strategies, secret redaction) | Persist state; call providers |
| `tasks/proposals.py` | Persist model tool-call proposals, ordered per task, CAS status transitions, cancellation | Execute proposals |
| `planning/` | Multi-step planning engine: verified plans (`spec.py`, deterministic `verifier.py`), deterministic/model planners with bounded repair (`planner.py`), `PlanGraph` over the reasoning `DependencyGraph` (`graph.py`), SQLite plan/step store (`store.py`, migrations v8–v10), sequential task compilation (`execution.py`), bounded DAG scheduling (`dag_executor.py`), mission-backed execution that mirrors one durable mission per plan revision (`mission_bridge.py`), success-preserving atomic replanning (`replanning.py`), goal/evaluation contracts and plan budgets; see [`PLANNING_ENGINE.md`](PLANNING_ENGINE.md) and [`ADVANCED_ARCHITECTURE.md`](ADVANCED_ARCHITECTURE.md) | Execute tools directly; bypass the permission/approval gate; maintain a second task runtime |
| `observability/` | Structured JSON logger, centralized redaction (`redaction.py`), request identity (`context.py`), `Tracer` with trace ids and timed spans, in-process metrics + Prometheus exposition (`metrics.py`), persisted statistics (`statistics.py`), rate limiter (`ratelimit.py`), diagnostics (`diagnostics.py`) | Ship to external collectors; hold domain state |
| `api/` | Versioned `/v1` HTTP surface, request id, rate limit, auth, body-size limit, paging (`pagination.py`), declarative route table + OpenAPI (`openapi.py`), JSON error mapping, CLI | Contain domain logic |
| `lifecycle/` | Immutable transition tables + `StateMachine.require` | Mutate entities |

## Dependency injection

`agent_core/bootstrap.py` is the only place that constructs objects. It
builds a `Container` holding: `settings`, `db`, `uow`, `registry`, `events`,
`tracer`, `logger`, `agents`, `sessions`, `approvals`, `tasks`, `runtime`,
`clock`, `memories`, `memory_store`, in Phase 2 `providers`, `router`,
`conversation`, `proposals`, `model_context_builder`, `model_runner`, in
Phase 3 `steps`, `queue`, `worker`, and in Increments 4–5 `metrics`,
`statistics`, `rate_limiter` (`None` when disabled), `diagnostics` and
`agent_lifecycle`. It also wires the durable mission store/service/scheduler,
knowledge, artifact/shared-memory, planning, workflow, budget, and evaluation
services. The optional distributed dispatcher is injected into the mission
service and scheduler (and is available as `container.missions.distributed`);
it is not a second, disconnected runtime. It registers the API token, the
operator key and the provider keys as redaction secrets, and `close()` stops
the mission scheduler and any running worker before closing the unit of work.
Services accept their collaborators as constructor arguments:

- repositories are Protocols (`AgentRepository`, `TaskRepository`, …) so the
  storage engine can be replaced;
- `Clock` is injectable (`SystemClock` in production, `ManualClock` in tests);
- `ToolRegistry` is passed in, so tests can register custom or exploding tools;
- `JsonLogger` and `Tracer` are injectable;
- `ProviderRegistry` and `ModelRouter` can be injected into `build_container`
  (tests pass a custom registry/router); by default they are built from
  environment variables via `providers/config.py` (`provider_configs_from_env`);
- `HttpTransport` is a Protocol (`providers/http.py`): production uses
  `UrllibTransport`, tests inject a deterministic fake (no network);
- `ModelContextBuilder` (with its `ContextBudget` and `SecretRedactor`) is
  constructed from `Settings` and can be replaced in the container;
- `MemoryStore` can be injected into `build_container(memory_store=…)`; by
  default `SqliteMemoryStore` shares the application database.

## Request → execution data flow

1. HTTP request hits `ApiServer.handle` → request id bound (and echoed) →
   optional rate limiter → `Router` dispatch → bearer check.
2. Handler parses/validates JSON and calls exactly one service method.
3. Services enforce validation, lifecycle transitions (via `lifecycle/`),
   persist through repositories, and emit events through `EventBus`.
4. `POST /v1/tasks/{id}/execute` enqueues (if `created`), then calls
   `SequentialRuntime.execute`. The runtime dispatches by task input:
   - `{"prompt": ...}` → `ModelTaskRunner.run_task` (described below);
   - tool plans → `_run_plan` (below).
   The **tool-plan runtime**:
   - validates nothing about the plan again beyond re-parsing it defensively;
   - makes an **atomic conditional update** `queued → running` (prevents
     duplicate execution across threads/processes sharing the DB);
   - marks the agent `busy`;
   - re-reads the task at every step boundary and stops if it was cancelled or
     otherwise finalized (cooperative cancellation — see
     [`LIFECYCLE.md`](LIFECYCLE.md#cancellation));
   - for each plan step: looks up the tool spec, reads the latest approval for
     sensitive tools **matching the step's exact arguments**, evaluates
     `check_tool_permission(agent, spec, task_id=…, arguments=…, approval=…)`,
     and either consumes the approval at the invocation commit point and executes
     (schema-validated), parks for a new approval, or fails the task with a
     structured error; a consumed approval never authorizes a repeat invocation
     and triggers a fresh approval request;
   - persists each `ToolExecution` immediately; enforces the
     `max_tool_calls_per_task` budget (atomic `increment_tool_calls`, never a
     full-row write);
   - transitions the task to `succeeded` / `failed` via a compare-and-set
     (`_finalize`) that tolerates a concurrent cancel (the cancel wins) and
     releases the agent from `busy` to `ready`;
   - approval decisions/consumption/cancellation are atomic compare-and-set
     updates in `tasks/approvals.py` (see [`LIFECYCLE.md`](LIFECYCLE.md#approvals));
   - wraps everything in `try/except` to fail the task with
     `runtime_error` instead of leaving it stuck in `running`.
   - **Phase 3 additions**: the claim checks task dependencies and the
     `not_before` schedule, then opens an attempt (`begin_attempt`); the plan
     is materialised into `task_steps` checkpoints and each iteration picks
     `StepService.next_ready`; `$from` argument references are resolved from
     checkpointed outputs before the gate; a deadline is checked before every
     step and bounds every tool call; finalization closes the attempt and,
     for a retryable failure with attempts left, resets unfinished steps and
     parks the task as `retry_scheduled` instead of failing it.
   - The background worker (`TaskWorker.run_once`) runs the same
     `runtime.execute` for every runnable task in queue order — on a thread
     pool when `AGENT_CORE_WORKER_CONCURRENCY > 1` — after releasing retries
     whose backoff is due.
5. **Model task flow** (Phase 2): `ModelTaskRunner.run_task`:
   - loads agent + session, appends the user prompt to the transcript exactly
     once (`dedupe_key = task:<id>:prompt`);
   - retrieves memory: `MemoryService.search` as the agent inside the session
     returns only permitted records that match the prompt; they are appended
     to the system instructions as a budgeted `<stored_memory>` section
     (never to the transcript; delimiter neutralised; a retrieval failure is
     logged and the task continues);
   - builds `ModelContext` via `ModelContextBuilder`: agent `system_prompt`
     plus the memory section (redacted, kept separate from messages), session
     transcript (redacted, truncated to the token budget per the configured
     strategy), and tool definitions only for tools the agent already has
     granted;
   - builds a `ModelRequest` with a fresh `request_id`, `provider`/`model`
     from the task input or the agent's preference, `max_output_tokens`, and
     `ModelRequirements` (streaming, tool calls, min context/output tokens);
   - calls `ModelRouter.generate` (or `.stream` when streaming is configured):
     deterministic candidate selection → per-provider bounded retry policy →
     explicit fallback only when configured → normalized errors;
   - persists a `ModelInvocation` (provider id, model id, request id, task/
     session/agent refs, request/response status, finish reason, usage,
     latency, attempts/retries, error classification, routing decision — never
     prompt text or credentials) and the assistant `Message`;
   - persists every model tool-call as a `ToolProposal`
     (`ProposalService.create_many`, idempotent per task);
   - evaluates each proposal in order through the **same** Phase 1 gate:
     registry lookup → `check_tool_permission(agent, spec, task_id, arguments,
     approval)` where an approval is only considered if its stored arguments
     exactly equal the proposal arguments → consume approval at the invocation
     commit point → execute (if allowed) → persist `ToolExecution` → CAS proposal
     `executed`; sensitive
     proposals without a usable approval park the task in `waiting_approval`
     with `proposal.status = awaiting_approval`; denied proposals mark the
     proposal `denied`/`rejected` and fail the task. On resume
     (`resume_after_approval`) the model is **not** called again; the runner
     continues from the parked proposal;
   - finalizes through the existing task lifecycle with a normalized
     `result` payload (`type=model`, `text`, provider/model/request_id,
     finish_reason, usage, proposals, tool_executions count).
   A model task never loops: the model is called once per task and tool
   results are recorded in the transcript but not fed back to the model.
6. Any domain error is mapped by `errors.py` (`code`, `http_status`) to a JSON
   error body. Unexpected exceptions are logged server-side and returned as
   `500 internal_error` with no internals.

## Persistence model

SQLite (WAL mode, foreign keys ON, one connection guarded by a lock,
`BEGIN IMMEDIATE` transaction helper) with append-only migrations in
`persistence/migrations.py` and a `schema_migrations` table. Each migration
(its statements and its version row) is applied in one transaction, so a
failed migration rolls back completely and is retried on the next start.

Tables: `agents`, `sessions`, `tasks`, `task_transitions`, `approvals`,
`tool_executions`, `events`, `schema_migrations`, Phase 2 tables
`messages`, `model_invocations`, `tool_proposals`, and Phase 3 tables
`task_attempts`, `task_steps`, `memories`.

- `task_transitions` is an append-only history of every state change. Status
  writes are compare-and-set (`WHERE id = ? AND status = ?`), as are approval
  status writes, so concurrent actors never clobber each other's terminal
  state.
- `tool_executions` stores the result contract of every tool call, including
  denials (`ok=false`, structured error).
- `events` is the append-only internal event log.
- Cascade: deleting a task removes its transitions/executions; agents and
  sessions are `RESTRICT` to protect history integrity.
- `messages`: one row per transcript message (`user`/`assistant`/`tool`); a
  partial unique index on `(session_id, dedupe_key)` makes appends idempotent.
- `model_invocations`: metadata only. No prompt content, no response text, no
  API keys or headers; routing decision (provider/model/source/explanation/
  candidates) is stored as JSON.
- `tool_proposals`: ordered per task (`position`), `status` in
  `{pending, awaiting_approval, executed, rejected, denied, cancelled}`, CAS
  writes via `from_status`; terminal rows can never transition again.
- `task_attempts`: one row per execution attempt, unique on
  `(task_id, attempt)`; the row is opened with the counter increment in one
  transaction and closed exactly once (`WHERE status = 'running'`).
- `task_steps`: one row per plan step, unique on `(task_id, position)`; every
  write is a compare-and-set on the status the caller read. The row keeps the
  unresolved argument template, while the `tool_executions` row keeps the
  resolved arguments that were actually gated and executed.
- `tasks` gains `priority`, `depends_on` (JSON array), `timeout_seconds`,
  `max_attempts`, `attempt`, `next_attempt_at`, `not_before` (migration v3;
  legacy rows backfill to `normal` / `[]` / `1` / `0`).
- `memories`: one row per memory record; `idx_memories_agent(agent_id, status)`,
  `idx_memories_session(session_id)` and a partial unique index
  `idx_memories_key(agent_id, key_namespace, key) WHERE key IS NOT NULL AND
  status = 'active'`, so at most one active record owns a key while superseded
  history stays. Writes are compare-and-set on `(version, status)`.
- `sessions` gains `expires_at` and `last_activity_at` (migration v4; existing
  sessions are `NULL` and never expire).
- `approvals` gains `risk` (migration v5; `NOT NULL DEFAULT 'high'`, so
  approvals created before risk levels existed backfill to the conservative
  level). Migration 22 adds `binding_json` and `consumption_token`, plus
  `mission_requests.approval_id` and `approval_binding_json`; migration 23 adds
  the durable `coordination_gate_contexts` owner mapping. The consumption token
  is internal and is cleared after a durable assignment commits.

## Distributed mission dispatch (optional)

`agent_core/distributed/` adds delivery of mission steps to worker nodes. It is off by default.

- **Source of truth.** The mission assignment (`mission_requests`) decides who holds a step and
  what it reported. A transport delivery is a view on that assignment, keyed by the assignment's
  `request_id`.
- **Atomic dispatch.** `DistributedMissionDispatch.open_assignment` opens the assignment and
  enqueues its delivery in one transaction. `MissionDispatch` calls it where it used to open the
  assignment directly.
- **Node path.** Lease (bound agents only, capacity checked) → work → single fenced commit. The
  commit writes the mission result inside the same transaction as the transport's `done`
  transition. Lease, heartbeat, and completion recheck the latest open assignment and its
  exact durable approval binding; stale or tampered deliveries are closed without execution.
- **Independent processes.** A node-side `MissionRequestStore` can validate the consumed
  approval row directly from SQLite, so gated delivery does not depend on the parent
  process's in-memory `ApprovalService`.
- **Advancement.** The scheduler is still the only advancement path. Its tick runs node-loss
  maintenance, and nothing else advances missions.

See [DISTRIBUTED_TRANSPORT.md](DISTRIBUTED_TRANSPORT.md) for guarantees, security, and limits.

## Extensibility points

- **Model providers**: implement the `ModelProvider` protocol
  (`models()`, `capabilities(model)`, `generate(request)`, `stream(request)`)
  and register it with a `ProviderConfig`; routing, health, retries, fallback,
  persistence and proposal gating apply unchanged. `AnthropicProvider` and
  `GeminiProvider` are worked examples (official providers chosen over SDKs
  because the runtime stays stdlib-only; they speak the Anthropic Messages and
  Google Gemini APIs directly over `urllib`). See [`PROVIDERS.md`](PROVIDERS.md)
  and [`GEMINI.md`](GEMINI.md).
- **Routing policy**: `ModelRouter` accepts default provider/model, an explicit
  `FallbackPolicy`, and per-provider `RetryPolicy` — configured through
  environment variables (`docs/CONFIGURATION.md`), not hardcoded. See
  [`ROUTING.md`](ROUTING.md).
- **Real tools**: implement `Tool` and register it; the permission, approval,
  validation (input and output) and persistence machinery applies unchanged,
  including for model-proposed calls. Tools that need host capabilities go
  through `ExtensionHost`: implement `ToolExtension` (a manifest plus
  `tools()`), put the extension name on `AGENT_CORE_EXTENSION_ALLOWLIST` and
  its capabilities on `AGENT_CORE_EXTENSION_CAPABILITIES`, and activate it
  with `container.extensions.activate(extension)`. Every extension tool is
  forced sensitive with risk at least `high`. An adapter for an external
  execution service would call that service from inside such a tool — neither
  the adapter nor any real side-effect tool is built in this repository. Only
  safe mock tools exist today. See [`TOOLS.md`](TOOLS.md).
- **Storage**: implement the repository Protocols for another database.
- **Memory backend**: implement the `MemoryStore` Protocol (`add`, `get`,
  `find_active_by_key`, compare-and-set `update`, `delete`, `list`, `count`,
  `expire_due`, `transaction`, `close`) and pass it to `build_container`;
  permissions, conflict policies, expiry, retention and ranking are unchanged.
  `HybridMemoryRetriever` currently combines `MemoryService.search` results
  with deterministic local feature hashing; it is not a learned semantic model
  and requires no vector database. See [`MEMORY_ARCHITECTURE.md`](MEMORY_ARCHITECTURE.md).
- **Multi-agent coordination**: task `depends_on` may cross agents, so one
  agent's task can wait for another agent's task to succeed; an agent runs at
  most `AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS` tasks at once and different
  agents run concurrently in the worker. Capability-based delegation, persisted
  peer conversations, durable missions, namespaced shared memory, artifacts,
  review/consensus, and mission-backed planning are implemented on their
  documented canonical paths. They are bounded coordination mechanisms, not an
  unbounded autonomous loop; see [`MULTI_AGENT_ARCHITECTURE.md`](MULTI_AGENT_ARCHITECTURE.md)
  and [`REMAINING_LIMITATIONS.md`](REMAINING_LIMITATIONS.md) for the remaining
  isolation and recovery boundaries.


## Deep Integration & Architecture Repair (Phase 2)

The unified `agent_core` runtime wires the canonical local execution paths in `agent_core/bootstrap.py`; optional and library-only boundaries are listed below and in the Mission 4 integration report rather than implied to be production-deployed:

- **Persistence (SQLite Migration v6 — `deep_integration_persistence`)**: Adds `tool_idempotency`, `workflows`, and `goals` tables alongside existing `agents`, `sessions`, `tasks`, `task_steps`, `approvals`, `memories`, and `audit_logs`.
- **Reasoning-to-Execution (`agent_core/reasoning/bridge.py`)**: `ReasoningOrchestrationBridge` compiles dependency-ordered `Plan` graphs into canonical `TaskService` step plans, validates every step against `ToolRegistry` and `AgentService` `allowed_tools`, rejects unregistered/unauthorized capabilities, and updates `GoalManager` via `execute_plan_via_runtime(...)`.
- **Candidate planning (`agent_core/reasoning/advanced.py`)**: `ModelBackedPlanningStrategy` requests up to three JSON-schema-constrained alternatives through the shared `ModelRouter`; `PlanningEngine` validates graph/resource/prerequisite/deadline constraints, and `DecisionEngine` ranks only valid options. Model/provider failures and malformed outputs produce explicit fallback rationales. Revision prompts are bounded and include execution outcomes/evaluation gaps rather than hidden reasoning text.
- **Persisted multi-step plans (`agent_core/planning/`)**: `PlanningService` remains the public persisted planning entry point. Both its sequential executor and DAG executor materialize work through canonical task/runtime controls. Caller acceptance checks are evaluated against persisted step outputs before a plan is marked complete.
- **Reasoning feedback boundary**: `GoalRunner` provides a bounded plan → execute → evaluate → revise cycle. The ordinary `ModelTaskRunner` remains single-call-per-task; tool results are not fed into an autonomous model loop in the same task.
- **Hybrid Memory in Model Context (`agent_core/runtime/model_executor.py`)**: `ModelTaskRunner._memory_section` queries `HybridMemoryRetriever` + `ContextOptimizer` before model calls, enforces `MemoryPermissions`, falls back gracefully to lexical `MemoryService.search()`, and safeguards critical/high-importance records during `MemoryConsolidator.consolidate()`.
- **Multi-Agent & Workflow Runtime**: `CapabilityRegistry.sync_from_agent_service()` discovers registered agents; `SupervisorAgent.coordinate()` runs a validated step graph with capacity-reserved workers, deadlines, cancellation, safe failover, supervisor dispatch and attempt budgets, approval holds, clarification and handoff signals, and durable mission checkpoints with resume (migration 11, `coordination_missions` and `coordination_checkpoints`); `SupervisorAgent.coordinate_runtime()` executes delegated steps through `TaskService` + `SequentialRuntime` (see [`MULTI_AGENT_ARCHITECTURE.md`](MULTI_AGENT_ARCHITECTURE.md)); `WorkflowEngine` applies `WorkflowStep.timeout_s` deadlines via `ThreadPoolExecutor`, persists checkpoints to `SqliteWorkflowStore`, and supports `run_with_tasks(...)`. Workflow actions receive cooperative cancellation signals; a non-cooperative action may continue in its thread after a timed-out result, so this is not process isolation (see [`WORKFLOW_EXECUTION.md`](WORKFLOW_EXECUTION.md)).
- **Provider & Tool Intelligence**: `ModelRouter` integrates `CircuitBreaker`, `BudgetLedger`, and `ProviderPerformanceTracker`. `SequentialRuntime` integrates `ToolHealthMonitor` and persistent `SqliteToolIdempotencyStore`.
- **Scoped Token Auth & `/v1` Endpoints**: `ApiServer` verifies HMAC-SHA256 `TokenAuthority` bearer tokens (signed with dedicated `AGENT_CORE_TOKEN_SIGNING_SECRET`) and exposes `/v1/tokens`, `/v1/goals`, `/v1/goals/{goal_id}/plan`, `/v1/workflows`, `/v1/supervisor/coordinate`, `/v1/supervisor/roster`, and `/v1/evaluation/report`.
