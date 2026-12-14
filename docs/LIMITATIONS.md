# Known limitations and missing functionality

This is the honest list for the repository at **Phase 2 (model router & AI
provider integration)**. Nothing here is claimed to work; each item is either
a deliberate scope boundary or a gap to close in a later phase.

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

## Deliberately out of scope (not implemented)

- **Autonomous multi-agent orchestration** — no orchestration, delegation,
  agent-to-agent messaging or shared planning. Agents are independent.
- **Autonomous planning loops** — a model task calls the model **once**. Tool
  results are recorded in the transcript for a *subsequent* task in the same
  session, but are **not** fed back to the model within the same task. No
  self-directed multi-turn tool loop, no planner/executor loop.
- **Real side-effect tools / external integrations** — built-ins remain safe
  mock tools (`echo`, `time.now`, `math.evaluate`, `text.summarize`, plus the
  sensitive simulation `mock.publish_report`). No shell, browser, terminal,
  filesystem, network or arbitrary code execution tool exists; no real
  external publication/notification integration exists.
- **Long-term / cross-session memory** — only the bounded per-session
  transcript is used; there is no vector store, summary memory, knowledge
  base or cross-session recall.
- **Real external side effects via models** — a model can propose only tools
  the agent already has granted, and only the safe mock tools exist today, so
  model output cannot cause real side effects in this phase.
- **dev-environment integration** — the repository was audited read-only; no
  client or adapter is implemented and this repository makes no dev-environment
  calls.
- **Production deployment automation / multi-process worker pools** — single
  process, inline synchronous execution.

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
- **Streaming has no cross-candidate fallback** — `ModelRouter.stream()`
  selects the first compatible streaming candidate; a failure after the first
  candidate fails is surfaced (`provider_stream_interrupted` after partial
  output, or the normalized error before output) and not rerouted to another
  candidate. The `allow_stream_fallback` flag is reserved and unused. Use
  non-streaming `generate()` for full fallback.
- **No cost-based optimization** — cost metadata (when a model declares
  pricing) is recorded per invocation, but the router does not choose models
  by cost and makes no cost-optimization claim.
- **No streaming model-task resumption mid-stream** — a streamed response is
  assembled in memory and normalized to a single `ModelResponse` before
  persistence.
- **Retries are per provider call only** — no task-level retry policy; a
  failed model task is terminal (only approval hand-off resumes a task).
- **Provider health is in-memory** — failure counters and cooldowns reset on
  restart (no persistence of health state).
- **Timeouts are per provider request** — enforced by the HTTP client/socket
  timeout; there is no separate overall task wall-clock deadline
  (`timed_out` remains a defined-but-unproduced state).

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
  inline; no task queue, worker pool, scheduler, or background resume loop.
- **Cancellation is cooperative, not preemptive** — a running tool call runs
  to completion and is recorded; only subsequent steps are skipped. No
  interrupt/rollback of an in-flight tool (tolerable: tools are safe
  in-process mocks).
- **No retries at the task level** — a failed task is terminal.
- **In-memory tracing** — bounded deque, lost on restart; no exporter.
- **No pagination** on list endpoints beyond internal limits (`limit` on
  events/traces/messages).

## API and security limitations

- **One shared bearer token**; no per-agent/user identity, no per-route authz
  beyond bearer + operator key.
- **Operator actions disabled unless `AGENT_CORE_OPERATOR_KEY` is set**.
- **No rate limiting, no TLS, no CORS** configuration.
- **Plaintext SQLite** (no encryption at rest).
- **Lazy approval expiry** only; enforced on every read/decide/cancel/evaluate.
- **Model output is untrusted and not content-moderated** — no safety filter;
  confinement is via the permission/approval gate only.
- **External model APIs receive prompt/transcript context** — configuring a
  real provider is an explicit data-egress decision; the mock provider stays
  in-process.
- **No API key rotation/secrets manager** — credentials via environment/secrets
  only.
- **No request-id/correlation header propagation beyond `X-Trace-Id`** (and
  the generated `request_id` on model invocations).

## Schema / validation limits

- Tool input validation supports a **subset** of JSON Schema (`type`,
  `properties`, `required`, `additionalProperties`, `enum`, string/number
  bounds, `items`, `maxItems`, `maxProperties`). Not supported: `oneOf`/`anyOf`/
  `allOf`, `pattern`/format, `$ref`, nested `required` beyond the subset.
- Tool-plan tasks: one tool or up to 20 steps; no conditional/branching plan.
- Model-task input: `prompt` (<= 32000 chars), optional `provider`, `model`,
  `max_output_tokens` (1..32000); unknown keys ignored.
- Schema migrations are append-only (v1 Phase 1, v2 Phase 2); no
  down-migrations.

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
  tools/providers, no cross-platform test (Linux/macOS CI only), no coverage
  gate.

## Operational

- No metrics endpoint (Prometheus/OpenTelemetry); only JSON logs and the
  in-memory tracer.
- No container image, systemd unit, or deployment manifests.
