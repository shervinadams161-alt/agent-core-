# Known limitations and missing functionality

This is the honest list for the repository after **Phase 2 (model router & AI
provider integration), Phase 3 Increments 1–5, and deep-integration additions
(reasoning/goals, workflow engine, multi-agent supervisor, scoped agent
tokens, hybrid memory, persistent budget ledger, and the reasoning-planner
upgrade)**. The sections distinguish implemented behavior from deliberate
scope boundaries and remaining gaps; a deterministic heuristic is not described
as model intelligence or calibrated confidence.

## Implemented in Phase 2 (for contrast with the list below)

- `ModelProvider` protocol, `MockProvider` (deterministic offline), real
  `AnthropicProvider` (Messages API via stdlib HTTP + SSE), real
  `GeminiProvider` (Google AI Studio Gemini API via stdlib HTTP + SSE),
  `ProviderRegistry`
  with health/cooldown, `ModelRouter` (deterministic selection, capability
  matching, explicit fallback, bounded retries with backoff, normalized errors),
  `run_with_retries`.
- Context: persisted per-session transcript with dedupe/order, token budget,
  three truncation strategies (`drop_oldest`, `drop_oldest_user`, `error`),
  system prompt kept separate, secret redaction before content reaches a model.
- Runtime: model tasks (`{"prompt": ...}`) run end-to-end; every model tool
  call is a persisted proposal gated by the existing permission + approval
  system (exact-argument binding, single-use approvals, atomic transitions);
  invocation metadata persisted without prompt text or credentials; structured
  events/logs for routing, requests, failures, retries, context, proposals.
- API: `/v1/providers`, `/v1/models`, `/v1/models/route` (dry-run),
  `/v1/sessions/{id}/messages`, `PUT /v1/agents/{id}/model-config`; config and
  health additions.
- Docs: PROVIDERS, ROUTING, CONFIGURATION, REQUEST_LIFECYCLE, TROUBLESHOOTING
  plus revisions to README/ARCHITECTURE/SECURITY/LIMITATIONS/DEVELOPMENT/API/
  LIFECYCLE.

## Implemented in Phase 3 Increment 1 (task orchestration)

- Task priority, `not_before` scheduling, cross-agent task dependencies,
  per-task timeout, bounded retries with exponential backoff
  (`retry_scheduled`), attempt history, queue view and in-process worker,
  crash recovery of interrupted executions.
- Tool plans with step ids, step dependencies, `$from` argument references
  and persisted step checkpoints; resume and retry continue from the
  checkpoint and never re-run a completed step.
- Tool timeouts (`ToolSpec.timeout_seconds`, registry default, task deadline).
- See `docs/MANAGEMENT_CORE_ROADMAP.md` for the remaining increments
  (tool/permission hardening, observability/API hardening, agent lifecycle
  completion).

## Implemented in Phase 3 Increment 2 (memory and session expiry)

- Durable memory records (`agent` / `session` / `shared` scope) with keyed
  conflict policies, optimistic concurrency, per-record expiry and a
  per-agent retention cap; explicit permissions; lexical (BM25) retrieval
  combined with importance, confidence and recency.
- `memory.remember` / `memory.recall` tools behind the normal grant gate; a
  budgeted, delimited memory section in model tasks; `/v1/memories` endpoints.
- Session deadlines (`expires_at`, `last_activity_at`) with lazy expiry, a
  worker sweep and an operator endpoint; expired sessions refuse new tasks.
- See [`MEMORY.md`](MEMORY.md).

## Implemented in Phase 3 Increment 3 (tool and permission hardening)

- Risk levels on tools (`low` / `medium` / `high` / `critical`); an operator
  approval is required for `sensitive` tools **or** risk `high`/`critical`,
  and the level is recorded on the approval.
- Registry enable state: a disabled tool cannot execute and cannot be newly
  granted, is not advertised to a model, and is reported as disabled by
  `GET /v1/tools` and `PATCH /v1/tools/{name}` (operator).
- Output validation: a successful tool result is checked against the declared
  `output_schema` (`invalid_output` on a mismatch).
- `ExtensionManifest` / `ToolExtension` / `ExtensionHost`: explicit allowlist,
  declared capabilities, namespaced tool names, every extension tool forced
  sensitive with risk at least `high`, audited activation. No extension is
  shipped.
- `GET /v1/audit` (operator): category filter and cursor over the append-only
  event log.
- Tool timeouts were already delivered in Increment 1.

## Implemented in Phase 3 Increment 4 (observability, API hardening, configuration)

- In-process metrics (counters, gauges, histograms) with Prometheus text
  exposition, plus persisted statistics aggregated from the database at scrape
  time; `GET /v1/metrics`, `GET /v1/metrics/prometheus`.
- `GET /v1/diagnostics`: status, version, schema version, uptime, storage,
  entity counts, stuck tasks, provider health, tool registry, recent errors and
  the public configuration (without `db_path`).
- `limit` / `offset` paging with a stable total order and a common envelope on
  every list endpoint; newest-window paging for session messages and traces;
  the audit endpoint keeps its cursor.
- `X-Request-Id` accepted or generated, validated, echoed on every response,
  attached to logs and used as the trace id; `X-Trace-Id` still overrides it.
- Optional in-memory fixed-window rate limiter per client
  (`AGENT_CORE_API_RATE_LIMIT_PER_MINUTE`, off by default) with `429`,
  `Retry-After` and `X-RateLimit-*`.
- `GET /v1/openapi.json` generated from the declarative route table; a
  contract test asserts the router and the table are identical.
- Environment profiles (`AGENT_CORE_ENV`): `production` requires an API token
  and an operator key, refuses `DEBUG` logging and never registers the implicit
  mock provider.
- Provider key format validation at startup with an explicit opt-out for
  proxies.
- Centralized log redaction by field name **and** by credential-shaped value,
  shared by the logger, the model context builder and diagnostics.
- Agent status writes and configuration writes no longer clobber each other
  (compare-and-set status, column-scoped configuration).

## Implemented in Phase 3 Increment 5 (agent lifecycle and coordination)

- `GET /v1/agents/{id}/health` (status, task counts, stuck tasks, recent
  failures, activity, sessions, memory, granted/enabled/disabled tools,
  pending approvals) and `GET /v1/agents/{id}/lifecycle` (the lifecycle event
  stream).
- `POST /v1/agents/{id}/initialize` (validates grants, `registered → ready`)
  and operator-only, idempotent `POST /v1/agents/{id}/shutdown` (cancels the
  agent's non-terminal tasks with their approvals, then suspends or archives).
- Per-agent concurrency limit enforced inside the atomic claim
  (`AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS`, default 1) — `409 agent_busy` for
  a claim that loses — and a worker thread pool
  (`AGENT_CORE_WORKER_CONCURRENCY`) so different agents run concurrently.
- Queue view with blocked reasons (`agent_busy` among them), paged per list.
- Orphaned agents (`busy` with no running task) are released during recovery.
- Audit category `agent_lifecycle` for initialization, shutdown, degraded and
  failed transitions.

## Deliberately out of scope (not implemented)

- **Autonomous multi-agent orchestration** — delegation is explicit and
  bounded: `SupervisorAgent` (`POST /v1/supervisor/coordinate`, operator key)
  runs a declared, dependency-ordered step graph on capacity-reserved healthy
  capable agents through their own session and canonical task, with a depth
  limit, deadlines, output contracts, and failover only where it cannot repeat
  an external effect; `AgentMessageBus` is route-authorized, idempotent, and
  audited. Missions are durable: each coordination is checkpointed and can be
  resumed through the mission lifecycle. A non-idempotent step that was in flight
  across a restart is recorded as `unknown_outcome` and is not re-run. Supervisor
  budgets cap dispatches and attempts. Approval gates, clarification and handoff,
  shared memory, artifacts, evidence, consensus, and independent review are
  available on their respective library, HTTP, durable-mission, and DAG-review
  paths. The `/v1/supervisor/coordinate` route now accepts explicit
  `requires_approval` steps and resumes them by repeating the same
  `coordination_id`; its approval gate uses the durable coordination context.
  Mission-step clarification and handoff use `POST /v1/missions/{id}/steps/{step}/clarifications`
  and `.../handoffs`, while canonical task approvals use `/v1/approvals*`. Review-enabled
  DAG plans resume through `MissionService` and use those task approvals for generated
  work. See
  [`MULTI_AGENT_ARCHITECTURE.md`](MULTI_AGENT_ARCHITECTURE.md) for the path-specific
  boundaries. Agents do not share private state or plan jointly.
- **Autonomous planning loops** — a model task calls the model **once**. Tool
  results are recorded in the transcript for a *subsequent* task in the same
  session, but are **not** fed back to the model within the same task. The
  reasoning engine's `GoalRunner` provides a bounded
  plan → execute → evaluate → replan loop (`max_plan_revisions`,
  `max_evaluation_rounds`) driven by explicit strategies; there is no
  self-directed multi-turn model tool loop.

## Reasoning and planning limitations (PR #7)

  delegates declared steps to healthy capable agents through their own session
  and canonical task, with a depth limit, result verification and failover;
  `AgentMessageBus` is route-authorized and audited. Agents do not share
  private state or plan jointly.
- **Autonomous tool-feedback loops** — a normal model task calls the model
  **once**. Tool results are recorded in the transcript for a *subsequent*
  task in the same session, but are **not** fed back to the model within the
  same task. The reasoning `GoalRunner` provides a bounded plan → execute →
  evaluate → revise cycle (`max_plan_revisions`, `max_evaluation_rounds`);
  model-backed planning receives structured outcomes during revisions, but
  there is no self-directed per-tool model/tool/model loop with durable turn
  state and approval-resume semantics.
- **Intent classification is a heuristic** — `GoalSpec.assessment` uses
  deterministic lexical rules for coarse intent, complexity, tool, and
  delegation signals. It does not infer semantic intent reliably, estimate
  calibrated probabilities, identify every missing requirement, choose an
  execution strategy, or authorize a tool. Simple requests are not
  automatically routed differently based on this label.
- **Model-backed reasoning is plan generation, not a general reasoning oracle**
  — `ModelBackedPlanningStrategy` can propose up to three structured task-plan
  alternatives and receives bounded evidence on revision. It does not generate
  independent verified facts, compare specialist agents, or prove final
  correctness. Candidate plans are checked by deterministic graph/resource/
  prerequisite/deadline policies before selection and still require host-side
  tool mapping and the canonical permission/approval gates.
- **Confidence values are heuristic** — `ConfidenceTracker`, `DecisionEngine`
  and `SelfEvaluator` emit completion ratios, ranking margins or criterion
  coverage. They are not statistically calibrated and must not be treated as
  correctness probabilities or authorization signals. No calibration dataset
  or held-out calibration evaluation is included.
- **Real side-effect tools / external integrations** — built-ins remain safe
  mock tools (`echo`, `time.now`, `math.evaluate`, `text.summarize`, plus the
  sensitive simulation `mock.publish_report`). No shell, browser, terminal,
  filesystem, network or arbitrary code execution tool exists; no real
  external publication/notification integration exists. The extension host is
  the admission path for such tools, not an implementation of any of them.
- **Semantic memory** — the default hybrid retriever combines BM25 with a
  deterministic local feature-hashing embedding (word unigrams and character
  trigrams). It is not a pretrained or neural semantic model and does not
  reliably identify synonyms or support cross-lingual matching. There is no
  vector store or hosted embedding service. `AGENT_CORE_EMBEDDING_PROVIDER=none`
  selects BM25-only retrieval and disables embedding-based duplicate
  consolidation. Automatic summarisation and a knowledge base are not
  implemented.
- **Real external side effects via models** — a model can propose only tools
  the agent already has granted, and only the safe mock tools exist today, so
  model output cannot cause real side effects in this phase.
- **dev-environment integration** — the repository was audited read-only; no
  client or adapter is implemented and this repository makes no dev-environment
  calls.
- **Production deployment automation / multi-host worker pools** — the in-process
  worker is still the default. A local SQLite transport can deliver mission steps to worker
  nodes on one host (`AGENT_CORE_DISTRIBUTED_DISPATCH_ENABLED`). There is no HTTP node surface,
  no remote artifact store, and no production broker or shared database. See
  [DISTRIBUTED_TRANSPORT.md](DISTRIBUTED_TRANSPORT.md).

## Mission-backed plan limitations (Mission 1)

Scope: the all-delegated `execution_mode = "mission"` bridge. Review-enabled DAG plans use
the separate adapter described below; ordinary `sequential` and non-review `dag` plans remain
outside this mission-mode section.

1. **Opt-in and all-delegated only.** A mission plan must delegate every step. A mixed
   plan (some steps delegated, some not) is refused, not split. Use `dag` for mixed
   plans.
2. **No mid-plan replan.** Dynamic replanning refuses mission plans. `revise` is refused
   while a plan is `executing`, and a finished plan is terminal.
3. **Token and cost budgets are not enforced on the mission path.** Only the plan's time
   limit maps to the mission deadline. `max_tokens` and `max_cost_usd` are stored but
   not charged against mission execution.
4. **At-least-once, not exactly-once.** A step can be dispatched more than once after a
   crash or lease expiry. The mission marks a non-idempotent expired assignment as an
   uncertain outcome for reconciliation, and it does not re-run it. Exactly-once
   external effects require a worker-side idempotency key that the external system
   enforces. The platform does not provide one.
5. **Crash window in the link write.** The check, mission creation, and link insert
   share one database transaction, so concurrent starts create one mission. A crash
   that interrupts the transaction rolls all three back together, so no orphan is left
   behind.
6. **Approval expiry is lazy, not a background sweeper.** Approvals use the existing
   `approval_ttl_seconds`; pending and approved rows expire on read/evaluation, and an
   expired approval is denied. Mission-path approved expiry before dispatch and expired
   consumed-release refusal are covered by focused tests; operators can invoke the
   explicit expiry route.
7. **The mirror is a read model.** Plan status is rebuilt from the mission on each change.
   A plan read between a mission write and its observer call can briefly show the older
   status. Reads after the change are consistent.
8. **Worker identity.** A worker is an agent that holds the tool grant and capability
   the verifier checks, and it reports results with a scoped `mission:work` token issued
   by the server. The process test uses that path. Worker identity is only as strong as
   the operator's token issuance; the platform does not verify the worker's host.
9. **Intermittent decision/DAG test failure, not root-caused.** An earlier full-suite run
   produced an intermittent decision-integration failure, and an import-order probe also
   failed once with duplicate specialist ids and missing reviewers. Repeated focused runs
   and fresh-container probes have not reproduced it; shared selector/capacity state is a
   hypothesis, not a confirmed cause. This remains an open verification limitation rather
   than a claim that the failure was fixed.

Test evidence: unit tests in `tests/unit/test_mission_plan_bridge.py` (11), and
process-level tests in `tests/integration/test_mission_plan_process.py` (3), which
SIGKILL a real server, restart it on the same database, and verify the mission and link
survive, that a worker result is accepted after the restart, and that two processes
executing one plan create one mission. These are process-tested, not simulated.

### Review-enabled DAG plans

The `execution_mode = "mission"` restrictions above do not describe the separate DAG review
adapter. Its boundaries are:

1. **Original-step replay.** Original DAG tasks are checkpointed and preloaded into the review
   mission, so normal resume does not execute them again. This is not a blanket proof of
   exactly-once external side effects after a crash; canonical task identity, idempotency, and
   the worker's side-effect semantics still apply.
2. **Restart evidence.** `test_dag_review.py` rebuilds a container on the same SQLite database
   and verifies explicit and scheduler-driven resume. It is not a SIGKILL test of this specific
   adapter. The all-delegated mission bridge has separate real-process SIGKILL coverage.
3. **Budgets and failures.** DAG original and generated tasks use the DAG executor's `PlanBudget`
   and deadline checks. A terminal global-ledger exhaustion is propagated as
   `budget_exhausted`; it is not hidden as a no-quorum decision. The mission-mode limitation
   that only maps time does not apply to this adapter.
4. **Independent specialists.** Capability-only steps may share a worker. Use distinct
   capabilities or explicit `agent_id` targets when independent specialist votes are required;
   repeated outcomes from one agent are collapsed by the decision layer.
5. **Review constraints.** Research on a DAG plan requires `review_policy`; only idempotent
   original steps may be revised. Cancellation and deadline cleanup are tested, but approval
   expiry for this specific adapter is not a separate end-to-end case.

## Provider and routing limitations

- **Three providers** — `mock`, `anthropic` and `gemini`. Other vendors are
  not implemented; adding one follows `docs/PROVIDERS.md` with no router
  changes.
- **Gemini uses the `generateContent` API surface only** — the newer
  Interactions API, Live API, embeddings, speech and image endpoints are not
  implemented. Thought signatures are not round-tripped, so multi-turn
  function-calling continuations that require signature validation are out of
  scope (single-shot generation and proposals work). The built-in model
  catalogue is a snapshot verified 2026-12-14 and can drift; override it with
  `AGENT_CORE_GEMINI_MODELS`.
- **Anthropic is spoken directly over HTTP (stdlib), not via an SDK** — no
  SDK dependency; beta features, prompt caching and tool-use streaming
  subtleties beyond the implemented SSE handling are not covered.
- **Streaming falls back only before the first chunk** — `ModelRouter.stream()`
  starts with the first compatible candidate and moves to the next one only
  when the attempt fails **before** any output with a fallback-eligible error
  (`allow_stream_fallback`, on by default; `RoutedStream.attempts` and
  `RoutedStream.decision.source = "fallback"` show it). A failure after
  partial output raises `provider_stream_interrupted` and is never rerouted,
  so output cannot be duplicated.
- **No cost-based optimization** — cost metadata (when a model declares
  pricing) is recorded per invocation and feeds the budget ledger, but the
  router does not choose models by cost and makes no cost-optimization
  claim. The dollar ceiling (`AGENT_CORE_BUDGET_MAX_COST_USD`) is advisory
  for models without pricing unless `AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING=true`.
- **No streaming model-task resumption mid-stream** — a streamed response is
  assembled in memory and normalized to a single `ModelResponse` before
  persistence.
- **Retries are per provider call, plus task-level retries** — the router's
  bounded retries are per call; a model task that fails with a retryable
  provider error is retried only when the task sets `max_attempts > 1`.
- **Provider health is in-memory** — failure counters and cooldowns reset on
  restart (no persistence of health state).
- **Timeouts** — a task deadline and per-tool timeouts exist. A timed-out
  call is contained (late result discarded), not killed, and an approval
  wait does not count against the deadline.

## Context limitations

- **Token counting is an estimate** — `ceil(chars/4)` plus framing, not a
  real tokenizer; budgets are approximate and provider-side token limits are
  the final authority (an over-estimate fails safe; an under-estimate surfaces
  as a provider `invalid_request`/context error).
- **Secret redaction is best-effort** — matches known env secret values by
  name pattern and credential-shaped strings; an unusual secret name/format in
  prompt text could still be sent to the provider. Do not put secrets in
  prompts.
- **No summarization truncation** — strategies are drop-oldest,
  drop-oldest-user, or error; there is no summarization/compression.
- **No per-session memory beyond the transcript**; transcript content is
  bounded (32000 chars per message, history limit 500 messages by default).
- **Tool results are not fed back to the model in the same task** (see scope).

## Proposal / approval limitations

- **One pending approval per task at a time** — proposals are gated in order;
  each sensitive proposal requires its own approve/resume cycle.
- **No autonomous loop means proposals are only produced by the single model
  response per task** (plus whatever remains after a resume).
- **Approval argument matching is structural equality**, not canonical
  serialization (see Phase 1 notes below).
- **Proposal cap** — at most `MAX_PROPOSALS_PER_TASK = 10` proposals are
  persisted per model response; excess proposals are dropped (not executed).

## Phase 1 runtime limitations (unchanged)

- **Single-process, single shared connection** — SQLite WAL with one
  connection behind a lock; duplicate-execution prevention uses a conditional
  `UPDATE`, safe across threads sharing a database, not designed for a fleet.
- **Synchronous execution** — `POST /v1/tasks/{id}/execute` runs the task
  inline in the calling thread. The worker can run several tasks at once on a
  thread pool (`AGENT_CORE_WORKER_CONCURRENCY`), but everything shares one
  process, one SQLite connection and one tool registry.
- **Crash recovery assumes a single executor** — a dedicated worker recovers
  orphaned `running` tasks on start; the worker embedded next to the API does
  not, and the operator-triggered recovery cannot tell an orphan from a task
  executing elsewhere.
- **Terminal tasks cannot be re-run** — `POST /v1/tasks/{id}/retry` only
  releases a `retry_scheduled` task.
- **Per-agent concurrency is a limit, not a queue discipline** — an agent runs
  at most `AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS` tasks (default 1, enforced in
  the claim). Raising it lets one agent's tasks run at the same time; there is
  no fairness, no priority inheritance and no per-agent worker.
- **Cancellation is cooperative, not preemptive** — a running tool call runs
  to completion and is recorded; only subsequent steps are skipped. No
  interrupt/rollback of an in-flight tool (tolerable: tools are safe
  in-process mocks).
- **In-memory tracing** — bounded deque, lost on restart; no exporter.
- **Offset paging is not a snapshot** — every list endpoint pages with
  `limit` / `offset` over a stable total order, but rows inserted before the
  offset shift the page. Use the audit `cursor` when new events keep arriving.

## API and security limitations

- **Static bearer token plus optional scoped agent tokens** — with
  `AGENT_CORE_TOKEN_SIGNING_SECRET` (or an ephemeral per-process key outside
  `production`) `TokenAuthority` issues HMAC-SHA256 per-agent tokens with
  explicit scopes (`POST /v1/tokens`, operator key); `AuthorizationPolicy`
  maps every non-public route to a required scope and enforces resource
  ownership for agent tokens. There is still no per-user identity and no
  OAuth/OIDC; in `production` without the signing secret, scoped tokens are
  disabled.
- **Operator actions disabled unless `AGENT_CORE_OPERATOR_KEY` is set**.
- **Rate limiting is optional, in-memory and per process** (off by default,
  keyed by socket address, not shared between replicas); **no TLS, no CORS**
  configuration.
- **Plaintext SQLite** (no encryption at rest).
- **Lazy approval expiry** only; enforced on every read/decide/cancel/evaluate.
- **Model output is untrusted and not content-moderated** — no safety filter;
  confinement is via the permission/approval gate only.
- **External model APIs receive prompt/transcript context** — configuring a
  real provider is an explicit data-egress decision; the mock provider stays
  in-process.
- **No API key rotation/secrets manager** — credentials via environment/secrets
  only.
- **Request ids are not propagated to providers or tools** — `X-Request-Id`
  identifies a request inside this process (logs, events, response header); a
  model invocation has its own `request_id`, and nothing is forwarded to an
  upstream service.
- **Tool enable state is process-local** — a disabled tool is enabled again
  after a restart; use the extension allowlist for a durable decision.
- **The audit view does not redact payloads** — it filters and pages the event
  log as emitted (tool arguments, approval arguments and memory content can
  appear), which is why it is operator-only.
- **The extension host is not a sandbox** — it decides whether an extension
  may be activated and forces the approval gate; admitted code runs in the
  API/runtime process.

## Schema / validation limits

- Tool input **and output** validation supports a **subset** of JSON Schema
  (`type` — a single type or a list such as `["string", "null"]` —
  `properties`, `required`, `additionalProperties`, `enum`, string/number
  bounds, `items`, `maxItems`, `maxProperties`). Not supported: `oneOf`/`anyOf`/
  `allOf`, `pattern`/format, `$ref`, nested `required` beyond the subset.
  Output validation applies only when a tool declares an `output_schema`.
- Tool-plan tasks: one tool or up to 20 steps; no conditional/branching plan.
  Step dependencies may only point at earlier steps. A step may reference the
  output of an earlier step with a single `{"$from": ..., "path": ...}`
  object; the whole argument value is the reference (no interpolation, no
  arithmetic). A step may declare deterministic `expect` gates over its own
  output (see [`PLANNING_ENGINE.md`](PLANNING_ENGINE.md)); a violated gate fails
  the task deterministically with `expectation_failed` and is never retried.
- Multi-step plans (`agent_core/planning/`, migrations v8–v10): at most 20
  steps, 20 dependencies per step, 20 gate conditions per step, 2 revisions
  (`MAX_PLAN_REVISIONS`) and 2 repair attempts (`MAX_REPAIR_ATTEMPTS`) by
  default; concurrency, replanning iterations, attempts, token/cost and
  wall-clock bounds are configurable.  `sequential` plans run in declaration
  order through one canonical task; `dag` plans execute topologically in
  bounded parallel batches.  Planning and execution are synchronous per
  request — there is no background planner queue.  Automatic replanning is
  DAG-only and opt-in; a failed gate on a sequential plan requires an explicit
  `revise`.
- Model-task input: `prompt` (<= 32000 chars), optional `provider`, `model`,
  `max_output_tokens` (1..32000); unknown keys ignored.
- Schema migrations are append-only (v1 Phase 1, v2 Phase 2, v3 Phase 3
  Increment 1, v4 Phase 3 Increment 2, v5 Phase 3 Increment 3, v6
  `deep_integration_persistence` for `tool_idempotency`, `workflows` and
  `goals`, v7 `persistent_provider_budget_ledger`, v8 `multi_step_plans` for
  `plans`, v9 `advanced_planning_state` for DAG/budget/step state, v10
  `plan_delegation_authority`); no down-migrations. Tasks
  created before v3 are backfilled with one attempt and `normal` priority;
  sessions created before v4 never expire; approvals created before v5
  backfill to risk `high`.
- **Migrations are atomic per version, not reversible** — each migration runs
  with its version row in one transaction, so a crash rolls it back and the
  next start retries; there are no down-migrations. Back up the database
  before upgrading.
- Memory records: content ≤ 8000 characters, `data` ≤ 16 KiB encoded, ≤ 20
  tags, key ≤ 128 characters, `ttl_seconds` ≤ 31 536 000, search limit ≤ 100.

## Testing scope

- Tests run fully offline against a temporary SQLite file and an ephemeral
  loopback port; provider HTTP is exercised with deterministic fake transports
  (no network, no real credentials in CI).
- One optional live Anthropic test exists and is **skipped** unless
  `AGENT_CORE_ANTHROPIC_API_KEY` and `AGENT_CORE_LIVE_PROVIDER_TESTS=1` are set.
- A separate opt-in real Gemini suite (`tests/integration/real_gemini/`,
  Group 2) is **skipped** unless `GEMINI_API_KEY` and
  `AGENT_CORE_REAL_GEMINI_TESTS=1` are both set; CI never runs it. Gemini
  provider unit tests with a fake HTTP transport (`test_gemini_provider.py`)
  run in the standard offline suite with no key.
- No load/performance test, no chaos/fault-injection beyond exploding
  tools/providers, no cross-platform test (CI runs on `ubuntu-latest` only; the
  unit suite is also exercised on Python 3.11 and 3.12), no coverage gate.

## Task orchestration limitations (Phase 3 Increment 1)

- **A single in-process worker** — dispatch order is priority, then schedule,
  then age, computed from the database; there are no leases, heartbeats or
  multi-process workers.
- **Retry is a blunt instrument** — a retry re-runs every unfinished step of
  the plan. There is no per-step retry policy, but each successful step is
  checkpointed and its result is cached under an idempotency key that binds
  the agent, task, step position, tool **and the resolved arguments**
  (`tool_idempotency` table, migration v6), so a repeated identical invocation
  reuses the cached result instead of running the tool again; an external
  effect started by a timed-out tool may still happen.
- **Backoff is not jittered** and retries are released only by the worker or
  by an explicit `POST /v1/tasks/{id}/retry`.
- **Dependencies are static** — they cannot be changed after creation, and a
  failed or cancelled dependency blocks the dependent task permanently.
- **No dead-letter queue** — after `max_attempts` the task is `failed` and
  stays in the task list.

## Memory and session expiry limitations (Phase 3 Increment 2)

- **Retrieval is lexical plus a local hash embedding** — by default
  (`AGENT_CORE_EMBEDDING_PROVIDER=deterministic_hash`) model-task recall
  combines BM25 with a deterministic local feature-hashing embedding (word
  unigrams and character trigrams); it is not a neural model and does not
  reliably match synonyms or cross-lingual terms. With
  `AGENT_CORE_EMBEDDING_PROVIDER=none` retrieval is BM25-only, and a record
  that shares no term with the prompt is not retrieved. BM25 is computed in
  Python over the candidate set on every search, and embedding fallback to
  lexical results is reported as `lexical_fallback`.
- **Injected memory is data, not a guarantee** — the section is delimited,
  labelled and redacted, but a model can still be influenced by instructions
  hidden in record content. Grant `memory.remember` only to trusted agents.
- **`shared` records are readable by every agent** and memory is stored in
  the unencrypted SQLite file: no secrets or personal data in records.
- **Retention eviction deletes** the lowest-value records of an agent above
  the cap; there is no archive, and `shared` records are never evicted
  automatically.
- **An expiry cannot be cleared with `update`** — delete and re-create the
  record, or write it again under its key.
- **Memory is outside `UnitOfWork`** — a memory write and a task write are
  separate transactions.
- **Session expiry is lazy** (on use, on the worker sweep, on the operator
  endpoint); there is no idle timeout, activity does not extend a deadline,
  and expiry does not cancel tasks that already exist for the session.
- **"Act as agent" is a bearer-token claim** — over HTTP the acting agent is
  the `agent_id` in the request, as for the rest of the API; the operator key
  is the only privilege split.

## Tool governance limitations (Phase 3 Increment 3)

- **Risk levels are declared, not inferred** — the level comes from the
  `ToolSpec` an operator or tool author wrote; nothing inspects a tool's code
  to verify it. An extension's declared level is only ever raised (to at
  least `high`), never trusted to be lower.
- **Enable state is process-local and per registry** — it is not persisted,
  not shared between processes, and lost on restart. Disabling a tool does not
  cancel tasks already running it or revoke grants made earlier.
- **Output validation checks shape, not truth** — a tool can return
  well-typed wrong data; the schema cannot tell. Validation runs after the
  tool has already run, so it contains the result, it does not prevent side
  effects.
- **Extensions run in-process** — the host enforces allowlist, capabilities,
  namespacing and the approval gate, but provides no isolation, resource
  limits or sandbox. An activated extension has the privileges of the
  API/runtime process.
- **Extension activation is programmatic** — there is no HTTP endpoint to
  list or activate extensions; an embedder calls
  `container.extensions.activate(...)` at startup.
- **Audit categories are fixed** — the nine categories are a constant
  mapping in `events/contracts.py`; adding one is a code change, and events
  that belong to no category are only visible through `GET /v1/events` or an
  unfiltered `GET /v1/audit`.
- **The audit cursor is the event id** — ids are monotonic per database, so a
  cursor stays valid across restarts, but it is not a snapshot: events
  inserted between two page requests appear on the later page.

## Observability and API hardening limitations (Phase 3 Increment 4)

- **In-process metrics reset on restart** — request counts, latencies,
  rate-limit rejections, worker cycle counters, the `agent_core_mission_*` and
  `agent_core_scheduler_events_total` series, and the legacy `multi_agent_*`
  series live in memory. The domain
  figures (`agent_core_tasks`, `agent_core_tool_executions_total`, …) are
  derived from the database at scrape time and therefore survive, but they are
  `GROUP BY` scans: there is no incremental counter and no cache, so scrape at
  a human pace.
- **No OpenTelemetry, no push, no log shipping** — logs go to stdout, metrics
  are pulled from two endpoints, and spans stay in a bounded in-memory deque.
- **Rate limiting is a guard rail** — per process, per socket address, lost on
  restart; forwarding headers are not trusted, so every client behind one
  proxy shares a window.
- **Redaction is best-effort** — it removes credential-shaped values and
  registered secrets from logs, diagnostics and model context, but a secret
  with an unusual shape placed in text can still pass.
- **The OpenAPI document is generated, not hand-written** — it describes
  paths, methods, auth and summaries; request and response schemas are not
  modelled in detail.
- **`production` is a startup profile, not a deployment** — it refuses insecure
  settings; it does not add TLS, a secrets manager, per-user identity or
  multi-tenancy.

## Agent lifecycle and coordination limitations (Phase 3 Increment 5)

- **Shutdown is cooperative** — a running tool call is not preempted; the task
  stops at the next step boundary. The response says which tasks were running.
- **The per-agent limit is global, not per agent** —
  `AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS` applies to every agent; there is no
  per-agent override, no fairness between agents and no priority inheritance
  for a blocked agent's queue.
- **Concurrency shares one process** — worker threads share the SQLite
  connection (serialized behind a lock), the tool registry and the provider
  clients. A tool that blocks a thread blocks that worker slot; there is no
  isolation between concurrent tasks.
- **Orphan recovery still assumes one executor** — an agent left `busy` is
  released by the same recovery that resets interrupted tasks, with the same
  caveat: it cannot tell an orphan from a task executing elsewhere.
- **Health is a snapshot** — `GET /v1/agents/{id}/health` computes counts on
  each call; it is not a history. Use the metrics endpoints for trends.
- **The lifecycle stream is the event log** — it returns only lifecycle
  events, paged by offset; it is not a separate journal.

## Operational

- Metrics endpoints exist (`GET /v1/metrics`, `GET /v1/metrics/prometheus`)
  and `GET /v1/diagnostics` summarises an instance, but there is no
  OpenTelemetry exporter, no alerting and no log shipping.
- No container image, systemd unit, or deployment manifests.

## Peer collaboration (Mission 4)

- **Client-chosen idempotency keys.** `message_id` is unique per sender, not globally. A refused
  attempt uses its `message_id`, so another sender cannot reuse that id. The server does not
  generate ids for peer messages.
- **No task state machine.** Conversations are open or closed. They have no per-task lifecycle
  (submitted, working, input-required, completed). Results travel as artifact references.
- **Pull model.** Recipients read their transcript. Nothing pushes to a remote agent. The
  `stored` status means "kept for the recipient", not "acknowledged by the recipient".
- **Duplicate detection is per store.** Dedupe relies on the `message_id` row in the database. It
  holds across restarts of one database file, but not across separate databases.
- **Reserved names.** Agent ids are not checked against `supervisor`. An agent whose id is
  `supervisor` would be treated as the supervisor by the bus. Reserve the name at registration
  before exposing untrusted registration.
- **Artifact content is returned as base64 in JSON.** It is bounded by the artifact size limit,
  so large artifacts need a streaming route, which does not exist.
- **Handoff grants are not atomic with the send.** The grant is made, then the message is sent,
  and the grant is revoked if the send fails. A crash between the two leaves a grant that expires
  within one hour or at the conversation deadline. It does not stay open.
- **Operator reads.** The operator reads any conversation and any artifact. That is by design,
  but the audit trail must be reviewed.
- **Not built:** agent-to-agent push, streaming transcripts, cross-host conversations, and
  multi-process load tests of the rate limit.

## Security hardening limitations (Mission 5)

- Token revocation is in-memory only and has no HTTP route. A revoked token is valid again after a restart
  until it expires. Suspending the agent is the effective revocation until a persisted denylist exists.
- Tool execution is in-process. It is not OS-level sandboxed.
- Shared memory records with scope `shared` are readable by every agent. Only the operator can create them.
- The static operator bearer may still register agents and change agent status. Only scoped agent tokens are refused.
