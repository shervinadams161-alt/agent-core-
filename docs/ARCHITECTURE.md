# Architecture

SELF Agent Core is a layered, dependency-injected runtime. Every boundary is
a typed Protocol so implementations can be replaced (and tests can inject
fakes) without touching the core. The core is independent of any AI model
provider by design.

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
        │     │ approvals    │  │ builtin     │ │              │ │              │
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

### Responsibility of each module

| Module | Responsibility | Does **not** do |
|---|---|---|
| `agents/` | Register agents, fetch config, transition lifecycle, operator-only tool grants | Execute tasks |
| `sessions/` | Session lifecycle bound to one agent | Own tasks |
| `tasks/` | Task creation (input plan validation), lifecycle transitions, append-only transition log, history, approval lifecycle | Run tools |
| `context/` | Build a read-only `ExecutionContext` (identity, grants, schemas, budget) | Store state, call models |
| `tools/` | Tool contract (`Spec`, `Result`, `ToolError`), registry, JSON-schema-subset validation, safe built-ins | Decide permissions |
| `permissions/` | Pure default-deny decision: grant required, approval required for sensitive tools | Persist approvals (that is `tasks/approvals.py`) |
| `events/` | Typed event contracts, persisted append-only event log, subscriber fan-out | Business decisions |
| `persistence/` | SQLite handle, ordered idempotent migrations, repository interfaces and implementations | Business rules |
| `runtime/` | Execute a queued task plan: atomic claim, permission gate, approval parking, bounded tool calls, failure containment, persistence of every step | Provider/model logic |
| `observability/` | Structured JSON logger (redacting known secrets), `Tracer` with trace ids and timed spans | Ship to external collectors |
| `api/` | Versioned `/v1` HTTP surface, auth, body-size limit, JSON error mapping, CLI | Contain domain logic |
| `lifecycle/` | Immutable transition tables + `StateMachine.require` | Mutate entities |

## Dependency injection

`agent_core/bootstrap.py` is the only place that constructs objects. It
builds a `Container` holding: `settings`, `db`, `uow`, `registry`, `events`,
`tracer`, `logger`, `agents`, `sessions`, `approvals`, `tasks`, `runtime`,
`clock`. Services accept their collaborators as constructor arguments:

- repositories are Protocols (`AgentRepository`, `TaskRepository`, …) so the
  storage engine can be replaced;
- `Clock` is injectable (`SystemClock` in production, `ManualClock` in tests);
- `ToolRegistry` is passed in, so tests can register custom or exploding tools;
- `JsonLogger` and `Tracer` are injectable.

## Request → execution data flow

1. HTTP request hits `ApiServer.handle` → bearer check → `Router` dispatch.
2. Handler parses/validates JSON and calls exactly one service method.
3. Services enforce validation, lifecycle transitions (via `lifecycle/`),
   persist through repositories, and emit events through `EventBus`.
4. `POST /v1/tasks/{id}/execute` enqueues (if `created`), then calls
   `SequentialRuntime.execute`. The runtime:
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
     and either executes (schema-validated), parks for a new approval, or
     fails the task with a structured error; a consumed approval never
     authorizes a repeat invocation and triggers a fresh approval request;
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
5. Any domain error is mapped by `errors.py` (`code`, `http_status`) to a JSON
   error body. Unexpected exceptions are logged server-side and returned as
   `500 internal_error` with no internals.

## Persistence model

SQLite (WAL mode, foreign keys ON, one connection guarded by a lock,
`BEGIN IMMEDIATE` transaction helper) with append-only migrations in
`persistence/migrations.py` and a `schema_migrations` table.

Tables: `agents`, `sessions`, `tasks`, `task_transitions`, `approvals`,
`tool_executions`, `events`, `schema_migrations`.

- `task_transitions` is an append-only history of every state change. Status
  writes are compare-and-set (`WHERE id = ? AND status = ?`), as are approval
  status writes, so concurrent actors never clobber each other's terminal
  state.
- `tool_executions` stores the result contract of every tool call, including
  denials (`ok=false`, structured error).
- `events` is the append-only internal event log.
- Cascade: deleting a task removes its transitions/executions; agents and
  sessions are `RESTRICT` to protect history integrity.

## Extensibility points (later phases)

- **Model provider / router**: implement `AgentRuntime` (or a planner that
  produces the same step plan) and swap it in `bootstrap.py`. Nothing in the
  core imports a provider.
- **Real tools**: implement `Tool` and register it; the permission, approval,
  validation and persistence machinery applies unchanged. A dev-environment
  adapter would call `POST /v1/workspaces/{id}/exec` (argv only) from inside a
  tool implementation, configured with explicit grants and sensitivity flags —
  it is **not** built in Phase 1.
- **Storage**: implement the repository Protocols for another database.
- **Multi-agent orchestration**: not in this repository yet; the agent/task/
  session model is the substrate it will build on.
