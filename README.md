# SELF Agent Core

Runtime foundation for registerable, permissioned agents with an AI model
router: agents, sessions, tasks, explicit lifecycle state machines,
default-deny tool permissions, operator approvals for sensitive operations,
SQLite persistence, structured events/tracing, a versioned HTTP API, and a
provider-agnostic model layer where **every model-generated tool call is only a
proposal** that must pass the existing permission and approval gate.

**Status: Phase 2 implemented; Phase 3 Increments 1–5 implemented.** Mission 4
consolidation findings and the exact offline verification boundary are recorded in
[`docs/MISSION4_FINAL_REPORT.md`](docs/MISSION4_FINAL_REPORT.md); they are not a
production-readiness claim. Phase 1 built the agent control plane (lifecycle,
permissions, approvals, runtime, API). Phase 2 adds the model router and AI
provider integration on top of it:

- **Providers**: a `ModelProvider` interface, a deterministic offline `mock`
  provider, a real **Anthropic** provider (Messages API over stdlib HTTP, no
  SDK dependency), and a real **Google Gemini** provider via Google AI Studio
  (Gemini API over stdlib HTTP + SSE, no SDK dependency). Providers are
  replaceable and registered by name. See [`docs/GEMINI.md`](docs/GEMINI.md).
- **Routing**: deterministic `ModelRouter` selecting provider/model by explicit
  request, agent preference, default, availability/health, capabilities,
  context-window requirements, output limits, streaming/structured/tool support
  and explicit fallback — with routing explanations in logs and persisted
  invocation metadata. No silent model substitution; explicit error when no
  compatible provider exists.
- **Request handling**: normalized `ModelRequest`/`ModelResponse`, token usage,
  request IDs, timeouts, normalized provider errors, bounded retries with
  backoff, SSE streaming, structured tool-call proposals.
- **Context**: conversation transcript persisted per session, message ordering
  and dedupe, configurable truncation strategies, system prompt kept separate,
  and secret redaction so internal secrets/env values never reach a model.
- **Runtime**: a task whose input is `{"prompt": "..."}` is executed by the
  model runtime: build context → route → call model → normalize → persist
  metadata → gate any proposed tool calls → finish through the existing task
  lifecycle.
- **Persistence/observability**: invocation metadata persisted without prompt
  text or credentials; structured events for routing, requests, failures,
  retries, context construction and proposals.

**Phase 3 (in progress).** The management-core audit
([`docs/MANAGEMENT_CORE_AUDIT.md`](docs/MANAGEMENT_CORE_AUDIT.md)) and roadmap
([`docs/MANAGEMENT_CORE_ROADMAP.md`](docs/MANAGEMENT_CORE_ROADMAP.md)) drive
incremental additions. Increment 1 adds the **task orchestration core**:
priority, `not_before` scheduling, cross-agent task dependencies, step
dependencies with `$from` output references, persisted step checkpoints,
per-task and per-tool timeouts, bounded retries with backoff and attempt
history, a queue view, an in-process worker and crash recovery — while the
permission/approval gate is unchanged for every step. Increment 2 adds the
**memory core and session expiry**: durable, permissioned memory records
(`agent` / `session` / `shared` scope) with keyed conflict policies, optimistic
concurrency, per-record expiry and a per-agent retention cap; lexical (BM25)
retrieval combined with importance, confidence and recency; `memory.remember` /
`memory.recall` tools behind the normal grant gate; a budgeted, delimited
memory section in model tasks; and session deadlines that close expired
sessions and refuse new tasks. Increment 3 adds **tool and permission
hardening**: risk levels on tools (an operator approval is required for
`sensitive` tools *or* risk `high`/`critical`, and the level is recorded on the
approval), a registry enable state (a disabled tool cannot execute or be newly
granted and is reported as disabled by the API), output validation against
each tool's declared `output_schema`, an extension host with an explicit
allowlist, capability declarations and every extension tool forced sensitive,
and an operator-only audit trail (`GET /v1/audit`) with category filter and
cursor over the append-only event log. Increment 4 adds **observability, API
hardening and configuration**: in-process metrics with Prometheus exposition
plus persisted statistics computed from the database, `GET /v1/diagnostics`
(stuck tasks, provider health, recent errors), `limit`/`offset` paging on
every list endpoint, validated `X-Request-Id` on every response and log
record, an optional per-client rate limiter, `GET /v1/openapi.json` generated
from the route table, `AGENT_CORE_ENV` profiles (production refuses to start
insecurely and never registers the implicit mock provider), provider key
format validation, and redaction by field name *and* credential-shaped value.
Increment 5 completes the **agent lifecycle and multi-agent coordination**:
agent health and lifecycle views, guarded initialization, operator-only
idempotent shutdown that cancels the agent's tasks and approvals, one task at
a time per agent enforced inside the atomic claim (`409 agent_busy`), a worker
thread pool so different agents run concurrently, and recovery of agents left
`busy` by a crash.

The **deep-integration layer** adds a bounded reasoning engine
(`agent_core/reasoning/`: goals, planning strategies, plan → execute →
evaluate → replan within configured limits), a persisted workflow engine
(`agent_core/workflow/`: DAG steps with cooperative timeout/cancellation and
crash recovery), an operator-triggered multi-agent supervisor
(`agent_core/multi_agent/`: capability discovery with capacity reservation and
health cooldowns, route-authorized idempotent message bus, dependency-ordered
delegated steps with output contracts, deadlines, and failover only before a
worker starts or for idempotent steps; `POST /v1/supervisor/coordinate`,
`GET /v1/supervisor/roster`; durable missions with checkpoints and resume in the
library, supervisor dispatch and attempt budgets, approval gates for delegated
steps, clarification and handoff round-trips, namespaced shared memory and
content-addressed artifacts, evidence comparison and weighted consensus, and
coordination metrics; see `docs/MULTI_AGENT_ARCHITECTURE.md`),
scoped HMAC-SHA256 per-agent tokens with an explicit route→scope policy
(`POST /v1/tokens`), hybrid memory retrieval (BM25 plus a local
feature-hashing embedding), and a persistent provider budget ledger.

Out of scope (deliberately not implemented): unbounded autonomous multi-agent
orchestration and unbounded model-driven planning loops (the reasoning engine's
replanning is bounded by `ReasoningConfig` and the multi-step planning engine
revisions are bounded by `MAX_PLAN_REVISIONS` — plans are deterministically
verified, never executed unverified), browsers, shell/terminal access,
arbitrary code execution, real external side-effect tools, neural or hosted
semantic memory embeddings, vector databases, multi-process workers, production
deployment automation. The built-in tools remain safe mock tools (`echo`, `time.now`, `math.evaluate`,
`text.summarize`, plus the sensitive `mock.publish_report`), joined by the
grant-gated `memory.remember` and `memory.recall`.

## Quick start

```sh
python3 -m venv .venv
.venv/bin/pip install --quiet -r requirements-dev.txt

# 1. Run the Phase 1 vertical slice in-process and print a JSON report
.venv/bin/python -m agent_core demo --db var/demo.db

# 2. Run the HTTP API (binds 127.0.0.1:8430 by default; mock provider registered)
.venv/bin/python -m agent_core serve --port 8430
# in another shell:
curl -s http://127.0.0.1:8430/v1/health
curl -s -H "Authorization: Bearer $AGENT_CORE_API_TOKEN" http://127.0.0.1:8430/v1/providers

# 3. Run the test suite
.venv/bin/python -m pytest tests/unit -q
.venv/bin/python -m pytest tests/integration -q
```

With `AGENT_CORE_API_TOKEN` set, every non-public route requires
`Authorization: Bearer <token>`. Without a token the server refuses to bind
any non-loopback address. `AGENT_CORE_OPERATOR_KEY` (sent as `X-Operator-Key`)

is required for the 35 operator-only routes (`auth=operator` in the OpenAPI

spec, each calling `require_operator`) — permission and model-config changes,
agent shutdown, session expiry, task recovery, worker start/stop, approval
decisions, tool enable/disable, the audit trail, token issuance, mission
scheduler and report, and the budget-ledger reset. Setting it is optional; it
is **disabled** when unset.
`AGENT_CORE_ENV=production` makes both mandatory, refuses `DEBUG` logging and
never registers the implicit mock provider. Every response carries an
`X-Request-Id` (yours when it is well formed, otherwise generated).

Try a model task against the offline mock provider:

```sh
# 1. register an agent with a granted tool and a model preference
curl -s -X POST http://127.0.0.1:8430/v1/agents \
  -H "Authorization: Bearer $AGENT_CORE_API_TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"assistant","allowed_tools":["echo"],"system_prompt":"Be concise."}'
# 2. create and activate a session, then create a task with {"prompt": "..."}
# 3. POST /v1/tasks/{id}/execute  -> task succeeded with the model result
```

Configure a real provider (credentials only via environment; never committed):

```sh
# Anthropic
export AGENT_CORE_ANTHROPIC_API_KEY=...       # NOT stored in this repo
export AGENT_CORE_MODEL_PROVIDER=anthropic
export AGENT_CORE_MODEL=claude-sonnet-5-5

# Google Gemini via Google AI Studio (GEMINI_API_KEY is read from the env only)
export GEMINI_API_KEY=...                    # NOT stored in this repo
export AGENT_CORE_MODEL_PROVIDER=gemini
export AGENT_CORE_MODEL=gemini-4-hydrogen    # model is configurable, never hardcoded
```

Run the **opt-in real Gemini integration tests** (skipped unless both the key
and the explicit opt-in flag are set; never runs in CI):

```sh
GEMINI_API_KEY=... AGENT_CORE_REAL_GEMINI_TESTS=1 \
  .venv/bin/python -m pytest tests/integration/real_gemini -v
```

Copy `.env.example` for the full set of environment variables.

## Control Panel UI

A bilingual (Persian RTL / English LTR) static Control Panel prototype lives
at [`ui/agent-core-control-panel-fa.html`](ui/agent-core-control-panel-fa.html).
With the API server running (quick start step 2 above), open
<http://127.0.0.1:8430/ui/agent-core-control-panel-fa.html> — it is served
same-origin by the API itself, so no CORS or extra server is involved. Paste
the API token into Settings → API keys to load live health/provider/model/
agent/event data and to use the live chat composer (`POST /v1/chat`, one
synchronous turn through the model router — try sending «سلام»); the token
(and optional operator key) stay only in the tab’s memory and are never
stored or shown. Controls without a backing API
endpoint are labelled preview in the page. See
[`docs/CONTROL_PANEL.md`](docs/CONTROL_PANEL.md) for the live-versus-preview
breakdown.

## Repository layout

```
agent_core/
  agents/          agent definitions and lifecycle (register, get, configure, transition, grant),
                   guarded initialize / shutdown / health / lifecycle stream (lifecycle.py)
  tasks/           task creation, plan/model-task validation, transitions, history, approvals, proposals,
                   attempts/retries, step checkpoints (steps.py), queue view (queue.py)
  sessions/        session lifecycle bound to an agent (with expiry deadlines) + persisted transcript
  memory/          memory records: permissions, retrieval ranking, store protocol, service
  context/         structural context AND model context (budget, truncation, secret redaction)
  providers/       ModelProvider interface, mock + Anthropic + Gemini providers, registry+health, router, retries, HTTP
  tools/           tool contracts (spec, risk level), registry with enable state, input/output
                   validation, governance + extension host, safe built-in tools, memory tools
  permissions/     default-deny policy, approval decisions for sensitive / high-risk tools
  events/          internal event contracts, audit categories, persisted append-only event bus
  persistence/     SQLite database, migrations, repository interfaces + implementations,
                   SQLite memory store (memory_store.py)
  runtime/         executor (tool plans) + model task runner (proposal-gated model execution)
                   + background task worker (worker.py)
  observability/   structured JSON logging with redaction, request ids, trace contexts and spans,
                   in-process metrics + Prometheus exposition, persisted statistics, rate limiter,
                   diagnostics
  api/             versioned /v1 HTTP API (stdlib ThreadingHTTPServer), paging, declarative route
                   table + OpenAPI, CLI
  reasoning/       goals, dependency graph, planning strategies, plan executor, GoalRunner,
                   reasoning-orchestration bridge
  workflow/        DAG workflow spec, persisted workflow engine (cooperative timeout/cancel,
                   crash recovery), task-backed dispatch
  multi_agent/     capability registry (capacity, health), route-authorized idempotent message bus,
                   supervisor, durable missions, approval gates, shared memory, artifacts, consensus
  lifecycle/       explicit state machines for agents, sessions, tasks
  bootstrap.py     composition root (dependency injection)
  config.py        typed env configuration with safe defaults and validation
  errors.py        error taxonomy mapped to HTTP status codes
tests/
  unit/            fast tests (no sockets, no network; mocked HTTP for providers)
  integration/     real-socket HTTP tests, restart recovery, optional live-provider tests
                   (real_gemini/ is opt-in Group 2, skipped without key + explicit flag)
docs/              ARCHITECTURE, API, LIFECYCLE, TASKS, MEMORY, TOOLS, OBSERVABILITY, SECURITY, DEVELOPMENT,
                   LIMITATIONS, PROVIDERS, GEMINI, ROUTING, CONFIGURATION, REQUEST_LIFECYCLE,
                   TROUBLESHOOTING, MANAGEMENT_CORE_AUDIT, MANAGEMENT_CORE_ROADMAP,
                   FINAL_REPOSITORY_AUDIT, REPOSITORY_INVESTIGATION, TECHNICAL_RESEARCH,
                   REMEDIATION_PLAN.md
.github/workflows/ ci.yml (lint, typecheck, unit, integration, vertical slice, security),
                   real-gemini.yml (manual-only opt-in real Gemini tests)
```

The current repository audit and remediation verification are documented in
[`docs/FINAL_REPOSITORY_AUDIT.md`](docs/FINAL_REPOSITORY_AUDIT.md).

## How the two runtimes work

A task's input determines which runtime path executes it:

- **Tool-plan task** — `{"tool": "...", "arguments": {...}}` or `{"steps": [...]}`:
  the Phase 1 sequential executor (`SequentialRuntime`) runs the plan with
  permission checks and approval gating.
- **Model task** — `{"prompt": "...", "provider"?: ..., "model"?: ...,
  "max_output_tokens"?: ...}`: the Phase 2 model runner (`ModelTaskRunner`)
  loads session context, builds a budgeted request, routes to a provider/model,
  calls the model (bounded retries + explicit fallback), normalizes the
  response, persists metadata, and evaluates **each** proposed tool call
  through the existing permission/approval system. Nothing is ever executed
  without passing that gate; sensitive proposals park the task in
  `waiting_approval` until an operator decides.

Restart the process against the same SQLite file and the state is still there
(`tests/integration/test_restart_recovery.py`). A tool plan is checkpointed per
step, so a retry after a failure or a crash continues at the first unfinished
step (`tests/integration/test_crash_recovery.py`).

Dispatch tasks in the background instead of executing them inline:

```sh
# dedicated worker: releases due retries, executes runnable tasks, recovers orphans
.venv/bin/python -m agent_core worker --db var/agent_core.db
# or start the embedded worker with the API
AGENT_CORE_WORKER_ENABLED=true .venv/bin/python -m agent_core serve
```

Give an agent a durable memory and use it in a model task:

```sh
# store a keyed record (agent scope; an operator key is needed for shared scope)
curl -s -X POST http://127.0.0.1:8430/v1/memories \
  -H "Authorization: Bearer $AGENT_CORE_API_TOKEN" -H 'Content-Type: application/json' \
  -d '{"agent_id":"agt_...","content":"The deploy window is Tuesday 02:00 UTC",
       "key":"deploy.window","tags":["ops"],"importance":0.9}'
# a model task for that agent retrieves matching records and receives them as a
# budgeted <stored_memory> section of its system instructions (never the transcript)
curl -s -X POST http://127.0.0.1:8430/v1/tasks \
  -H "Authorization: Bearer $AGENT_CORE_API_TOKEN" -H 'Content-Type: application/json' \
  -d '{"agent_id":"agt_...","session_id":"ses_...","title":"ask","input":{"prompt":"When is the deploy window?"}}'
```

See [`docs/MEMORY.md`](docs/MEMORY.md) for scopes, permissions, conflict
policies, retrieval, expiry, retention and the memory tools.

Inspect an agent and the instance itself:

```sh
# health and lifecycle of one agent (status, task counts, stuck tasks, tools)
curl -s http://127.0.0.1:8430/v1/agents/agt_.../health \
  -H "Authorization: Bearer $AGENT_CORE_API_TOKEN"
# instance diagnostics, JSON metrics and Prometheus exposition
curl -s http://127.0.0.1:8430/v1/diagnostics -H "Authorization: Bearer $AGENT_CORE_API_TOKEN"
curl -s http://127.0.0.1:8430/v1/metrics/prometheus -H "Authorization: Bearer $AGENT_CORE_API_TOKEN"
# stop an agent: cancels its tasks and pending approvals, then suspends it
curl -s -X POST http://127.0.0.1:8430/v1/agents/agt_.../shutdown \
  -H "Authorization: Bearer $AGENT_CORE_API_TOKEN" -H "X-Operator-Key: $AGENT_CORE_OPERATOR_KEY" \
  -H 'Content-Type: application/json' -d '{"mode": "suspend", "reason": "maintenance"}'
```

See [`docs/OBSERVABILITY.md`](docs/OBSERVABILITY.md) for the signals and
[`docs/TASKS.md`](docs/TASKS.md) for dispatch, concurrency and recovery.

Take a tool out of service, or read the audit trail (both need the operator key):

```sh
# disable a tool: it stays listed, cannot execute and cannot be newly granted
curl -s -X PATCH http://127.0.0.1:8430/v1/tools/echo \
  -H "Authorization: Bearer $AGENT_CORE_API_TOKEN" -H "X-Operator-Key: $AGENT_CORE_OPERATOR_KEY" \
  -H 'Content-Type: application/json' -d '{"enabled": false}'
# who did what, by category, paged with a cursor
curl -s "http://127.0.0.1:8430/v1/audit?category=permissions&limit=50" \
  -H "Authorization: Bearer $AGENT_CORE_API_TOKEN" -H "X-Operator-Key: $AGENT_CORE_OPERATOR_KEY"
```

## Documentation

| Document | Contents |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | module boundaries, dependency injection, data flow, provider layer |
| [`docs/INTEGRATION_STATUS.md`](docs/INTEGRATION_STATUS.md) | current integration status and subsystem boundaries |
| [`docs/MISSION4_FINAL_REPORT.md`](docs/MISSION4_FINAL_REPORT.md) | final consolidation audit, exact CI/test evidence, estimates, limitations, and cleanup record |
| [`docs/API.md`](docs/API.md) | HTTP API reference (including `/v1/providers`, `/v1/models`, `/v1/models/route`, messages) |
| [`docs/CONTROL_PANEL.md`](docs/CONTROL_PANEL.md) | Control Panel UI: serving the static prototype, live vs preview controls, in-memory token handling |
| [`docs/LIFECYCLE.md`](docs/LIFECYCLE.md) | state machines and transition rules, agent initialize/shutdown/health, per-agent concurrency |
| [`docs/TASKS.md`](docs/TASKS.md) | task creation, dispatch, per-agent concurrency, retries, approvals, recovery |
| [`docs/MEMORY.md`](docs/MEMORY.md) | memory records: scopes, permissions, conflict policies, retrieval, expiry, retention, tools |
| [`docs/OBSERVABILITY.md`](docs/OBSERVABILITY.md) | request ids, logs and redaction, metrics and Prometheus, diagnostics, rate limiting, traces, audit |
| [`docs/TOOLS.md`](docs/TOOLS.md) | tool contract, the permission/approval gate, registry and enable state, built-ins, memory tools, extensions |
| [`docs/SECURITY.md`](docs/SECURITY.md) | security model, trust boundaries, proposal gating, secret handling |
| [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md) | known limitations and missing functionality (implemented vs planned) |
| [`docs/INTEGRATION_GUIDE.md`](docs/INTEGRATION_GUIDE.md) | Full Workspace v2: execution backends, Chromium/noVNC desktop, coding tools, Compose quickstart |
| [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md) | local setup, tests, CI, conventions |
| [`docs/PROVIDERS.md`](docs/PROVIDERS.md) | provider integration guide (mock + Anthropic + Gemini, adding a provider) |
| [`docs/GEMINI.md`](docs/GEMINI.md) | Google Gemini / AI Studio setup, key + model config, opt-in real tests, limits, rotation |
| [`docs/MULTI_AGENT_ACCEPTANCE.md`](docs/MULTI_AGENT_ACCEPTANCE.md) | Mission 7 acceptance matrix: requirements mapped to code and tests, with live-provider and process-level status |
| [`docs/MISSION1_INTEGRATION_GAP.md`](docs/MISSION1_INTEGRATION_GAP.md) | Mission 1 audit, integration gaps, implementation boundaries and verification status |
| [`docs/MISSION2_APPROVAL_GATE_AUDIT.md`](docs/MISSION2_APPROVAL_GATE_AUDIT.md) | Mission 2 approval-gate audit, unified lifecycle invariants and acceptance matrix |
| [`docs/MISSION6_ACCEPTANCE_MATRIX.md`](docs/MISSION6_ACCEPTANCE_MATRIX.md) | Mission 6 matrix: observability, reporting and documentation, each requirement mapped to code, route, test and status |
| [`docs/DISTRIBUTED_TRANSPORT.md`](docs/DISTRIBUTED_TRANSPORT.md) | durable fenced transport, node bindings, and mission delivery to nodes on one host (local adapter; HTTP node surface, remote storage, and production brokers not built) |
| [`docs/ROUTING.md`](docs/ROUTING.md) | model routing guide (selection, capabilities, fallback, explanations) |
| [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) | configuration reference (all environment variables) |
| [`docs/REQUEST_LIFECYCLE.md`](docs/REQUEST_LIFECYCLE.md) | end-to-end request lifecycle for model tasks |
| [`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md) | common problems and how to diagnose them |
| [`docs/MANAGEMENT_CORE_AUDIT.md`](docs/MANAGEMENT_CORE_AUDIT.md) | Phase 3 baseline audit of the management cores |
| [`docs/MANAGEMENT_CORE_ROADMAP.md`](docs/MANAGEMENT_CORE_ROADMAP.md) | Phase 3 increments, designs and status |
| [`docs/REPOSITORY_INVESTIGATION.md`](docs/REPOSITORY_INVESTIGATION.md) | baseline investigation: architecture, findings and evidence |
| [`docs/TECHNICAL_RESEARCH.md`](docs/TECHNICAL_RESEARCH.md) | technical research behind the remediation decisions |
| [`docs/REMEDIATION_PLAN.md`](docs/REMEDIATION_PLAN.md) | remediation plan, executed changes and verification |
| [`docs/PLANNING_ENGINE.md`](docs/PLANNING_ENGINE.md) | multi-step planning engine: verified DAG plans, deterministic verifier, bounded repair, gates, API; `execution_mode = "mission"` runs a plan as one durable mission (implemented, HTTP-integrated, process-tested; see the limitations in [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md)) |
| [`docs/MULTI_AGENT_ARCHITECTURE.md`](docs/MULTI_AGENT_ARCHITECTURE.md) | multi-agent coordination: lifecycle, selection, capacity, failure rules, verification, limits and known gaps |
| [`docs/ARTIFACTS_AND_SHARED_MEMORY.md`](docs/ARTIFACTS_AND_SHARED_MEMORY.md) | namespaced shared memory and the artifact store: storage contracts, access model, lifecycle, migration 13, acceptance matrix and limits |
| [`docs/RECOVERY.md`](docs/RECOVERY.md) | mission checkpoints (schema v2), crash recovery, idempotency keys, uncertain-outcome reconciliation, recovery history, and the test split (process-level vs simulated) |
| [`docs/RECOVERY_OPERATIONS.md`](docs/RECOVERY_OPERATIONS.md) | operator runbook: reconciling uncertain steps, resuming, investigating refusals, stale budget reservations, retention |
| [`docs/MISSION_WORKERS.md`](docs/MISSION_WORKERS.md) | external-worker missions over HTTP: assignments, clarifications, handoffs, approvals, lifecycle diagrams, failure semantics, limitations |
| [`docs/MULTI_AGENT_RUNTIME.md`](docs/MULTI_AGENT_RUNTIME.md) | how the supervisor is wired to AgentService, TaskService, SequentialRuntime, planning, and the API |
| [`docs/BUDGET_ACCOUNTING.md`](docs/BUDGET_ACCOUNTING.md) | scoped token and cost accounting: exact decimal cost, versioned pricing, separate input and output limits, reserve/commit/release/reconcile, usage-source labelling, Supervisor budget gate |
| [`docs/MULTI_AGENT_DECISIONS.md`](docs/MULTI_AGENT_DECISIONS.md) | evidence validation, correlated voting, conflicts, research rounds, and verdicts for coordinated missions (library-level) |
| [`docs/MULTI_AGENT_RESEARCH.md`](docs/MULTI_AGENT_RESEARCH.md) | research sources, selected and rejected patterns, and their implications for Agent Core |
| [`docs/REASONING_RESEARCH.md`](docs/REASONING_RESEARCH.md) | research synthesis, architecture decision, implementation boundaries and verification limitations |
| [`docs/ADVANCED_ARCHITECTURE.md`](docs/ADVANCED_ARCHITECTURE.md) | integrated architecture map, reliability invariants, crash windows, and external-research traceability |

## Constraints honored

- Runtime is **stdlib-only** (Python 3.11+): SQLite via `sqlite3`, HTTP via
  `http.server`, provider HTTP via `urllib.request`. Dev tooling (pytest, ruff,
  mypy) is pinned in `requirements-dev.txt`; CI fails if `requirements.txt`
  gains a dependency.
- No secrets in source: tokens/operator keys/API keys (`ANTHROPIC`, `GEMINI`)
  come from environment variables only and are never logged or returned by the
  API. Model invocation metadata never stores prompt text or credentials.
- No silent model substitution: fallback happens only when explicitly
  configured; otherwise routing fails with a clear error.
- No shell execution, no host filesystem/network access from tools.
- No modifications to the `dev-environment` repository.

### Unified Architecture & Integration Documentation
- [Advanced Architecture](docs/ADVANCED_ARCHITECTURE.md)
- [Integration Status](docs/INTEGRATION_STATUS.md)
- [Mission 4 Final Report](docs/MISSION4_FINAL_REPORT.md)
- [Reasoning Engine](docs/REASONING_ENGINE.md)
- [Memory Architecture](docs/MEMORY_ARCHITECTURE.md)
- [Multi-Agent Architecture](docs/MULTI_AGENT_ARCHITECTURE.md)
- [Artifacts and Shared Memory](docs/ARTIFACTS_AND_SHARED_MEMORY.md)
- [Multi-Agent Decisions](docs/MULTI_AGENT_DECISIONS.md)
- [Budget Accounting](docs/BUDGET_ACCOUNTING.md)
- [Orchestration Architecture](docs/ORCHESTRATION_ARCHITECTURE.md)
- [Provider Runtime](docs/PROVIDER_RUNTIME.md)
- [Security Review](docs/SECURITY_REVIEW.md)
- [Performance Report](docs/PERFORMANCE_REPORT.md)
- [Test Verification Report](docs/TEST_VERIFICATION_REPORT.md)
- [Remaining Limitations](docs/REMAINING_LIMITATIONS.md)
- [Reasoning Execution Integration](docs/REASONING_EXECUTION.md)
- [Multi-Agent Runtime Integration](docs/MULTI_AGENT_RUNTIME.md)
- [Workflow Execution & Recovery](docs/WORKFLOW_EXECUTION.md)
- [Final Integration and Verification Report](docs/FINAL_INTEGRATION_AND_VERIFICATION_REPORT.md)
- [Priority 1 and 2 Porting and Integration Report](docs/PRIORITY_1_2_PORTING_AND_INTEGRATION_REPORT.md)

- [Final Priority 1 and 2 Completion Report](docs/FINAL_PRIORITY_1_2_COMPLETION_REPORT.md)
- [Distributed Node Transport Port Report](docs/DISTRIBUTED_NODE_TRANSPORT_PORT_REPORT.md)
- [Observability Export Port Report](docs/OBSERVABILITY_EXPORT_PORT_REPORT.md)
- [Reasoning Lifecycle Port Report](docs/REASONING_LIFECYCLE_PORT_REPORT.md)
