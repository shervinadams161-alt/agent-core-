# Security model

This document states what Phase 1 **guarantees**, what it **does not**, and
where trust boundaries run.

## Trust boundaries

| Boundary | Inside | Outside |
|---|---|---|
| Operator / control plane | HTTP API caller holding the bearer token; caller holding the operator key for grants/approvals | anyone on the network |
| Agent | an agent definition (`allowed_tools`, budget) executing a task plan | other agents' grants; operator endpoints; host |
| Tool | pure in-process functions from the registry | shell, filesystem, network (none available in Phase 1) |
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
- Tool grants are validated against the registry; unknown tools are rejected.
- Calls are bounded by `max_tool_calls_per_task` (default 10, max 1000);
  exceeding it fails the task with `tool_budget_exceeded`.

### Sensitive tools and approvals

- Tools carry a `sensitive` flag in their `ToolSpec`. A granted sensitive
  tool cannot run until an operator explicitly approves a request scoped to
  that task, that tool and **the exact arguments** being executed.
- **Argument binding is enforced twice**: the runtime only looks up approvals
  whose stored arguments are structurally equal to the step's arguments, and
  the permission policy independently compares the approved arguments with the
  invocation arguments (`arguments_equal`: key order ignored, arrays ordered,
  scalars type-strict). An approval for one argument set can never authorize
  a call with a different, missing or extra argument; an unverifiable
  (`None`) argument set fails closed.
- Approvals are single-use and per invocation: upon successful execution the
  approval becomes `consumed`. A consumed approval never authorizes another
  invocation and never blocks a new approval request — a second sensitive
  call (even with identical arguments) gets a fresh pending approval.
- A missing grant is always a flat denial. An approval cannot substitute for
  a grant, and an ungranted sensitive tool never parks for approval.
- Decisions are **atomic** (conditional `UPDATE … WHERE status = 'pending'`):
  of two concurrent decisions exactly one wins and the other gets a
  structured `409 conflict`. Terminal approvals (`rejected`, `cancelled`,
  `expired`, `consumed`) are immutable; an expired approval can never be
  approved.
- Approvals expire (default 900 s, `AGENT_CORE_APPROVAL_TTL_SECONDS`), are
  checked lazily on read/decide/cancel/evaluate, and cannot be decided twice.
- Only the operator key can decide; the bearer token alone gets `401`.
  When `AGENT_CORE_OPERATOR_KEY` is unset, grants and approvals are disabled
  entirely (`operator_key_not_configured`).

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
  are never written to source, logs (`JsonLogger` redacts keys named `token`,
  `authorization`, `operator_key`, `x-operator-key`, `password`, `secret`,
  `approval_token`), or API output (`GET /v1/config` reports only
  `*_configured` booleans).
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
- Task lifecycle changes and cancellation are compare-and-set updates
  (`UPDATE tasks … WHERE id = ? AND status = ?`), so a concurrent cancel is
  never overwritten by the runtime's own terminal transition and vice versa;
  the loser receives a structured `409 conflict` (cancel) or reports the
  winning state (runtime). A cancellation is observed at the next step
  boundary; an already-running tool step is not interrupted (see below).

## Explicit non-goals and known gaps (honest list)

- **Single shared bearer token** — there is no per-agent identity or token
  scoping in Phase 1. An attacker holding the bearer token can act as any
  agent on the API; the operator key is the only privilege split.
- **No sandboxing of tool code** — tools run in the API/runtime process with
  its privileges. Phase 1 tools are safe by construction; any future tool
  that touches the host, filesystem or network must bring its own isolation
  (e.g. the dev-environment sandbox) and review.
- **SQLite file is unencrypted** — anyone who can read `var/agent_core.db`
  sees all state. Filesystem permissions are the protection.
- **Lazy expiry** — approvals are enforced only when read
  or evaluated; no background sweeper runs.
- **Cooperative cancellation only** — cancelling a task stops it at the next
  step boundary. A tool step that is already executing is **not** interrupted
  (there is no kill/preemption signal in Phase 1), and its effects, if the
  tool had any, are not rolled back. Only in-process, side-effect-free tools
  exist today, so this is safe now; real side-effecting tools must revisit it.
- **No rate limiting** on the HTTP API (unlike dev-environment's 600 req/min).
- **No TLS** — the server speaks plain HTTP on loopback; deploy behind a TLS
  terminator if exposed.
- **Timed-out task state is defined but not produced** — no wall-clock task
  timeout is enforced in Phase 1.
- **In-memory traces** — spans are bounded in memory and lost on restart.
- **No multi-tenancy / no authz per route beyond bearer + operator key.**
- **Tools are synchronous** — no concurrency limit or queue; `execute` runs
  the plan inline in the request thread.
- See [`LIMITATIONS.md`](LIMITATIONS.md) for the full list of missing
  functionality.

## Change policy

A change that weakens any guarantee above must land with a regression test
that fails before the change and an update to this file. Security tests never
weaken a check to make a test pass.
