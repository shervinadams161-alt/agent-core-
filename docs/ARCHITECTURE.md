# Architecture

> **Phase 3 note (2026-12-14).** This document describes the Phase 1/2
> architecture that this branch builds on. The management-core audit
> (`docs/MANAGEMENT_CORE_AUDIT.md`) and the Phase 3 roadmap
> (`docs/MANAGEMENT_CORE_ROADMAP.md`) record what is being added on top of it;
> the sections below are updated as each increment lands.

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

### Responsibility of each module

| Module | Responsibility | Does **not** do |
|---|---|---|
| `agents/` | Register agents, fetch config, transition lifecycle, operator-only tool grants | Execute tasks |
| `sessions/` | Session lifecycle bound to one agent; `ConversationService` for the persisted transcript (ordered, deduplicated, no system role) | Own tasks; call models |
| `tasks/` | Task creation (input plan validation), lifecycle transitions, append-only transition log, history, approval lifecycle | Run tools |
| `context/` | Build a read-only `ExecutionContext` (identity, grants, schemas, budget) | Store state, call models |
| `tools/` | Tool contract (`Spec`, `Result`, `ToolError`), registry, JSON-schema-subset validation, safe built-ins | Decide permissions |
| `permissions/` | Pure default-deny decision: grant required, approval required for sensitive tools | Persist approvals (that is `tasks/approvals.py`) |
| `events/` | Typed event contracts, persisted append-only event log, subscriber fan-out | Business decisions |
| `persistence/` | SQLite handle, ordered idempotent migrations, repository interfaces and implementations | Business rules |
| `runtime/` | Execute a queued task: tool plans via `SequentialRuntime`; model tasks via `ModelTaskRunner` (context → route → call → normalize → persist → gate proposals) | Define provider protocols; store credentials |
| `providers/` | `ModelProvider` protocol, request/response models, `MockProvider`, `AnthropicProvider`, `GeminiProvider` (Google AI Studio; both stdlib HTTP + SSE), `ProviderRegistry` with health, `ModelRouter` (deterministic selection, capabilities, explicit fallback, bounded retries), retry policy, HTTP transport abstraction | Contain agent/task business rules; decide permissions |
| `context/` | Phase 1 structural `ExecutionContext` + Phase 2 `ModelContextBuilder` (token budget, truncation strategies, secret redaction) | Persist state; call providers |
| `tasks/proposals.py` | Persist model tool-call proposals, ordered per task, CAS status transitions, cancellation | Execute proposals |
| `observability/` | Structured JSON logger (redacting known secrets), `Tracer` with trace ids and timed spans | Ship to external collectors |
| `api/` | Versioned `/v1` HTTP surface, auth, body-size limit, JSON error mapping, CLI | Contain domain logic |
| `lifecycle/` | Immutable transition tables + `StateMachine.require` | Mutate entities |

## Dependency injection

`agent_core/bootstrap.py` is the only place that constructs objects. It
builds a `Container` holding: `settings`, `db`, `uow`, `registry`, `events`,
`tracer`, `logger`, `agents`, `sessions`, `approvals`, `tasks`, `runtime`,
`clock`, and in Phase 2 `providers`, `router`, `conversation`, `proposals`,
`model_context_builder`, `model_runner`. Services accept their collaborators as
constructor arguments:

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
  constructed from `Settings` and can be replaced in the container.

## Request → execution data flow

1. HTTP request hits `ApiServer.handle` → bearer check → `Router` dispatch.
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
5. **Model task flow** (Phase 2): `ModelTaskRunner.run_task`:
   - loads agent + session, appends the user prompt to the transcript exactly
     once (`dedupe_key = task:<id>:prompt`);
   - builds `ModelContext` via `ModelContextBuilder`: agent `system_prompt`
     (redacted, kept separate from messages), session transcript (redacted,
     truncated to the token budget per the configured strategy), and tool
     definitions only for tools the agent already has granted;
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
     exactly equal the proposal arguments → execute (if allowed) → persist
     `ToolExecution` → CAS proposal `executed` → consume approval; sensitive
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
`persistence/migrations.py` and a `schema_migrations` table.

Tables: `agents`, `sessions`, `tasks`, `task_transitions`, `approvals`,
`tool_executions`, `events`, `schema_migrations`, and Phase 2 tables
`messages`, `model_invocations`, `tool_proposals`.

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
  validation and persistence machinery applies unchanged, including for
  model-proposed calls. A dev-environment adapter would call
  `POST /v1/workspaces/{id}/exec` (argv only) from inside a tool
  implementation, configured with explicit grants and sensitivity flags — it
  is **not** built in this repository. Only safe mock tools exist today.
- **Storage**: implement the repository Protocols for another database.
- **Multi-agent orchestration**: not in this repository yet; the agent/task/
  session model is the substrate it will build on.
