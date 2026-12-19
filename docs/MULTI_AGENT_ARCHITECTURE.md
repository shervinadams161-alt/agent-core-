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
| `supervisor.py` | `SupervisorAgent`: graph validation, `plan_team`, `coordinate` (dependency-aware scheduler with deadlines, cancellation, budgets, approval holds, clarification and handoff, durable checkpoints, and resume), `coordinate_runtime` (canonical runtime path), bounded recent-report history. |
| `durable.py` | `MissionStore`: one versioned row per mission with compare-and-swap updates, append-only checkpoints with sha256 integrity, and result (de)serialisation. Tables from migration 11. |
| `approval_gate.py` | `DelegationApprovalGate`: maps a gated step onto the existing `ApprovalService` (single-use, expiring, atomically decided). |
| `artifacts.py` | `ArtifactStore`: access-controlled, content-addressed artifacts behind a `BlobBackend` (local filesystem), with versions, grants, pins, lineage, expiry, purge, and digest-verified reads. |
| `shared_memory.py` | `SharedMemoryHub`: namespaces with role-based membership, layered over `MemoryService` `SHARED` records, with one active entry per key, CAS updates, and audit events. |
| `consensus.py` | `compare_evidence` and `evaluate_consensus`: pure, deterministic evidence comparison and weighted voting. |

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

*Not implemented:* model-assisted quality judgement. Independent review is implemented as
separately selected reviewer steps; see [Independent review and conflict resolution](#independent-review-and-conflict-resolution-mission-2).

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

The request/reply history and dedupe cache above are bounded in-memory state when no
`ConversationStore` is configured. With the bootstrap store, conversation messages and
dedupe records are persisted; see **Peer collaboration lifecycle** below. Worker
clarification and handoff use their dedicated durable mission routes. `HANDOFF`,
`PROGRESS`, `CANCELLATION`, and `COORDINATION` are message types, not a second runtime.

## Shared context and memory

Workers receive only the step's `payload`, plus the coordination id. No prior worker
output is forwarded automatically. Dependency outputs are not injected into a
dependent step by the supervisor. The planning layer's argument resolution
(`PlanStep` references) is the mechanism that passes dependency outputs, and it is
unchanged here.

The supervisor never reads an agent's private memory. Cross-agent message payloads
must not contain memory-scoped keys (see the secret scan above).

**Shared memory (library-level).** `SharedMemoryHub` provides namespaces with explicit
membership and a role per member (`reader`, `writer`, `admin`). Full details are in
[ARTIFACTS_AND_SHARED_MEMORY.md](ARTIFACTS_AND_SHARED_MEMORY.md). In short:

* Only members may read or publish. Publishing needs `writer` or `admin`. Deleting needs
  `admin`, or `writer` for an entry the caller wrote. Membership changes need `admin`.
* A namespace-bound `SHARED` record is readable by an agent only if the agent is a member of
  every namespace it is bound to. `MemoryService` enforces this on `get` and `search` through
  `namespace_read_gate`, which bootstrap wires in. Knowing a memory id is not enough.
* One active entry per key per namespace. Publishing to an existing key is a versioned update
  with compare-and-swap on `expected_version`, or a `ConflictError` when `on_conflict="error"`.
* A generic `SHARED` record with no namespace binding keeps the global shared scope that
  existed before. Any agent may read it by id. This is a documented exception, not a
  namespace. Team data should be published through a namespace.

**Artifacts (library-level).** `ArtifactStore` keeps metadata in `coordination_artifacts` and
bytes behind a `BlobBackend` interface. The shipped backend is the local filesystem
(`LocalBlobBackend`). No remote or distributed backend is implemented. Every read, search,
grant, pin, and delete takes an explicit actor. Access comes from ownership or an explicit
grant. Reads re-hash the bytes and raise `ArtifactIntegrityError` on a mismatch.

The supervisor integrates with the artifact store when one is configured. A successful
step's text output is stored as an artifact (`name` and `task_id` set to the step id) and
pinned to the coordination. Its id is attached to the step result as `artifact_ids`. A
dependent step receives `artifact_refs` in its payload. The supervisor grants the chosen
worker read access just before dispatch, and a failed grant rejects that candidate. The
worker then reads through the store, which checks the grant. Outputs above the size cap stay
inline and no artifact is created.

The shared-memory hub has no generic HTTP namespace API, but artifact metadata/content and
grant/revoke routes are exposed under `/v1/artifacts*`. Both stores are wired into the
container (`container.artifacts`, `container.shared_memory`), and the supervisor uses the
artifact store.

## Budgets and cost

* Run budget: `deadline_seconds` (default 300 s, max 3600 s).
* Step budget: `max_steps`, `max_attempts_per_step`, `max_workers`.
* **Supervisor delegation budget** (`CoordinationBudget`, enforced on every coordination,
  with defaults of 64 first dispatches and 128 attempts). `max_delegations` counts steps
  dispatched to a worker for the first time. `max_attempts` counts every worker attempt,
  including failover and handoff. A refusal is recorded as `budget_exhausted` and happens
  before any executor is called. The reserved capacity slot is released. The counters are
  stored in the mission state, so a resumed mission keeps its spend.
* The generic `SupervisorAgent.coordinate` delegation budget counts dispatches and attempts;
  a custom worker executor does not report token/cost usage to that layer. Canonical runtime
  model calls use the existing `BudgetLedger`, and planning runs additionally use `PlanBudget`
  (see [`PLANNING_ENGINE.md`](PLANNING_ENGINE.md)). The all-delegated
  `execution_mode = "mission"` bridge maps only the plan time limit; review-enabled DAG execution retains the
  DAG executor's plan-budget checks for original and generated work.
* Per-step model routing is implemented through `DelegatedStep.model_policy` and the configured
  `ModelRouter`; it fails closed when no compatible route is available. It is not a dynamic
  provider-selection or agent-creation system.

## Human-in-the-loop

Delegated tasks run through `SequentialRuntime`, so tool approvals apply as they do
elsewhere. On the planning path, a step that waits for approval reports
`waiting_approval` and is not counted as a failure. The supervisor never bypasses an
approval gate.

**Approval gates for delegated steps (library-level).** A `DelegatedStep` with
`requires_approval=True` is checked before dispatch by a `DelegationApprovalGate`, which
is built on the existing `ApprovalService` and bound to a real task and session:

* No approval yet: an approval is requested, and the step is parked as `WAITING`
  (`approval_pending`). Nothing is dispatched. The mission stays `ACTIVE`, and its
  dependents are parked as `dependency_waiting`.
* Approved: the check does not spend the approval. The approval is consumed (single use)
  at the commit point, immediately before the worker runs. For an in-process attempt that
  fails before the worker starts (policy denial, rejection, `PreExecutionError`, clarification
  or handoff request), the original one-time token can reverse the consumption so a later
  identical pre-side-effect attempt can use it. A durable assignment instead retains the
  consumed approval as its authorization and clears the token at commit. Release is refused
  after expiry or after the token has been cleared; a worker that started may have had side
  effects, so its approval is not released. Attempt termination retires the token in
  memory and SQLite; a retry after a started attempt requires a fresh exact recipient
  approval rather than carrying the prior commit forward.
* Rejected, expired, cancelled, revoked, or incompatible legacy rows fail (`approval_denied`).
  A consumed exact invocation is never reused; a new invocation receives a fresh approval
  request. No gate configured fails closed (`approval_gate_missing`).

Resuming a parked mission re-checks the gate. The approval is recorded through the same
`decide` path as tool approvals, with the actor and decision reason kept.

**HTTP accepts explicit `requires_approval`.** The coordinator supplies a durable
`CoordinationGateContexts` gate and parks flagged steps before dispatch. Repeat the request
with the same `coordination_id` after the operator decision to resume. Unknown step fields
are still rejected with 400, so a client cannot set a misspelled flag and have it ignored.

## Clarification and handoff

Both signals are raised by a worker **before any external side effect**. They are
separate exception types, not `PreExecutionError` subclasses, so failover never catches
them.

* `ClarificationRequested(question)`: the step parks as `WAITING`
  (`clarification_requested`). The question is kept in the result's `error` field. A
  later resume supplies `clarification_answers={step_id: text}`. The answer is stored in
  the mission state and placed in the step payload under `clarification` when the step
  is dispatched again. Answers are limited to 2000 characters.
* `HandoffRequested(capability, reason)`: the current agent is excluded, and the next
  attempt goes to an agent with the requested capability. The retry counts against the
  attempt budget. If no agent has that capability, the step fails with `no_candidate`.

Dependents of a parked step are parked too, and they are not treated as failed.

## Durable missions, checkpoints, and resume

When a `MissionStore` is configured (the bootstrap configures one with the container
database), every coordination is a durable mission whose id is the coordination id.
The full contract is in [`RECOVERY.md`](RECOVERY.md); operator steps are in
[`RECOVERY_OPERATIONS.md`](RECOVERY_OPERATIONS.md).

* **Atomic progress.** Each state change and its checkpoint are written in one
  transaction (`commit_progress`). A crash cannot leave a state without its checkpoint.
* **Intent before effect.** A step is committed as *started* before it is dispatched.
* **Compare-and-swap.** Updates present the version they read. A stale writer is refused
  with `StaleMissionVersion` (409). A terminal mission cannot change status.
* **Versioned, validated checkpoints.** Checkpoints carry `schema_version` (current 2;
  1 is still read). Each stores a sha256 of its payload. Every read checks the checksum,
  the JSON, and, for v2, the structure: known steps, the dependency graph, and typed
  results. Any failure raises `CheckpointIntegrityError` and refuses the resume.
* **Freshness.** With `resume_max_age_seconds` set, a checkpoint older than the window
  raises `CheckpointExpiredError`.
* **Artifact references.** On resume every checkpointed artifact reference is verified.
  A missing or corrupt artifact refuses the resume and is recorded in the recovery
  history. A checkpoint with references and no artifact store is refused too.
* **Resume** (`coordinate(..., resume_mission_id=...)`) restores finished results, so they
  are not re-run. A started but unfinished **idempotent** step is re-run under a stable
  idempotency key (`idem_…`, one per mission and step). A started but unfinished
  **non-idempotent** step is recorded as `unknown_outcome` and is **not** re-executed.
* **Uncertain outcomes.** A mission that has an `unknown_outcome` step ends as
  `needs_reconciliation`, which is not terminal. It cannot be resumed until an operator
  reconciles the step (`succeeded`, `failed`, or `rerun` for idempotent steps only).
* **Worker crash.** `WorkerCrashedError` is classified apart from `worker_error`. An
  idempotent step may fail over under the same key. A non-idempotent step becomes
  `unknown_outcome`.
* **Recovery history.** Resumes, artifact-reference failures, and reconciliations are
  appended to `coordination_recovery_events` and are never rewritten.
* **Outcome.** A mission is `completed` or `failed` when it finishes, `needs_reconciliation`
  when an outcome is uncertain, and stays `active` while steps are parked.

Missions and checkpoints are removed only by `MissionStore.prune(updated_before=...)`.
Only terminal missions are eligible, and a batch is bounded by `limit`. The normal CLI
scheduler is enabled by default and prunes every 30 ticks when retention is configured
(30 days by default); a library-only `SchedulerConfig` leaves retention disabled unless
set explicitly. There is no HTTP prune route. Automatic deletion is therefore a deployment
retention-policy decision, not an operator-only action.

Testing is split and labelled. **Process-level** tests in
`tests/integration/test_mission_recovery_process.py` run a real child process that calls
`os._exit` inside a worker step, then a second process resumes from the same SQLite file.
**Simulated** unit tests in `tests/unit/test_mission_recovery_contracts.py` check validation,
planning, and reconciliation rules in process. A checkpoint records what happened. It does
not make an external side effect safe by itself.

## Evidence and consensus (library-level)

`compare_evidence` groups claims by key. Claims from the same source count once. The
result is `agreed`, `conflicting` (never resolved), or `insufficient`.

`evaluate_consensus` tallies weighted votes. It needs a quorum of distinct voters, and a
winner needs a strict supermajority of total weight (`threshold` > 0.5). The result is
`decided`, `no_quorum`, or `no_consensus`. A tie is `no_consensus`. The result names the
dissenters. Both functions are pure.

`coordinate(..., decision_policy=DecisionPolicy(...))` runs them through
`multi_agent/decision.py`: evidence validation, correlation of shared sources, conflict
detection, a bounded research round, consensus, and a verdict that sets `succeeded`. The
full lifecycle, rules, and limits are in [`MULTI_AGENT_DECISIONS.md`](MULTI_AGENT_DECISIONS.md).
Without a policy, `coordinate` behaves as before, and no consensus is claimed.

### Decisions over HTTP, DAG plans, and restart (Mission 1)

* `POST /v1/supervisor/coordinate` accepts an optional `decision_policy`. When it is absent and
  `AGENT_CORE_DECISION_ENABLED=true`, the configured defaults apply. The response reports
  `decision_status` (`evaluated` or `not_evaluated`), `consensus_validated`,
  `decision_policy_source` (`request`, `configured`, or `none`), and `decision`. The decision carries
  `decision_id`, `coordination_id`, and `trace_id`. A non-accepted decision sets `succeeded: false`
  and returns `409`.
* A mission stores its policy and the policy version with the mission state. Resume uses the
  stored policy and rejects a different policy from the caller, so the decision does not depend on
  what the caller re-sends.
* Plans (`execution_mode: dag`) accept `decision_policy`. It is stored in `goal_spec` and evaluated
  by `DagPlanExecutor` through the same `evaluate_decision`. A completed plan with a non-accepted
  decision fails with `decision_not_accepted`. A DAG plan with `review_policy` additionally stores
  the review policy and runs its generated review/revision/research lifecycle through
  `MissionService.run`; research is refused on a DAG plan without that review policy.
* Unsupported evidence, missing specialists (`no_report` for plain-text output), abstentions,
  conflicts, and dissent stay in the decision payload. Plain text is never evidence.
* Limits: research runs through the runtime's budget admission and approval gate, and fails closed
  when either refuses. Direct `coordinate_runtime` callers must supply a `DelegationApprovalGate`
  for flagged steps; the HTTP coordinator supplies its durable gate context. The HTTP path uses
  the local canonical task runtime, not external workers.

For review-enabled DAG plans, `planning/dag_review.py` is the adapter between durable
`plan_steps` rows and the supervisor checkpoint. It does not re-execute original tasks. The
review mission stores the original results, decision/review policies, and resolution trail;
`MissionService.run` and `MissionScheduler` share that lifecycle. Generated canonical tasks
use the DAG executor's budget, deadline, approval, and expect-gate handling. Terminal review
errors are mirrored to the plan, including `budget_exhausted`, cancellation, and deadline
cleanup.

## Metrics

With a `MetricsRegistry` configured, the supervisor records these counters and one
histogram, all with bounded labels:

| Metric | Labels | Meaning |
| --- | --- | --- |
| `multi_agent_coordinations_total` | `outcome` | Coordinations that finished, succeeded or failed |
| `multi_agent_delegations_total` | `state` | Step results by lifecycle state |
| `multi_agent_budget_exhausted_total` | | Refusals by the supervisor budget |
| `multi_agent_approval_holds_total` | `reason` | Gated steps held or refused |
| `multi_agent_clarifications_total` | | Steps parked for clarification |
| `multi_agent_handoffs_total` | | Handoff requests honoured |
| `multi_agent_resumes_total` | | Coordinations started by resume |
| `multi_agent_unknown_outcomes_total` | | Non-idempotent steps recorded as unknown after restart |
| `multi_agent_coordination_seconds` | | Duration histogram |

They use the existing `MetricsRegistry`, and they appear in `GET /v1/metrics` and
`GET /v1/metrics/prometheus`.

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
* Routes are default-deny in the application bootstrap (`AgentMessageBus(default_deny=True)`).
  A supervisor->worker route is granted only when an agent is loaded from the agent service
  (`SupervisorAgent.sync_workers`), which is the operator registration path. Hand-registering
  a profile does not grant a route. Workers never gain routes to each other. A bare
  `AgentMessageBus()` built outside bootstrap keeps the permissive default for backward compatibility.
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
| `default_deny`, `history_limit`, `dedupe_limit` | `AgentMessageBus(...)` | `False` (bootstrap passes `True`), 10 000, 50 000 |
| `max_delegation_depth`, `require_result_verification`, `allowed_roles` | `DelegationPolicy` | 3, `True`, all roles |

Values are constructor arguments. The API does not expose them as environment
settings in this change.

## Independent review and conflict resolution (Mission 2)

`_decide` runs a bounded loop: consensus, then an optional review round, then targeted revision of
the specialists that made a disputed claim, then consensus and review again. Reviewers run as
steps with `target_agent_id`, so a reviewer is chosen by the Supervisor and never by a worker.
A subject's own agents are excluded from review. Revision requests go only to idempotent
specialists whose latest report names a disputed key. The loop stops when the decision and review
are approved, when `max_resolution_rounds` is reached, or when a round changes nothing.

Each round is committed to the mission trail with its submissions, exclusions, and revisions.
Restart replays recorded rounds; only an interrupted, uncommitted idempotent round may be
retried under the existing recovery rules. Review policy is stored with the mission state. See
[`MULTI_AGENT_DECISIONS.md`](MULTI_AGENT_DECISIONS.md) for the rules and the acceptance matrix.

Over HTTP, `review_policy` needs a `decision_policy` and a `review_tool`. A disputed or unreviewed
decision returns `409` with `review_status` and the unresolved claim keys.

## Known gaps

See [`REMAINING_LIMITATIONS.md`](REMAINING_LIMITATIONS.md) for the full list. The main ones are
no model-assisted selection or dynamic agent creation, no distributed reviewer pool, and no
trustworthy token/cost metering from an arbitrary custom worker executor. Approval gates,
clarification/handoff, durable resume, shared memory, artifacts, consensus, and independent
review are implemented on their respective library, HTTP, durable-mission, and DAG-review paths.
The `/v1/supervisor/coordinate` request supports explicit approval gating and durable resume by
`coordination_id`; it does not provide separate operator controls to answer or hand off a
coordination-runtime step. Use the durable mission worker routes for external-worker
clarification/handoff and `/v1/approvals*` for canonical task decisions.

## Mission 5: external workers, clarifications, handoffs, approvals over HTTP

Workers are external and report over authenticated HTTP. The Supervisor records an
assignment and parks the step; it applies reports only on `run`. Handoffs are
default-deny: a worker names an allowed capability, and the Supervisor picks the
recipient. See [`MISSION_WORKERS.md`](MISSION_WORKERS.md) for the lifecycles, endpoints,
security model, and limitations.


## Peer collaboration lifecycle (Mission 4)

The collaboration engine is the existing `AgentMessageBus` with its `ConversationStore`. Nothing
else routes peer messages. The bus is wired to the store in `bootstrap.py`, so conversations and
messages persist in the same SQLite database and survive a restart.

Identity and correlation:

- **Agent identity**: the `agent_id` in a scoped token. A token without a scope cannot reach the
  route.
- **Conversation identity**: `conversation_id`, created by the supervisor, with a participant
  list, a turn budget, an optional deadline, and an optional `mission_id`.
- **Message identity**: `message_id` (idempotency key, unique per sender), `correlation_id`
  (required), and `conversation_id`.

Lifecycle: `open` (created, participants fixed) → `closed` (supervisor close, or deadline).
Closing refuses further messages and revokes artifact grants made for handoffs. Terminal
conversations are kept for audit, not deleted, and the existing `prune` deletes closed
conversations only.

Permission boundaries (per operation):

| Operation | Caller | Gate |
| --- | --- | --- |
| open or close a conversation | supervisor | scope `supervisor:coordinate`; the bus checks the caller is the supervisor |
| send a peer message | participant agent | scope `conversation:write`; the bus requires both parties to be open participants |
| read metadata or transcript | participant agent or supervisor | scope `conversation:read`; non-participants get the same `403` as a missing conversation |
| handoff | participant agent | scope `conversation:write`; recipient must be a participant; sender must be able to read each artifact |
| grant or revoke an artifact | producer agent or operator | scope `artifact:share`; the store checks the producer |
| read an artifact | producer, unexpired grantee, or operator | scope `artifact:read`; the store checks the grant and its expiry |

Internal history functions (`AgentMessageBus.history()` and `history_for()`) are not routed. The
only public read paths are the participant-checked conversation routes.

Peer-message statuses: `stored`, `denied`, `expired`, `rejected`, `duplicate`, and `undelivered`
(the last only for non-conversation routes). A refused attempt is persisted for its sender only.

Protocol note. The A2A protocol separates a conversation identifier (`contextId`) from a task
identifier and treats messages as unreliable for critical results, so results travel as artifacts
(A2A core specification, `a2a-protocol.org/latest/topics/life-of-a-task/`). Our conversations
follow the same split: a transcript for coordination and artifact references for results. We have
no task state machine on conversations. See the limitations.
