# Security model

This document states what the runtime (Phase 1 + Phase 2 model router/providers
+ the Phase 3 increments) **guarantees**, what it **does not**, and where trust
boundaries run.

## Trust boundaries

| Boundary | Inside | Outside |
|---|---|---|
| Operator / control plane | HTTP API caller holding the bearer token; caller holding the operator key for grants/approvals | anyone on the network |
| Agent | an agent definition (`allowed_tools`, budget) executing a task plan | other agents' grants; operator endpoints; host |
| Tool | pure in-process functions from the registry | shell, filesystem, network (none available) |
| Model | context built by the runtime (system prompt, redacted transcript, granted tool schemas) | prompt/response content is **untrusted model output**; it may propose tool calls but never executes them |
| Provider | HTTP client holding the API key (in-process) | external model API over TLS; credentials never leave the provider object |
| Memory | records the acting agent owns, plus `shared` records | other agents' records; `shared` writes (operator only); record content is untrusted data even when the writer is trusted |
| Persistence | SQLite file `var/agent_core.db` | — |

The API is a **trusted-operator** surface by default: it binds `127.0.0.1`
and requires a bearer token for every non-public route. A caller with the
bearer token can create agents, sessions and tasks; only a caller with the
**operator key** can change permissions or decide approvals.

## Guarantees

### Default-deny permissions

- A newly registered agent has `allowed_tools = ∅` unless the registrar
  explicitly grants tools.
- A tool is executable only if its name is in the agent's `allowed_tools`
  (checked on **every** step, not just at registration — a grant removed by
  the operator takes effect immediately for queued tasks).
- An approval can never substitute for a missing grant. An ungranted sensitive
  tool is denied outright (`permission_denied`), **not** parked for approval.
- Permission changes require the operator key. There is **no** API route, and
  no runtime path, by which an agent or a task can grant itself tools. The
  `AgentService.update_permissions` method is only called from the
  operator-gated route.
- Tool grants are validated against the registry; unknown tools are rejected
  (`tool_not_registered`) and so are disabled tools (`tool_disabled`). A grant
  made before a tool was disabled is kept, but the tool cannot execute while
  it is disabled.
- Calls are bounded by `max_tool_calls_per_task` (default 10, max 1000);
  exceeding it fails the task with `tool_budget_exceeded`.

### Sensitive tools and approvals

- Tools carry a `sensitive` flag and a `risk` level (`low`, `medium`, `high`,
  `critical`) in their `ToolSpec`. A granted tool cannot run until an operator
  explicitly approves a request scoped to that task, that tool and **the exact
  arguments** being executed when the tool is `sensitive` **or** its risk is
  `high`/`critical`. The risk level is copied onto the approval (and into the
  `approval.requested` event) when the request is made, so a decision can be
  audited in the context it was taken in. A risk level never widens access:
  it can only add the approval requirement.
- **Argument binding is enforced twice**: the runtime only looks up approvals
  whose stored arguments are structurally equal to the step's arguments, and
  the permission policy independently compares the approved arguments with the
  invocation arguments (`arguments_equal`: key order ignored, arrays ordered,
  scalars type-strict). An approval for one argument set can never authorize
  a call with a different, missing or extra argument; an unverifiable
  (`None`) argument set fails closed.
- Approvals are single-use and per invocation: the approval becomes `consumed`
  at the invocation/dispatch commit point, immediately before tool execution or
  durable assignment delivery. A consumed approval never authorizes another
  invocation and never blocks a new approval request — a second sensitive call
  (even with identical arguments) gets a fresh pending approval. Approved rows
  also expire, and operators can revoke them before consumption.
- A missing grant is always a flat denial. An approval cannot substitute for
  a grant, and an ungranted sensitive tool never parks for approval.
- Decisions are **atomic** (conditional `UPDATE … WHERE status = 'pending'`):
  of two concurrent decisions exactly one wins and the other gets a
  structured `409 conflict`. Terminal approvals (`rejected`, `cancelled`,
  `revoked`, `expired`, `consumed`) are immutable; an expired approval can never
  be approved.
- Approvals expire (default 900 s, `AGENT_CORE_APPROVAL_TTL_SECONDS`), are
  checked lazily on read/decide/cancel/evaluate, and cannot be decided twice.
- Only the operator key can decide; the bearer token alone gets `401`.
  When `AGENT_CORE_OPERATOR_KEY` is unset, grants and approvals are disabled
  entirely (`operator_key_not_configured`).

### Delegated and distributed dispatch authorization (Mission 2)

- Delegated approvals retain the legacy `delegate:<capability>` row name and
  legacy lookup arguments for compatibility. The canonical `binding` document is
  authoritative: it binds mission/coordination, step, resolved agent, actual
  tool, original payload, resolved arguments, and requester/session/task owner.
  An unbound legacy row can be read or decided, but cannot authorize an exact
  invocation. Approval request/decision/state events and assignment history carry the binding
  digest (and assignment approval id), never the consumption token.
- Assignment creation validates the binding identity and the immutable mission
  step definition before consuming an approval. A caller cannot downgrade a
  stored `requires_approval` flag or attach an approval for another recipient,
  tool, or payload. Replaying the same fenced assignment is a continuation, not
  a second consumption; handoff, a new recipient, or expired-assignment
  re-dispatch requires a fresh exact approval.
- Worker reads, reports, heartbeats, and distributed lease/heartbeat/complete/fail
  operations revalidate the current open assignment and its durable authorization.
  Distributed deliveries also match the persisted request id, agent, definition,
  payload, idempotency key, and lease state; corrupted, unbound, or superseded
  messages are closed without execution or assignment mutation. A superseded
  failure report closes only its delivery and returns `superseded`.
- Independent node processes can validate a consumed approval directly from the
  shared SQLite row without constructing an `ApprovalService`. Assignment creation
  still requires the full approval service. One-time consumption tokens are not
  exposed through the HTTP approval API and are cleared after assignment commit.
- Pending and approved state, gate contexts (migration 23), assignment bindings,
  and consumed state survive restart. The gate does not reconstruct its in-memory
  release-token map after restart; without the original secret, release fails
  closed and a fresh invocation approval is required.

### Tool execution

- Tools are registered in-process against a `ToolRegistry`; each has a JSON
  schema (subset) for inputs. Validation rejects unknown properties, wrong
  types (including `bool` passed where an integer is expected), out-of-range
  numbers, invalid enum values, and over-long strings; validated arguments are
  bounded (e.g. `maxProperties`, `maxItems`).
- There is **no shell execution and no host access** in Phase 1. Built-in
  tools are deterministic and side-effect free (the one "sensitive" tool is a
  simulation that performs no I/O).
- `math.evaluate` never uses `eval`/`exec`: it parses with `ast` and walks a
  fixed whitelist of numeric literals and arithmetic operators, rejecting
  names/calls/attributes/subscripts, bounding exponent/base/result magnitude,
  and treating division by zero as a structured error.
- Tool implementations cannot raise across the interface: unexpected
  exceptions become `internal_tool_error` and the exception message is not
  stored or returned.
- Every execution — including denials — is persisted (`tool_executions`) and
  emitted as an event (`tool.executed` / `tool.denied`).

### Tool governance, output validation and extensions (Phase 3)

- **Enable state.** A tool can be disabled by an operator
  (`PATCH /v1/tools/{name}`). A disabled tool stays discoverable but the
  registry refuses to execute it — the tool body never runs — and it cannot be
  granted to an agent. It is not advertised to a model, so a model cannot
  propose it; a proposal that names it anyway fails with `tool_disabled`. Every
  change emits `tool.enabled` / `tool.disabled` with the actor.
- **Output validation.** A successful result is validated against the tool's
  declared `output_schema` (the same JSON-Schema subset as inputs, unknown
  properties rejected). A result that does not match is turned into an
  `invalid_output` failure; the details carry the offending path, never the
  output itself. A tool cannot return one shape and declare another.
- **Extensions.** Third-party tools can only enter through `ExtensionHost`:
  the extension must be on the explicit allowlist
  (`AGENT_CORE_EXTENSION_ALLOWLIST`, empty by default), every capability it
  declares (`filesystem`, `network`, `browser`, `terminal`,
  `external_service`, `memory`) must be granted
  (`AGENT_CORE_EXTENSION_CAPABILITIES`, empty by default), and its tool names
  must be namespaced under the extension name, so it can never shadow a
  built-in tool. **Every extension tool is forced `sensitive` with a risk of
  at least `high`**, whatever it declares. Activation and deactivation are
  audited (`extension.activated` / `extension.deactivated`). No extension is
  shipped with this repository, and the host is an admission control, not a
  sandbox — see the gaps below.
- **Audit trail.** `GET /v1/audit` exposes the append-only event log by
  category (`permissions`, `approvals`, `tools`, `memory`, `sessions`,
  `agent_lifecycle`, `tasks`, `budget`, `planning`) with cursor paging. It
  requires the operator key because event payloads can contain tool
  arguments, approval arguments and memory content. Agent lifecycle changes —
  initialization, shutdown, degraded and failed transitions — are audited
  under `agent_lifecycle`; multi-step plan creation, revision, execution
  outcomes and cancellation are audited under `planning`.

### API and secrets

- Bearer tokens are compared with `hmac.compare_digest` (constant-time).
- If no token is configured the server **refuses** to bind a non-loopback
  address.
- Request bodies are size-capped (`AGENT_CORE_MAX_BODY_BYTES`, default
  256 KiB → `413`).
- Error responses never contain stack traces, file paths or credentials;
  unexpected exceptions are logged with `error_type` only and return
  `500 internal_error`.
- Tokens and the operator key are read from environment variables only. They
  are never written to source, logs, or API output (`GET /v1/config` reports
  only `*_configured` booleans). Redaction is centralized in
  `observability/redaction.py` and applied by the logger, the model context
  builder and the diagnostics endpoint: a field whose *name* looks like a
  credential is removed as a whole, and a *value* that looks like one
  (`sk-ant-…`, `AIza…`, `Bearer …`, a URL password, …) is replaced wherever it
  appears — as is every secret registered at startup (API token, operator key,
  provider keys).
- **Request identity is validated, never trusted.** `X-Request-Id` is accepted
  only when it matches `[A-Za-z0-9._:-]{1,128}`; anything else is refused with
  `400` and answered with a generated id (the rejected value is never echoed),
  so a caller cannot forge log lines or smuggle control characters into a
  header.
- **Rate limiting is optional and in-process.** With
  `AGENT_CORE_API_RATE_LIMIT_PER_MINUTE` set, the limiter runs before
  authentication and routing; a request over the limit is rejected with `429`
  without touching the database. Counters are per process and per socket
  address (forwarding headers are not trusted) — it is a guard rail, not a
  substitute for an edge limiter.
- **The `production` profile fails closed.** Startup refuses to proceed without
  an API token and an operator key, refuses `DEBUG` logging and never registers
  the implicit `mock` provider. The error names the variables, never a value.
- **Diagnostics expose no secrets and no file paths.** `GET /v1/diagnostics`
  returns the public configuration snapshot without `db_path`; recent errors
  are redacted like log records.
- CI includes a high-confidence secret-pattern scan, a check that runtime
  dependencies stay empty (stdlib-only), and checks that no `.env`, `var/`,
  database or key files are committed.

### Lifecycle integrity

- Invalid transitions raise `InvalidTransitionError` and mutate nothing;
  history is append-only and preserved across restarts.
- Terminal states cannot be re-entered: no re-running a `succeeded`/`failed`/
  `cancelled`/`timed_out` task.
- Duplicate execution is prevented by an atomic conditional claim in SQLite;
  a second worker gets `duplicate_execution`.
- An unexpected runtime exception fails the task with `runtime_error` and
  releases the agent from `busy`; a task cannot be left wedged in `running`
  by an exception in the executor.
- Suspended agents cannot open sessions or create tasks, and a task queued
  before suspension fails with `agent_unavailable` instead of executing.
- **An agent runs one task at a time by default.** The per-agent limit
  (`AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS`) is part of the same conditional
  UPDATE as the claim, so two threads or two processes sharing the database
  cannot both start a task for the same agent; the loser gets `409 agent_busy`
  and the task is left untouched. Raising the limit is an explicit operator
  decision.
- **A configuration write never clobbers a status change.** Tool grants, the
  budget, the system prompt and the model preference are written by a
  column-scoped update that does not touch `status`; status changes remain
  compare-and-set. A late configuration write cannot resurrect a suspended
  agent or overwrite a concurrent transition.
- **Initialization validates grants before an agent becomes ready.**
  `POST /v1/agents/{id}/initialize` refuses to activate an agent whose grants
  name an unknown or disabled tool; nothing changes when a check fails.
- **Shutdown is operator-only and idempotent.** `POST /v1/agents/{id}/shutdown`
  requires the operator key, cancels the agent's non-terminal tasks with their
  pending approvals, then suspends or archives it. A second call changes
  nothing. A running tool call is not preempted.
- Task lifecycle changes and cancellation are compare-and-set updates
  (`UPDATE tasks … WHERE id = ? AND status = ?`), so a concurrent cancel is
  never overwritten by the runtime's own terminal transition and vice versa;
  the loser receives a structured `409 conflict` (cancel) or reports the
  winning state (runtime). A cancellation is observed at the next step
  boundary; an already-running tool step is not interrupted (see below).

### Task orchestration controls (Phase 3)

- **Step references cannot smuggle calls.** A `{"$from": ...}` argument is
  resolved from a checkpointed output of a step the plan itself declared as a
  dependency, immediately before the permission gate. The gate, the approval
  request and the recorded execution all see the resolved value; an approval
  is therefore bound to what actually runs. A reference that cannot be
  resolved fails the task (`unresolved_reference`) — it is never executed as
  a literal.
- **Retries cannot widen permissions.** A retry re-uses only `succeeded` step
  checkpoints; every re-run step passes the permission/approval gate again.
  An approval is spent by the invocation even when the tool failed, so a retry
  of a sensitive step asks for a fresh approval. Permission denials,
  ungranted tools, rejected approvals and invalid plans are never retried.
- **Timeouts contain, they do not kill.** A call that outlives its deadline
  runs on a daemon thread whose late result is discarded. Timeouts are a
  liveness control, not a security boundary: the approval gate is.
- **Dependencies are explicit.** A task whose `depends_on` list contains a
  task that has not `succeeded` cannot be claimed (`409
  dependencies_unsatisfied`). A cancelled or failed dependency blocks the
  dependent task instead of being ignored.
- **Recovery is an operator action.** `POST /v1/tasks/recover` and worker
  start/stop require the operator key, and recovery requires an explicit
  `{"confirm": true}`. Recovery only resets unfinished steps of tasks that
  are `running`; it never touches terminal tasks or succeeded checkpoints.
- **Single executor assumption.** Crash recovery cannot distinguish an orphan
  from a task executing in another process. Running the worker and the API
  against the same database with recovery enabled can interrupt a live task;
  the documented setup is one executor per database.

### Memory controls (Phase 3)

- **Every access is an explicit decision** (`memory/permissions.py`): the
  owning agent reads and writes its own `agent` and `session` records (a
  `session` record only inside its session); `shared` records are readable by
  every agent and writable only by an operator; an operator may read, write
  and delete anything. A denial raises `permission_denied`, records
  `memory.access_denied` and changes nothing.
- **Search cannot leak.** The read rule is applied to every candidate before
  scoring, so a record an actor may not read is never ranked or returned —
  not even its score. Session-scoped records are invisible outside their
  session.
- **Memory tools are ordinary tools.** `memory.remember` / `memory.recall`
  require an explicit grant and pass the same permission/approval gate as any
  other tool. They act as the executing agent in the executing session and
  cannot write `shared` records or another agent's records.
- **Injected memory is data, not instruction.** Matching records are appended
  to the system instructions inside a `<stored_memory>` section that states
  they are reference data; the delimiter is neutralised inside record content,
  so a record cannot close the section and pose as the system. The section is
  redacted like any other prompt content, and a retrieval failure never fails
  the task.
- **Writes cannot silently clobber.** Updates are compare-and-set on
  `(version, status)`; a keyed write resolves a conflict only through an
  explicit policy (`supersede`, `keep_existing`, `merge`), and a superseded
  record is kept as history.
- **Events carry metadata only** — ids, scope, kind, key, version — never
  record content or structured data.
- **Expired sessions stop accepting work.** An expired session is closed and
  refuses new tasks; expiry never cancels work that already exists.

What memory does **not** guarantee: `shared` records are readable by every
agent, so they must not hold secrets or personal data; record content is
stored in the unencrypted SQLite file; and delimiting does not make a model
immune to instructions hidden in record content — grant `memory.remember`
only to agents whose input you trust. See [`MEMORY.md`](MEMORY.md).

### Model proposals and the security boundary (Phase 2)

- **A model-generated tool call is only a proposal, never an execution.**
  The model runtime persists every tool call returned by a provider as a
  `tool_proposal` and evaluates each one through the **same** Phase 1 gate:
  registry lookup → default-deny `check_tool_permission(agent, spec, task_id,
  arguments, approval)` → execute/deny/park. There is no code path that
  executes a provider's `tool_call_proposals` directly.
- **All Phase 1.1 guarantees apply unchanged** to proposals: an approval is
  only considered when its stored arguments structurally equal the proposal's
  arguments (`arguments_equal`, exact binding); approvals are single-use and
  consumed on execution; proposal status transitions are atomic CAS updates
  (terminal `executed`/`denied`/`rejected`/`cancelled` rows can never change
  again); task transitions remain CAS; a rejected/expired/cancelled approval
  is a hard denial that marks the proposal `rejected` and fails the task.
- **The model can never grant itself tools.** Tool definitions are advertised
  only for tools already granted to the agent, and even if the model names an
  ungranted or unknown tool, the proposal is denied (`permission_denied` /
  `tool_not_found`) and recorded as a failed `ToolExecution`. Only safe mock
  tools exist in this phase; no real side-effect tools.
- **No autonomous loop.** A model task calls the model once; proposals are
  processed sequentially in order under the permission/approval gate. A
  resumed task after approval does **not** re-call the model, so an approval
  decision cannot be used to elicit a second, different model action.
- **Sensitive proposals park, then execute exactly once.** A sensitive
  proposal without a matching approved approval transitions the task to
  `waiting_approval` and the proposal to `awaiting_approval` with the
  approval id; nothing executes until an operator approves and the task is
  resumed. Approving for one argument set never authorizes a different one; a
  changed argument set triggers a fresh approval request rather than
  execution.
- **Prompt content is untrusted and confined as data.** It is stored as a
  transcript message and passed to the provider as content; it is never
  interpreted as instructions by the runtime, and it is never logged by
  default or persisted into invocation metadata.

### Provider credentials and prompt secrecy (Phase 2)

- **A key that is present must be well formed.** Anthropic (`sk-ant-…`) and
  Gemini (`AIza…` / `AQ.…`) keys are format-checked at startup, so a typo or a
  wrong variable fails immediately instead of at the first model call. The
  error never contains the key. A proxy that issues its own credentials opts
  out explicitly with `AGENT_CORE_{ANTHROPIC,GEMINI}_SKIP_KEY_VALIDATION`. The
  check is about format only — a well-formed key can still be wrong.
- **Credentials only via environment/secrets.** Provider API keys are read
  from environment variables (or injected `ProviderConfig` objects) and live
  only inside the provider instance. `ProviderConfig.to_public_dict()` exposes
  only `api_key_configured`; `GET /v1/providers` returns public config +
  health only. Keys and authorization headers are never persisted, never
  logged, and never included in error payloads (`errors.py` normalizes
  provider errors without echoing headers/keys).
- **Invocation metadata is metadata only.** `model_invocations` stores
  provider/model ids, request id, request/response status, finish reason,
  usage, latency, attempts/retries, error classification, and the routing
  decision — **not** prompt text, response text, API keys or auth headers.
- **Prompt content is not logged by default.** `model.context_built`
  logs counts/token estimates only; routing logs carry provider/model/source/
  explanation and candidate reasons; no prompt text. Error messages are
  normalized and never include the credential or full upstream body with
  secrets.
- **Secret redaction before the model sees text.** `SecretRedactor` replaces
  known environment secret values (names matching
  `API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_KEY|OPERATOR_KEY`,
  length ≥ 6) and the configured API token/operator key, plus credential-
  shaped patterns (`sk-…`, `sk-ant-…`, `gh[pousr]_…`, `xox[baprs]-…`, `AKIA…`,
  `AIza…` / `AQ.…` Google keys, `Bearer …`) with `[redacted]` in message
  content, tool-call arguments and the system prompt. The Gemini provider's
  `GEMINI_API_KEY` is also passed explicitly as an extra secret by the
  composition root. This is a best-effort safety net, **not** a guarantee:
  secrets should never be placed in prompts; configuration is the supported
  channel for credentials.
- **System instructions stay separate from user messages.** The agent's
  `system_prompt` is attached as the provider's system field, never stored as
  a transcript message (`ConversationService` rejects the `system` role), so
  user/model messages cannot impersonate system instructions in the stored
  transcript.
- **Context limits fail closed.** Oversized context is truncated per a
  configured strategy or raises `ContextOverflowError` (task fails
  `context_overflow`); the runtime never sends a prompt larger than the
  budget and never silently widens it.
- **No silent model substitution.** Fallback occurs only for explicitly
  configured candidates and only on fallback-eligible errors; the served
  provider/model and fallback source are recorded in the invocation routing
  metadata and explanation. Invalid-request and stream-interruption errors
  are never silently retried or rerouted.
- **Bounded retries; no duplicated side effects.** Model generation is
  side-effect free/idempotent and may be retried with exponential backoff
  (`run_with_retries(..., idempotent=True)`); non-idempotent operations are
  never retried (`idempotent=False` runs exactly once). Streaming failures
  after partial output raise `provider_stream_interrupted` and are not
  retried, so partial output cannot be duplicated.
- **Provider outages / bad credentials fail safely.** Authentication,
  rate-limit, timeout, unavailable, invalid-response and invalid-request
  errors are normalized into the provider error taxonomy with classification
  and retry/fallback eligibility; a failing provider is recorded in health
  tracking and (after its failure threshold) put into cooldown so routing
  excludes it with an explicit reason.

### Configuration validation and secrets hygiene (Phase 2)

- `Settings.from_env` and `build_container` validate configuration and fail
  fast with `ConfigError` naming the offending variable; provider configs are
  validated (`ProviderConfig.validate` / `provider_configs_from_env`).
- No real credentials, example secrets, or local env files are committed;
  `.env.example` documents variable names and non-secret defaults only
  (credentials commented out as placeholders like `replace-with-...`). CI
  scans for committed secrets/env/db files and enforces an empty
  `requirements.txt` (stdlib-only runtime; the Anthropic and Gemini
  providers use `urllib` rather than an SDK dependency).

## Explicit non-goals and known gaps (honest list)

- **Single shared bearer token** — there is no per-agent identity or token
  scoping in Phase 1. An attacker holding the bearer token can act as any
  agent on the API; the operator key is the only privilege split.
- **Migrations are atomic per version** — `apply_migrations` runs each
  migration (its DDL statements and its `schema_migrations` row) inside one
  `BEGIN IMMEDIATE` transaction, so a crash rolls the whole version back and
  the next start retries it (pinned by
  `test_migration_failure_rolls_back_ddl_and_retry_succeeds`). There are no
  down-migrations; back up the database before upgrading anyway.
- **The non-loopback bind rule lives in `create_server`** — `ApiServer(container)`
  itself does not re-check it, so an embedder that constructs the server
  directly could bind a non-loopback address without a token. Use
  `create_server(container)` (the CLI does).
- **No sandboxing of tool code** — tools run in the API/runtime process with
  its privileges. Built-in tools are safe by construction; the extension host
  decides *whether* an extension may be activated and forces the approval
  gate, but it does not isolate the code it admits. Any future tool that
  touches the host, filesystem or network must bring its own isolation
  (e.g. the dev-environment sandbox) and review.
- **Tool enable state is process-local** — a disabled tool is remembered in
  memory only and is enabled again after a restart. Use the allowlist
  configuration (`AGENT_CORE_EXTENSION_ALLOWLIST`) for a durable decision.
- **Audit payloads are stored as emitted** — the audit view filters and pages
  events, it does not redact them; treat the operator key as the boundary.
- **SQLite file is unencrypted** — anyone who can read `var/agent_core.db`
  sees all state. Filesystem permissions are the protection.
- **Lazy expiry** — pending and approved approvals are enforced when read or
  evaluated; no background approval sweeper runs. Operators can invoke the
  expiry endpoint explicitly. Memory records and sessions expire the same way
  (on use, on the worker sweep, or on the operator endpoint), not on a timer.
- **Narrow, single-use release capability** — a delegation consumption token can
  restore an approval only after a proven pre-dispatch failure. The gate's token
  map is process-local and is not reconstructed after restart. The persisted
  token is cleared when its assignment commits or its attempt ends, and release checks
  the token and deadline in the same atomic update, so a concurrent commit cannot be
  bypassed. Without the original secret, restart recovery fails closed instead of
  resurrecting an uncertain invocation; durable assignment authorization itself
  is SQLite-backed.
- **Memory is not a secret store** — records are stored in plaintext and
  `shared` records are readable by every agent. Redaction of known secret
  patterns before a model call is best-effort.
- **Cooperative cancellation only** — cancelling a task stops it at the next
  step boundary. A tool step that is already executing is **not** interrupted
  (there is no kill/preemption signal in Phase 1), and its effects, if the
  tool had any, are not rolled back. Only in-process, side-effect-free tools
  exist today, so this is safe now; real side-effecting tools must revisit it.
- **Rate limiting is in-memory and per process** — optional
  (`AGENT_CORE_API_RATE_LIMIT_PER_MINUTE`, off by default), keyed by socket
  address, lost on restart and not shared between replicas. Put a real limiter
  at the edge for anything stronger.
- **No TLS** — the server speaks plain HTTP on loopback; deploy behind a TLS
  terminator if exposed.
- **Timeouts do not preempt tool code** — a timed-out call is abandoned (its
  late result is discarded) but its thread continues until the tool returns.
- **In-memory traces** — spans are bounded in memory and lost on restart.
- **No multi-tenancy / no authz per route beyond bearer + operator key.**
- **Model output is untrusted and not audited for content** — there is no
  content moderation/safety filter in this repository; prompts are confined
  only in the sense that they cannot trigger execution without the
  permission/approval gate.
- **Secret redaction is best-effort** — it matches known env values by name
  and credential-shaped patterns; a secret with an unusual name/format placed
  in prompt text could still be sent to a provider. Do not put secrets in
  prompts.
- **External model APIs receive your prompt/transcript** — sending context to
  Anthropic (or any configured provider) is a data-egress boundary you opt
  into by configuring that provider. The mock provider stays in-process.
- **API keys are passed by the provider to the external API over TLS** — no
  additional secrets manager or key rotation is built in; inject via
  environment/secrets as usual.
- **Streaming falls back only before the first chunk** — when a stream fails
  before any output and the error is fallback-eligible, the router tries the
  next compatible candidate (same rule as `generate()`, `attempted`/`decision`
  show it). A failure **after** partial output is never rerouted: it surfaces
  as `provider_stream_interrupted` so partial output cannot be duplicated.
- **No pricing-based cost optimization** — cost metadata (when a model
  declares it) is reported per invocation but the router does not select
  models by cost and makes no cost-optimization claim.
- **Tools are synchronous** — `execute` runs the plan inline in the calling
  thread. The background worker dispatches on a small thread pool
  (`AGENT_CORE_WORKER_CONCURRENCY`, default 1); tools are not isolated from
  each other and share the process.
- See [`LIMITATIONS.md`](LIMITATIONS.md) for the full list of missing
  functionality.

## Security review (2026-12-14)

A focused review of the areas that decide whether the guarantees above hold.
Each row says what was checked and how it was verified; the gaps are in the
list above and in [`LIMITATIONS.md`](LIMITATIONS.md).

| Area | Checked | Evidence |
|---|---|---|
| Authentication | the bearer token is compared with `hmac.compare_digest` on every non-public route; the public routes are exactly `/`, `/v1/health` and `/v1/version`; the operator key alone is not a bearer token | `tests/unit/test_authorization.py` — every non-public route answers `401` without a token and with a wrong token |
| Operator authorization | the 28 operator routes (`auth=operator` in the OpenAPI spec) call `require_operator` and no other route does; the key is compared in constant time; the routes are disabled (`401`) when no key is configured; a scoped agent token is rejected on operator routes even with `operator:admin` | route-table/handler parity test and one `401` test per operator route |
| Secret redaction | field-name and value-shape redaction plus exact-match replacement of the registered API token, operator key and provider keys; used by the logger, the model context builder and diagnostics; a key-format error never contains the key | `test_redaction.py`, `test_context.py`, `test_api_hardening.py`, `test_environment_profile.py` |
| Rate limiting | runs before authentication and routing; `429` with `Retry-After` and `X-RateLimit-*`; per process, per socket address, at most 10 000 tracked clients | `test_ratelimit.py`, `test_api_hardening.py` |
| Tool approval enforcement | grant first (default-deny), then an approval for `sensitive` / risk ≥ `high` tools bound to the exact arguments, single use, spent even when the tool fails; the same gate for plan steps and model proposals; disabled tools never run | `test_permissions.py`, `test_tool_risk.py`, `test_tool_governance.py`, `test_approval_atomicity.py`, `test_model_runtime.py` |
| Agent shutdown and task cancellation | operator-only and idempotent; cancels the agent's non-terminal tasks with their pending approvals; a running tool call is not preempted; a task that became terminal meanwhile is left alone | `test_agent_lifecycle.py`, `test_cancellation.py` |
| Extension admission | allowlist, capability grants, namespaced names, all-or-nothing activation, every tool forced sensitive with risk ≥ `high`, audited | `test_extensions.py` |
| SQLite persistence and migrations | one connection behind a re-entrant lock, WAL, foreign keys on; values are bound parameters and SQL text is assembled only from fixed internal identifiers; multi-write units of work run in a transaction; migrations are append-only, idempotent and atomic per version (DDL + version row in one transaction) | `test_persistence.py`, `test_migration_v3.py`–`test_migration_v5.py`, `test_approval_atomicity.py`, `test_workflow_runtime_safety.py` |
| Production configuration | `production` refuses to start without an API token and an operator key, refuses `DEBUG` logging and never registers the implicit mock provider | `test_environment_profile.py`, `test_configuration.py` |

## Change policy

A change that weakens any guarantee above must land with a regression test
that fails before the change and an update to this file. Security tests never
weaken a check to make a test pass.


## Deep Integration Security Hardening

- **Dedicated Token Signing Secret (`AGENT_CORE_TOKEN_SIGNING_SECRET`)**: `TokenAuthority` no longer reuses `AGENT_CORE_API_TOKEN` or a hardcoded dev fallback in production. In `production` mode without `AGENT_CORE_TOKEN_SIGNING_SECRET`, `TokenAuthority` is disabled (`None`) and `POST /v1/tokens` rejects requests explicitly. In non-production modes, an ephemeral `secrets.token_urlsafe(32)` key is generated per process when unset.
- **Bearer & Scoped Verification (`agent_core/api/server.py`)**: `ApiServer._require_bearer` accepts either the static operator/API token or a signed `TokenAuthority` bearer token, verifying required route scopes (`agent:run`, `memory:read`, `tasks:write`, etc.) and attaching `Request.agent_identity`.
- **Operator-Only Token Issuance**: `POST /v1/tokens` requires both bearer authentication and `X-Operator-Key` (`AGENT_CORE_OPERATOR_KEY`).
- **Capability & Memory Isolation**: `ReasoningOrchestrationBridge` enforces `Agent.allowed_tools` at compile time (`PermissionDeniedError`), and `HybridMemoryRetriever` delegates access control to `MemoryService.search()` with `MemoryActor`.


## Final Hardening & Security Repair

The following authorization and token-handling hardening controls are enforced across the API and service boundaries (`agent_core/permissions/authorization.py`, `agent_core/permissions/identity.py`, `agent_core/api/server.py`, `agent_core/api/routes.py`):

1. **Removal of `agent:run` Scope Fallback**: `agent:run` no longer grants implicit access to memory, workflow, reasoning, or observability endpoints. Every protected route declares an explicit required scope via `AuthorizationPolicy.required_scope(method, path)`.
2. **Operator Privilege Separation**: Operator-only endpoints (such as `POST /v1/tokens` and `POST /v1/approvals/{approval_id}/decision`) require `operator:admin` or a valid `X-Operator-Key`.
3. **Token Revocation & Validation**: `TokenAuthority` embeds a unique `jti` (`token_id`), supports `revoke()` / `is_revoked()`, strips wildcard `"*"` scopes, and rejects missing, malformed, expired, revoked, or insufficient-scope tokens with `401`/`403`.
4. **Agent Resource Ownership (`enforce_agent_ownership`)**: Cross-agent reads and writes are denied across agents, sessions, tasks, approvals, memory records, goals, workflows, and task-scoped evaluation reports (`GET /v1/evaluation/report?task_id=...`).
5. **Regression Coverage**: Verified offline in `tests/integration/test_hardening_and_security_repairs.py`.

## External worker missions (Mission 5)

- Worker reports need an agent token with the `mission:work` scope, bound to the assigned
  agent. A static API token is refused on worker routes.
- Mission creation, run, cancel, answers, and approval cancel, revoke, decision, or expiry need the operator key.
- Handoffs are default-deny. A worker names only a capability from the step's
  `allowed_handoffs`; the Supervisor chooses the recipient. Loops are refused.
- Approvals are single-use and fail closed. An expired, cancelled, revoked, or rejected
  approval fails the step. A resumed step does not consume or re-check an approval it
  already used; a new recipient or invocation requires a fresh approval.
- A non-idempotent step whose assignment lease expires is failed as `unknown_outcome`, not
  re-dispatched.
- Full details and tests: [`MISSION_WORKERS.md`](MISSION_WORKERS.md).


## Peer collaboration (Mission 4)

- **Participation is the access rule.** Only the supervisor opens conversations. Only a
  participant reads a conversation or sends into it. A non-participant gets the same `403` for a
  missing conversation and for one it is not in, so ids cannot be probed.
- **Refused attempts stay private.** A message the bus refuses is stored only for its sender. It
  never appears in a participant's transcript or in a recipient's history. This was a defect: a
  refused outsider message had been visible to the participants (fixed, regression tests in
  `tests/unit/test_peer_collaboration.py`).
- **No caller-chosen roles.** The handlers never accept a role or a sender id. The sender is the
  authenticated agent. The supervisor is the bus's configured supervisor id, checked by the bus.
- **Artifacts are read only through a grant.** A grant can be revoked, expires, and ends with its
  conversation. A refused handoff leaves no grant.
- **Limits.** Payloads are capped at 64 KiB. Each sender is rate-limited (120 per minute by
  default). Turn budgets and deadlines bound each conversation.
- **Not yet covered.** An agent token whose agent id is literally `supervisor` would be treated as
  the supervisor. Agent registration does not yet reserve that name. See the limitations.

## Security hardening: multi-agent review (Mission 5)

Verified defects, each with a regression test in `tests/unit/test_security_hardening.py`. The tests
fail on the pre-fix code and pass after the fix. Evidence: `/tmp/m5/prefix.log` (pre-fix failures)
and `/tmp/m5/r5.log` (post-fix pass).

| Severity | Defect | Fix |
| --- | --- | --- |
| High | A token stayed valid after its agent was suspended or archived. Verification checked signature, expiry, and revocation only. | `_require_bearer` loads the agent and refuses suspended or archived agents with 403 `agent_inactive`. Unknown agents get 401. |
| High | A worker with `mission:work` could replay a known `correlation_id` from another worker's result and learn the owner, step, and state (`replayed=true`). | `record_worker_result` serves a replay only to the row's owner. A foreign caller hits the ownership check and gets 403 `not_assigned_agent`. |
| Medium | An agent token with `agents:write` could register new agents, and could change any agent's lifecycle status, including reactivating itself. | Agent tokens are refused on `POST /v1/agents` and `POST /v1/agents/{id}/status` (403 `agent_token_not_allowed`). The static operator bearer is unchanged, as documented. |
| Low | Issuing an agent token was a privileged change with no audit event. | `POST /v1/tokens` emits `agent.token_issued` with the agent, scopes, and TTL. The token is never in the payload. |

Confirmed-safe behaviour (checked, no change needed): the API rate limiter keys on the TCP peer address and
runs before authentication; agent config and diagnostics expose secrets as presence flags only; node
tokens are stored as SHA-256 hashes and compared in constant time; approval decisions are atomic
compare-and-set; tool execution is in-process and gated by `check_tool_permission`.

Not a sandbox: tool execution runs in-process. Nothing in `agent_core` isolates a tool at the OS level
(no seccomp, namespace, or container). Do not describe tool execution as sandboxed.

Known gap (not fixed in this change): token revocation is in-memory only (`TokenAuthority._revoked_jtis`).
It has no HTTP route and is lost on restart, so a revoked token becomes valid again after a restart until
it expires. Mitigation: keep token TTLs short and suspend the agent, which the new status check enforces.
