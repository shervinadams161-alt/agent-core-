# Known limitations and missing functionality

This is the honest list for Phase 1. Nothing here is claimed to work; each
item is either a deliberate scope boundary or a gap to close in a later phase.

## Deliberately out of scope (later phases)

- **Multi-agent orchestrator** — no orchestration, delegation, agent-to-agent
  messaging or shared planning. Agents are independent definitions.
- **AI model router / provider integration** — no LLM calls, no prompt
  construction, no conversation memory. `context/` builds only the structural
  `ExecutionContext` (identity, grants, tool schemas, budget).
- **dev-environment integration** — the repository was inspected read-only;
  no client or adapter is implemented. A future tool could call the
  dev-environment v1 API (`POST /v1/workspaces/{id}/exec`, argv only, bearer
  token) but that is not in this phase, and Phase 1 makes **no** network calls.
- **Real tools with side effects** — built-ins are mock/safe tools. The only
  "sensitive" tool (`mock.publish_report`) is a simulation, not a real
  integration. `sensitive: true` exists to exercise approval gating.

## Runtime limitations

- **Single-process, single shared connection** — SQLite WAL with one
  connection behind a lock. Multi-process/horizontal scaling is not supported.
  Duplicate-execution prevention relies on the conditional `UPDATE`, so it is
  safe across threads sharing a database, not designed for a fleet.
- **Synchronous execution** — `POST /v1/tasks/{id}/execute` runs the plan
  inline. There is no task queue, worker pool, scheduler, or background
  approval/resume loop; resuming after approval is a manual API call.
- **No task timeout** — `timed_out` is a defined terminal state, but nothing
  produces it; tools have no execution deadline.
- **No retries** — a failed task is terminal; there is no retry policy or
  resumable checkpoint beyond the single approval hand-off.
- **`waiting_approval` supports one pending approval per task** at a time;
  multi-step plans with multiple sensitive tools (including the same tool
  called more than once) require an approve/resume cycle per sensitive step.
  Each invocation gets its own approval; a consumed approval is never reused.
- **Cancellation is cooperative, not preemptive** — a running tool call runs
  to completion and is recorded; only subsequent steps are skipped. There is
  no way to interrupt or roll back an in-flight tool. (Tolerable in Phase 1:
  all tools are safe in-process mocks.)
- **No task-level cancellation timeout/abort signal** — a tool that blocks
  forever blocks its executor thread until it returns.
- **In-memory tracing** — spans are kept in a bounded deque (`max_spans`) and
  are lost on restart; no external collector/exporter.
- **No pagination** — list endpoints return all rows up to internal limits
  (events/traces accept a `limit`; agents/sessions/tasks do not paginate).

## API and security limitations

- **One shared bearer token**; no per-agent or per-user identity and no
  per-route authorization beyond bearer + operator key.
- **Operator actions disabled unless `AGENT_CORE_OPERATOR_KEY` is set** —
  intentionally fails closed, but means a deployment without it cannot change
  permissions or approve sensitive tools via HTTP.
- **No rate limiting**, **no TLS**, **no CORS** configuration.
- **Plaintext SQLite** (no encryption at rest).
- **Lazy approval expiry** only; no background expiry sweeper. Expiry is still
  enforced on every read, decision, cancel and policy evaluation, and an
  expired approval can never be approved.
- **Approvals are matched by structural argument equality**, not by canonical
  serialization. Objects compare independent of key order and scalars are
  type-strict; array order is significant (consistent with JSON array
  semantics) — an approval for `[a, b]` does not match `[b, a]`.
- **No request id / correlation header propagation beyond `X-Trace-Id`** (used
  when supplied, otherwise generated for execution traces).

## Schema / validation limits

- The tool input validator supports a **subset** of JSON Schema (`type`,
  `properties`, `required`, `additionalProperties`, `enum`, string/number
  bounds, `items`, `maxItems`, `maxProperties`). Not supported: `oneOf`/`anyOf`/
  `allOf`, `pattern`/format, `$ref`, nested `required` beyond the subset above.
- Task input plans must be one tool or up to 20 tool steps; there is no
  conditional/branching plan or model-driven planning.

## Testing scope

- Tests run fully offline against a temporary SQLite file and an ephemeral
  loopback port. There is **no** load/performance test, no chaos/fault-injection
  beyond an exploding tool, and no cross-platform test (Linux/macOS CI only).
- No coverage gate is enforced.

## Operational

- No metrics endpoint (Prometheus/OpenTelemetry); only JSON logs and the
  in-memory tracer.
- No migrations beyond schema version 1; no down-migrations.
- No container image, systemd unit, or deployment manifests.
