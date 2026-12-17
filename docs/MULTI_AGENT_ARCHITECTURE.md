# Multi-Agent Coordination Architecture

This document describes what the multi-agent subsystem (`agent_core/multi_agent/`)
**actually does** on this branch. Items marked *not implemented* are deliberately
absent. For the research behind the design see [`MULTI_AGENT_RESEARCH.md`](MULTI_AGENT_RESEARCH.md);
for runtime wiring see [`MULTI_AGENT_RUNTIME.md`](MULTI_AGENT_RUNTIME.md).

## Design position

Agent Core keeps one orchestration stack. The multi-agent layer does not run its
own scheduler, its own agent registry, or its own tool path:

* Agents come from `AgentService`. Tool grants are the `AgentService` `allowed_tools`.
* Delegated work runs as canonical tasks through `TaskService` and
  `SequentialRuntime.execute`, so approvals, idempotency, timeouts, and audit
  apply unchanged.
* Multi-step plans reach the supervisor through `DagPlanExecutor`, which keeps
  plan-level dependencies, budgets, and persisted step runs.

The supervisor is the coordinator for the overall objective. A worker's result is
a *candidate* output that the supervisor verifies. A worker never replaces the
supervisor or rewrites the objective.

## Modules

| Module | Responsibility |
| --- | --- |
| `contracts.py` | Roles, message types, `DelegationState` and its transition table, `DelegationRecord`, `AgentMessage` (with schema, size, and nested-secret validation), `OutputContract`, `DelegatedStep`, `DelegationPolicy`, `PreExecutionError`, `TerminalDelegationError`. |
| `registry.py` | `CapabilityRegistry`: discovery, deterministic `select()` with explainable reasons, atomic capacity reservation (`reserve_any`/`release`), health with cooldown and half-open recovery, service sync that merges instead of overwriting, and a non-sensitive `snapshot()`. |
| `bus.py` | `AgentMessageBus`: route authorization (optionally default-deny), reply identity and correlation checks, idempotent delivery keyed by `message_id`, bounded history, per-message `DeliveryStatus`, id-only events. |
| `supervisor.py` | `SupervisorAgent`: graph validation, `plan_team`, `coordinate` (dependency-aware scheduler with deadlines and cancellation), `coordinate_runtime` (canonical runtime path), bounded recent-report history. |

## Coordination lifecycle

`SupervisorAgent.coordinate(steps, executor, ...)` runs:

1. **Validate the graph.** Unique non-empty `step_id`s, known `depends_on`, no
   self-dependency or cycles, at most `CoordinationLimits.max_steps` steps, deadlines
   within `max_deadline_seconds`. Violations raise `ValidationError` before any worker
   is contacted.
2. **Plan the team.** `plan_team` computes waves (topological layers), the width,
   the critical-path length, and a recommended worker count:
   `min(width, max_workers, eligible_agents)`. `parallelize` is true only when that
   number exceeds 1. A chain of dependent steps therefore stays sequential.
3. **Schedule.** A step is ready when all its dependencies succeeded. A step whose
   dependency failed or expired is reported as `dependency_failed` and never runs.
   At most `max_workers` steps run at once. Each step runs on a worker thread.
4. **Select a worker.** `CapabilityRegistry.select` filters by capability, tool grant,
   optional role, and health (unhealthy agents are excluded). Candidates are ordered by
   the documented `SELECTION_ORDER`:
   1. health (healthy before degraded),
   2. free capacity,
   3. recent failure rate,
   4. observed mean latency (unknown last),
   5. current utilisation,
   6. `agent_id` (deterministic tie-break).

   Each candidate carries reasons such as `health=healthy` and `free_slots=1/2`.
5. **Reserve capacity.** `reserve_any` atomically claims a slot on the first candidate
   with free capacity. It waits up to the remaining run deadline, so
   `AgentProfile.max_concurrent` is enforced across concurrent delegations.
   The slot is always released in a `finally`.
6. **Delegate.** A `DELEGATION` message goes through the bus. The worker may reply
   with `ACCEPTANCE` (or no reply, which counts as accepted) or `REJECTION`. A
   rejection moves to the next candidate with no health penalty.
7. **Execute and verify.** The executor runs under the step deadline. Its output must
   pass the legacy verifier and the step's `OutputContract`. The default contract
   requires a non-blank string. Optional contracts add length bounds, required
   substrings, and JSON object keys.
8. **Finish.** Each step ends in one terminal state: `succeeded`, `failed`,
   `cancelled`, or `expired`. The `CoordinationReport` lists the failed, cancelled,
   expired, and side-effect-possible steps.

Limits enforced today: `max_steps`, `max_workers` (concurrent steps per run),
`max_attempts_per_step`, the run deadline, per-step `deadline_seconds`,
per-agent `max_concurrent`, delegation depth (`DelegationPolicy.max_delegation_depth`),
and the message payload size (64 KiB).

## Delegation lifecycle

Each attempt is a `DelegationRecord` with validated transitions:

```
CREATED -> READY -> ASSIGNED -> ACCEPTED -> RUNNING -> SUCCEEDED | FAILED | EXPIRED | CANCELLED
                       |                                  (RUNNING may pass through WAITING)
                       +-> REJECTED   (worker refused; next candidate)
                       +-> FAILED     (policy or route denial; next candidate)
```

An illegal transition raises `DelegationError`. Every transition emits a
`delegation.state_changed` event that carries ids and states only.

## Failure and recovery rules

The rules depend on when the failure happened, because that decides whether an
external effect may already exist.

| Situation | Behaviour | `side_effects_possible` |
| --- | --- | --- |
| Policy denial (depth, role, unhealthy), bus route denied, worker `REJECTION` | Next candidate. No health penalty. | `false` |
| Capacity or candidate unavailable before start | Waits for capacity up to the deadline. Otherwise fails with `capacity_exhausted` or `deadline_exceeded`. | `false` |
| Executor raises `PreExecutionError` (worker refused before doing work) | Health penalty. Next candidate. | `false` |
| Executor raises `TerminalDelegationError` or any other exception after start | Terminal for this step. Health penalty. **No failover.** | `true` |
| Verification fails, step `idempotent=True`, attempts remain | Reassigned to another worker. `delegation.reassigned` is emitted. | `true` |
| Verification fails, step not idempotent | Terminal (`verification_failed`). **No failover.** | `true` |
| Step deadline passes while the worker runs | `expired` (`worker_timeout`). Worker thread is abandoned, its late result is discarded, **no failover**. | `true` |
| Run deadline or cancellation before start | `expired` (`deadline_exceeded`) or `cancelled`. | `false` |
| Run deadline or cancellation after start | `expired` or `cancelled` (`cancelled_after_start`). | `true` |

The worker thread cannot be killed, so an expired step may still complete in the
background. Its outcome is treated as unknown.

The planning layer maps an expired, possibly-running delegation to the step error
code `unknown_outcome` rather than `delegation_failed`, so the step is not treated
as a clean failure.

The executor is responsible for the pre-execution boundary. The canonical runtime path
(`coordinate_runtime`) raises `PreExecutionError` for every failure before
`runtime.execute` and `TerminalDelegationError` for any outcome after it.

## Verification

`OutputContract.check` is deterministic and runs on every output. Contracts are
structural only: they do not judge truth or quality. A worker never approves its own
result as the only check, because the supervisor applies the contract and the
verifier independently.

*Not implemented:* a separate independent reviewer agent, and model-assisted quality
judgement.

## Communication

`AgentMessageBus` enforces:

* **Routes.** With `default_deny=True`, or once any route is granted, only
  explicitly allowed sender→recipient pairs can deliver.
* **Payloads.** Keys and string values are scanned at every depth for credential
  patterns (`api_key`, `secret`, `password`, `*token*` fragments, `authorization`,
  `private_memory`, and `sk-`/`AKIA`/`Bearer` values). The payload must be
  JSON-serialisable and at most 64 KiB.
* **Replies.** A reply must come from the addressed recipient, go to the sender, and
  carry the same `correlation_id`.
* **Idempotency.** A `message_id` already delivered by the same sender returns the
  cached reply without invoking the handler again. Reusing a `message_id` from a
  different sender is rejected. A failed dispatch frees the id for an explicit re-send.
* **Bounds.** History and the dedupe cache are bounded.
* **Status.** `bus.status(message_id)` reports `delivered`, `rejected`, `undelivered`,
  `denied`, `failed`, `duplicate`, or `pending`.

Messages carry `message_id`, `correlation_id`, `trace_id`, `parent_task_id`, and
`created_at`. The supervisor sets `correlation_id` to the delegation id and `trace_id`
to the caller's trace.

*Not implemented:* a persistent message store (history is in memory), a
`CLARIFICATION_REQUEST` round-trip, and peer-to-peer collaboration. `HANDOFF`,
`PROGRESS`, `CANCELLATION`, and `COORDINATION` exist as message types only.

## Shared context and memory

Workers receive only the step's `payload`, plus the coordination id. No prior worker
output is forwarded automatically. Dependency outputs are not injected into a
dependent step by the supervisor. The planning layer's argument resolution
(`PlanStep` references) is the mechanism that passes dependency outputs, and it is
unchanged here.

The supervisor never reads an agent's private memory. Cross-agent message payloads
must not contain memory-scoped keys (see the secret scan above). Artifact
references and summaries are the intended transfer form. Only the summary path is
implemented, and it is the caller's responsibility.

*Not implemented:* scoped memory retrieval for delegated steps and an artifact
reference store.

## Budgets and cost

* Run budget: `deadline_seconds` (default 300 s, max 3600 s).
* Step budget: `max_steps`, `max_attempts_per_step`, `max_workers`.
* Token and cost budgets for supervisor delegation are *not implemented* at this
  layer. Token and cost enforcement applies to planning runs through `PlanBudget`
  (see [`PLANNING_ENGINE.md`](PLANNING_ENGINE.md)), and to model calls through the
  existing `BudgetLedger`.
* Model routing per delegated step is *not implemented*.

## Human-in-the-loop

Delegated tasks run through `SequentialRuntime`, so tool approvals apply as they do
elsewhere. On the planning path, a step that waits for approval reports
`waiting_approval` and is not counted as a failure. The supervisor never bypasses an
approval gate. A dedicated approval step inside a coordination run is *not
implemented*.

## Observability

Events (`agent_core/events/contracts.py`, id-only payloads, never prompts, outputs,
or memory):

| Event | When |
| --- | --- |
| `coordination.started` | a run is accepted (step count, depth, deadline, waves, width, recommended workers) |
| `delegation.state_changed` | every delegation transition (coordination, step, agent, attempt, state, error code) |
| `delegation.reassigned` | a safe failover to another worker |
| `delegation.verification_failed` | verification rejected an output (reason code only) |
| `agent.message_delivered` | a bus message was delivered, rejected, or denied (status, ids, type) |
| `coordination.completed` | a run finished (counts, duration) |

Events carry the caller's `trace_id`. `coordination_id` and `delegation_id` link
each event to a run and to a delegation. The canonical task id is available from the
task created by `coordinate_runtime`, which stores `coordination_id` and
`delegated_step_id` in its metadata.

`CoordinationReport.coordination_id`, `DelegationResult.attempted_agents`, and
`SupervisorAgent.recent_reports()` (bounded, in-process) give the same correlation
to a caller without the event log.

*Not implemented:* metrics counters and histograms for delegation success rate,
latency, and queue saturation. Worker utilisation is visible through
`CapabilityRegistry.snapshot()` (`in_flight`, `successes`, `failures`,
`mean_latency_seconds`). Parallel speedup is not measured.

## Security

* Operator-only API (`POST /v1/supervisor/coordinate`, `GET /v1/supervisor/roster`).
* Every delegated tool call goes through the agent's own `allowed_tools` (checked by
  `coordinate_runtime` before a task is created).
* Routes can be default-deny. The default bus is permissive for backward compatibility.
  The container's supervisor does not grant routes, so it does not enforce route
  authorization by default.
* Credential-shaped data is rejected before any worker sees it, including data nested
  inside lists and objects.

## Team formation

Team formation is limited to deterministic analysis in `plan_team`. The supervisor
does not form a team by itself beyond choosing a worker per step and reserving its
slot. "Parallel only when it helps" is decided by the width of the step graph and the
number of eligible agents. Simple or sequential graphs stay sequential.

*Not implemented:* model-assisted team design, dynamic specialist creation, and
role-based team templates.

## Configuration

| Parameter | Where | Default |
| --- | --- | --- |
| `max_steps` | `CoordinationLimits` | 16 |
| `max_attempts_per_step` | `CoordinationLimits` | 3 |
| `default_deadline_seconds` / `max_deadline_seconds` | `CoordinationLimits` | 300 / 3600 |
| `max_workers` | `SupervisorAgent(...)` | 4 |
| `cooldown_seconds`, `unhealthy_threshold` | `CapabilityRegistry(...)` | 30 s, 3 |
| `max_concurrent` | `AgentProfile` (manual) or service sync | 2 (manual), 1 (service) |
| `default_deny`, `history_limit`, `dedupe_limit` | `AgentMessageBus(...)` | `False`, 10 000, 50 000 |
| `max_delegation_depth`, `require_result_verification`, `allowed_roles` | `DelegationPolicy` | 3, `True`, all roles |

Values are constructor arguments. The API does not expose them as environment
settings in this change.

## Known gaps

See [`REMAINING_LIMITATIONS.md`](REMAINING_LIMITATIONS.md) for the full list. The
main ones: no independent reviewer agents, no model-assisted selection, no
persistent coordination state, no token budget at the supervisor, no conflict
resolution between workers, and no checkpoint-and-resume of an in-flight
coordination run.
