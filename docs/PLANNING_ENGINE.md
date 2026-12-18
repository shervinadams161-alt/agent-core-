# Multi-Step Planning Engine

`agent_core/planning/` turns a goal into a **verified** multi-step plan — a
bounded, dependency-ordered list of tool steps — persists it, and executes it
on the canonical task runtime.  The engine is deliberately small: it adds plan
*generation*, *deterministic verification* and *revision*; it does not add a
second executor, a second permission gate or a second persistence store for
execution state.

## Why an external verifier

LLM-written plans fail in predictable ways: unknown tools, cycles and
forward dependencies, arguments that violate the tool schema, references to
steps that are not declared, more steps than the runtime will execute.  Asking
the model to check its own plan is unreliable, so the engine follows the
"propose, then verify deterministically, then repair with the exact issues"
pattern:

1. a **planner** produces candidate steps (deterministic decomposition, an
   explicit step list, or a model-generated JSON document);
2. the **verifier** checks the candidate against the live world — tool
   registry state, the agent's grants, the tool input schemas, the graph — and
   returns every issue with a stable machine code;
3. on failure the exact issues are fed back to the planner and the attempt is
   repeated up to `MAX_REPAIR_ATTEMPTS` (2) times;
4. when the budget is exhausted the result is a typed
   `PlanInvalidError` (`422`, `error.code = "plan_invalid"`) carrying the
   issues, the attempts and the transcript.  An unverified plan is **never**
   persisted and **never** executed.

A plan is re-verified when an execution is launched, so a tool disabled or a
grant revoked after the plan was created stops the plan before anything runs.

## Modules

| Module | Responsibility |
|---|---|
| `agent_core/planning/spec.py` | Contracts: `PlanStep`, `PlanRecord`, `PlanStatus`, `PlanRevisionSummary`, `VerificationIssue`, `VerificationReport`, step-array parsing (`parse_plan_steps`), limits (`MAX_PLAN_STEPS = 20`, `MAX_PLAN_REVISIONS = 2`, `MAX_REPAIR_ATTEMPTS = 2`) |
| `agent_core/planning/verifier.py` | Deterministic `PlanVerifier` (no I/O, no clock, no randomness) |
| `agent_core/planning/planner.py` | `DeterministicPlanner`, `ModelPlanner`, and the bounded `plan_with_repair` loop |
| `agent_core/planning/store.py` | `SqlitePlanStore`: whole-plan JSON documents in `plans` and per-step rows in `plan_steps` (migrations v8–v10), optimistic on `(id, revision, updated_at)` |
| `agent_core/planning/execution.py` | `PlanExecutor`: the sequential task-materialization path; delegates DAG plans to `DagPlanExecutor` |
| `agent_core/planning/dag_executor.py` | `DagPlanExecutor`: priority/resource-aware parallel batches, durable step state, failure propagation, resume, delegation and bounded auto-replanning |
| `agent_core/planning/graph.py` | `PlanGraph`: adapter over the existing reasoning `DependencyGraph` for topological order, resource batches, critical path and failure blast radius |
| `agent_core/planning/replanning.py` | `PlanReplanner`: partial re-planning of the failed subgraph while preserving successful and independent work |
| `agent_core/planning/goal.py` | Structured goal understanding, constraints, success criteria and clarification questions |
| `agent_core/planning/budget.py` | Plan-scoped token/cost/deadline guard backed by the global `BudgetLedger` |
| `agent_core/planning/evaluation.py` | Deterministic evaluation of persisted outcomes against success criteria |
| `agent_core/planning/service.py` | `PlanningService`: `propose`, `create_plan`, `get_plan`, `list_plans`, `revise_plan`, `execute_plan`, `replan_plan`, `recover_plan`, `cancel_plan` |
| `agent_core/tasks/step_gates.py` | The `expect` gate language (shared by the plan verifier, the task parser and the runtime) |
| `agent_core/tasks/plan.py` | Canonical step contract extended with optional `expect` gates |

Planning limits are configurable through the planning environment variables
documented in [`CONFIGURATION.md`](CONFIGURATION.md).

## Plan contract

A plan step is the canonical task step plus optional scheduling/delegation
metadata:

```json
{"id": "draft", "tool": "echo", "arguments": {"message": "..."},
 "depends_on": [], "expect": {"path": "message", "exists": true},
 "priority": 50, "estimated_seconds": 1.0, "resources": {"network": 1},
 "capability": "research", "agent_id": null}
```

`capability` (resolved through the existing `SupervisorAgent`) and `agent_id`
(a specific worker) are mutually exclusive.  Delegated steps are still
verified against the selected worker's live tool grants, and an agent-token
plan cannot widen its authority by delegating to another agent.

* `id` — `^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`, unique inside the plan.
* `tool` — a registered tool; must be enabled, granted to the bound agent (when
  one is bound) and the arguments must satisfy the tool's declared input
  schema.
* `depends_on` — ids of steps that must succeed first.  In `sequential` mode
  they must be declared earlier because the canonical runtime executes in
  declaration order (`dependency_order`); in `dag` mode forward references are
  accepted and `PlanGraph` computes the actual topological execution order.
* `priority` — higher values are selected first among ready steps.
* `estimated_seconds` / `resources` — used by the DAG critical-path analysis
  and resource-aware batch packing.  Resource capacity defaults to the
  largest per-step demand, so every step is individually schedulable while
  conflicting steps are serialized.
* `arguments` — a `$from` reference leaf (`{"$from": "step", "path": "a.b"}`)
  may stand wherever a value is allowed; it must name a step declared in
  `depends_on`.  During verification a reference leaf is replaced by a
  schema-conformant placeholder; at run time the runtime resolves it just
  before the permission/approval gate and the canonical tool gate validates
  the resolved arguments against the same schema (an approval is therefore
  bound to the resolved value).
* `expect` — deterministic post-condition over the step's **own** output,
  evaluated after the tool succeeded and before the step is checkpointed
  (see below).

Structural problems in the step array (not an array, empty, more than 20
steps, non-object step, unknown step key, missing tool, malformed id,
duplicate id, `depends_on` shape, self-dependency, `$from` reference to an
undeclared step, malformed `expect`) are rejected by `parse_plan_steps` as
`ValidationError` before verification; everything that depends on the graph or
the live registry is a `VerificationIssue`.

### Verification codes

| Code | Meaning |
|---|---|
| `empty_plan` | no steps |
| `too_many_steps` | more than `MAX_PLAN_STEPS` (20) |
| `duplicate_step_id` | two steps share an id |
| `unknown_dependency` | `depends_on` names a step id that does not exist |
| `self_dependency` | a step depends on itself |
| `dependency_order` | a dependency is declared *after* the step that depends on it |
| `cycle` | the dependency graph has a cycle (message names the blocked steps) |
| `unknown_tool` | the tool is not registered |
| `tool_disabled` | the tool is registered but currently disabled |
| `tool_not_granted` | the bound agent is not granted the tool |
| `invalid_arguments` | arguments violate the tool's declared input schema |

### Programmatic gates (`expect`)

`expect` is a small deterministic predicate language, plain JSON, persisted
with the step (no code execution):

* one condition object, or a non-empty array of conditions (all must hold; at
  most `MAX_CONDITIONS = 20`);
* `path` — dot/bracket path into the step output (`"a.b[0]"`, empty means the
  whole output);
* operators: `equals` (type-aware JSON equality, `true ≠ 1`), `exists`,
  `contains` (substring of a string / member of a list), `in` (member of a
  literal list), and the numeric bounds `gte` / `lte` / `gt` / `lt`.

The canonical runtime evaluates the gates in `SequentialRuntime._run_step`
after the tool succeeded and **before** the `succeeded` checkpoint is written.
A violated gate fails the step and the task with
`error.code = "expectation_failed"` and structured details
(`condition`, `path`, `operator`, `expected`, `reason`); the failure is
deterministic and is never scheduled for retry.  Unknown condition keys, empty
conditions and malformed operands are rejected when the task or plan is
parsed, so an invalid gate is never persisted or executed.

## Planning strategies

| Strategy | Behaviour |
|---|---|
| `deterministic` | Explicit `steps` are parsed and verified.  Without `steps`, the goal is split on the same explicit separators the reasoning engine uses (newline, `;`, ` then `) into a linear chain of `echo` steps (at most 20). |
| `model` | A `ModelRequest` asks a structured-output-capable routed model for one JSON-schema-constrained object `{"rationale": "...", "steps": [...]}` with available tools (enabled and, when an agent is bound, granted) and their input schemas. The response must be exactly one complete JSON object (or one fenced object with no surrounding prose), then is parsed with `parse_plan_steps`, independently verified, and repaired with exact issues up to `MAX_REPAIR_ATTEMPTS`. The rationale is a concise decision summary, not private chain-of-thought. No silent fallback: an unrepairable plan is a typed `plan_invalid` failure. |
| `auto` | The model when a router is configured; falls back to the deterministic planner **only** when the model cannot be used at all (no compatible provider / provider error / still invalid after repair).  The returned plan records which path produced it in `strategy` and `history[].rationale`. |

Model calls go through the same `ModelRouter` as every other model request
(deterministic selection, capability requirements, bounded retries, fallback
policy); the planner's response is a proposal, never a tool invocation.

## Persistence (migrations v8–v10)

`plans` (migration v8, `multi_step_plans`) stores one row per plan: `id`,
`goal`, `status`, `revision`, `strategy`, the current `steps_json`, the
`verification_json`, the `history_json` (one `PlanRevisionSummary` per
revision), the ownership/binding columns (`owner_agent_id`, `agent_id`,
`session_id`), the execution linkage (`task_id`, `pending_approval_id`,
`error`, `result`) and timestamps.  Migration v9 adds the execution mode, concurrency, replanning counters,
evaluation, plan budget, deadline, structured goal and `plan_steps` state.
Migration v10 records `delegation_allowed`, preserving the creator's authority
boundary across automatic replanning.  `SqlitePlanStore.save` is a
compare-and-set on `(id, revision, updated_at)`, so a revision write and an
executor status write cannot overwrite each other.

## Execution

`PlanExecutor.execute` uses the original sequential path for
`execution_mode = "sequential"`; DAG plans are handled by `DagPlanExecutor`.
The sequential path:

1. refuses a terminal plan (`409`) or a plan whose task is currently `running`
   (`409`);
2. resolves the agent and session (from the plan binding or the request) and
   re-verifies the steps against the live registry and the agent's grants
   (`422 plan_invalid` on failure);
3. on first execution compiles the steps into the canonical tool-plan task
   input (`{"steps": [...]}`), creates the task with
   `metadata = {plan_id, plan_revision, goal}`, enqueues it, marks the plan
   `executing` and emits `plan.started`;
4. runs (or resumes) the task through `SequentialRuntime.execute` — the same
   code path as `POST /v1/tasks/{id}/execute`;
5. evaluates caller-supplied `success_criteria_checks` against the persisted
   `task_steps` outputs with the same deterministic evaluator used by DAG
   execution; an unmet or malformed criterion fails the plan closed as
   `success_criteria_failed`, even if the task itself succeeded;
6. mirrors the task outcome into the plan: `completed` (with the task result
   `{steps_executed, outputs}` and evaluation), `failed` (with the task error,
   e.g. `expectation_failed`, or failed criteria), `waiting_approval` (with
   the pending approval id), `retry_scheduled`, or `cancelled` when a
   concurrent cancel won — emitting the matching `plan.*` event.

A `waiting_approval` plan is resumed by calling execute again after the
approval decision (the pending approval is reported while undecided); a
`retry_scheduled` task is released by an explicit execute (past its backoff).
`cancel_plan` cancels the linked non-terminal task first (its pending
approvals, proposals and not-started steps are cancelled by the canonical task
service) and then marks the plan `cancelled`.

### DAG execution (`execution_mode = "dag"`)

The DAG scheduler never invokes tools itself.  Every step is materialized as a
one-step canonical task and executed by `SequentialRuntime`, so permissions,
approvals, idempotency, retries, timeouts, checkpoints and audit behavior stay
identical to any other task.  Around that canonical path it adds:

* priority- and resource-aware batches bounded by `max_concurrent` and the
  configured planning concurrency limit;
* durable `plan_steps` rows, resume after approval/retry/restart, and
  per-step checkpoints;
* failure propagation to descendants while independent branches continue;
* capability-based delegation through `SupervisorAgent`, with explicit worker
  tool-grant checks and no failover after a worker has executed a step (which
  avoids duplicate external effects);
* plan-scoped token/cost/deadline admission backed by the global
  `BudgetLedger`;
* automatic replanning of the failed subgraph when `auto_replan = true`,
  bounded by `AGENT_CORE_PLANNING_MAX_REPLANNING_ITERATIONS` and
  `MAX_PLAN_REVISIONS`.

A step failure does not immediately stop healthy independent work: the
scheduler first runs remaining ready branches, then replans when no runnable
independent work remains.  A replan carries forward successful steps and
unaffected pending steps; descendants of the failed step are part of the
replacement set.  The result is re-verified against live registry/grant state
before execution continues.  If no valid replacement can be produced, the
original revision remains authoritative and the plan fails with its persisted
error rather than silently continuing.

## Revision

`revise_plan` replaces the step list with a new revision (`plan.revision + 1`)
and returns the plan to `ready` with `task_id = null`:

* allowed from `ready`, `failed` or `cancelled`; a plan that is executing,
  waiting for approval, retry-scheduled or `completed` → `409`;
* bounded: at most `MAX_PLAN_REVISIONS = 2` revisions after the initial one
  (`409`, `details.code = "revision_limit"`);
* the new steps may be explicit, deterministic, or model-generated with the
  optional `feedback` and the previous steps as context — the same
  verification and repair loop applies, and the history entry records the
  feedback, strategy, provider/model and repair count.

## Dynamic replanning and recovery

`replan_plan` is the explicit operator/API form of the same partial-replan
operation used automatically during DAG execution.  With `force = true` it
may also replan a plan that did not opt into `auto_replan`; it still respects
the replanning/revision bounds.  A replan never modifies a successful step and
never drops an unaffected pending branch.

`recover_plan` reconciles `plan_steps` rows left `RUNNING` by a terminated
executor with canonical task state, then resumes safe work.  A task that is
already running or whose outcome is uncertain is not executed twice.
Recovery is scoped to the plan's deterministic task ids, so it never claims
running tasks that belong to another plan or session.

### Deterministic task identity and atomic revisions

Both execution paths derive canonical task identity from immutable plan
coordinates instead of persisting a random id only after creation:

* sequential: `tsk_plan_<sha256(plan_id, revision, "plan-task")[:32]>`;
* DAG step: `tsk_plan_<sha256(plan_id, revision, step_id)[:32]>`.

`TaskService.create` accepts that id, returns the existing row for the same
request and rejects reuse for a different request.  If a process dies after
task creation but before the plan/step linkage write, the next execute or
recover call rediscovers the same task and adopts its state rather than
repeating the work.  A `RUNNING` task is left for explicit recovery instead of
being executed by a second owner.

A dynamic replan writes the new plan revision and all preserved/pending
`plan_steps` rows in one SQLite transaction (`save_with_step_runs`).  A crash
cannot therefore expose a new revision whose successful sibling checkpoints
were lost.  Plan budget rows also persist `revision_base_usage`, so
reconstructing current usage from canonical model-invocation records is
idempotent across a crash.

## API

Ten bearer routes, scoped `reasoning:read` for `GET` and `reasoning:write`
for `POST` (see [`API.md`](API.md) for the full contract):

| Method | Path |
|---|---|
| `POST` | `/v1/plans` |
| `GET` | `/v1/plans` |
| `GET` | `/v1/plans/{plan_id}` |
| `POST` | `/v1/plans/{plan_id}/execute` |
| `POST` | `/v1/plans/{plan_id}/revise` |
| `GET` | `/v1/plans/{plan_id}/graph` |
| `GET` | `/v1/plans/{plan_id}/steps` |
| `POST` | `/v1/plans/{plan_id}/replan` |
| `POST` | `/v1/plans/{plan_id}/recover` |
| `POST` | `/v1/plans/{plan_id}/cancel` |

With an agent token every plan is owner-scoped: listing returns only the
caller's plans and a foreign plan is indistinguishable from a missing one
(`404`).  `GET /v1/events?aggregate_type=plan&aggregate_id=…` is authorized
against the plan owner, and the `planning` audit category
(`GET /v1/audit?category=planning`, operator only) covers the plan events.

## Events and audit

| Event | When |
|---|---|
| `plan.created` | a verified plan is persisted (revision 1) |
| `plan.revised` | a new revision replaces the steps |
| `plan.started` | a task is materialized and execution begins |
| `plan.completed` | the plan's task succeeded |
| `plan.failed` | the plan's task failed or timed out |
| `plan.waiting_approval` | execution parked on a pending approval |
| `plan.retry_scheduled` | a transient failure scheduled a retry |
| `plan.step_started` | a DAG step started |
| `plan.step_completed` | a DAG step succeeded |
| `plan.step_failed` | a DAG step failed |
| `plan.step_blocked` | a DAG step was blocked by a failed dependency |
| `plan.evaluated` | deterministic success-criteria evaluation finished |
| `plan.replanned` | a bounded replan produced a new revision |
| `plan.cancelled` | the plan was cancelled |

The `planning` audit category groups exactly these event types; it is the
ninth audit category (`AUDIT_CATEGORIES`).

## Limits and non-goals

* plans are bounded to 20 steps, 20 dependencies per step, 20 gate conditions
  per step, 2 revisions and 2 repair attempts;
* planning is synchronous per request — there is no background planner queue;
* `sequential` execution has no automatic replan; `dag` execution replans only
  when the plan opted in (or the operator calls `replan`);
* automatic replanning is bounded and deterministic verification remains
  authoritative; a replacement can never modify a preserved successful step;
* parallel execution is available only through `execution_mode = "dag"`;
  resource constraints serialize conflicting steps even inside a batch;
* a plan's step list is immutable once persisted; every change is a new
  revision;
* `execution_mode = "mission"` requires every step to be delegated and cannot be
  replanned; its budget is limited to the time deadline (see the mission section).

## Delegated step semantics (multi-agent)

When a plan step names a capability, `DagPlanExecutor` delegates it through
`SupervisorAgent.coordinate` as a single-step graph. The plan's remaining deadline
is passed as the delegation deadline. The following outcomes are distinguished:

* A preflight failure that is retryable (nothing was materialised) fails over to
  another worker. This is a `PreExecutionError`.
* A worker that started and then failed is terminal for that step. The step is
  never re-run on another agent.
* A delegation that expired while its worker may still be running is recorded with
  error code `unknown_outcome`, not `delegation_failed`.
* A step waiting for approval is not counted as a failure.

Capability-only steps are independently selected and are **not guaranteed to use distinct
agents**. If two steps must represent independent specialists, give them distinct capabilities
or explicit `agent_id` targets. The decision layer collapses repeated outcomes from one agent
instead of counting them as two votes.

The delegation semantics are described in
[`MULTI_AGENT_ARCHITECTURE.md`](MULTI_AGENT_ARCHITECTURE.md#failure-and-recovery-rules).

## Review-enabled DAG execution

A DAG plan with `review_policy` keeps its original steps as canonical tasks. After those
steps reach a durable terminal checkpoint, `DagReviewCoordinator` preloads their outcomes and
creates or resumes a deterministic review mission through `MissionService.run`. Only the
supervisor-generated review, revision, and research steps are executed by the generated-work
executor; original successful steps are not run again. `MissionScheduler` can advance the
same mission after an operator run, and its reconciliation mirrors the mission state back to
the plan.

The plan becomes `waiting_approval` while generated work needs an approval, and resumes after
the approval is decided. Accepted decisions plus approved reviews complete the plan;
rejection, unresolved review, or another terminal review error fails it. Expect gates are
rechecked when a checkpoint is consumed. Terminal budget errors such as `budget_exhausted`
are preserved rather than replaced by `decision_not_accepted/no_quorum`. Cancellation and
deadline finalization close generated tasks and pending approvals as well as the mission.

Research on a DAG plan requires a `review_policy`; otherwise it is refused during plan
validation. DAG decision/review steps may target either a capability or an explicit
`agent_id`; the all-delegated `execution_mode = "mission"` contract still requires a
capability on every step. Generated revisions are allowed only for steps marked
`idempotent`, and a non-idempotent original step is never revised after an external effect
may have occurred.

## Mission-backed execution (`execution_mode = "mission"`)

`execution_mode = "mission"` runs an all-delegated plan as **one durable mission** through
`MissionService`, and the `MissionScheduler` is the only thing that advances it. It is an
explicit opt-in. Ordinary `sequential` and `dag` plans do not use this mission bridge; the
separate review-enabled DAG flow above uses `MissionService` only for its generated review
lifecycle.

Status: **implemented and HTTP-integrated** (create, execute, status, cancel) and
**process-tested** (SIGKILL, restart, cross-process duplicate prevention). Code:
`agent_core/planning/mission_bridge.py`.

How it works:

* **Eligibility.** Every step must name a `capability` (every step is delegated). A
  mission-mode plan with an undelegated step is refused with `validation_error`. An
  unknown tool is refused. Planning and verification are unchanged; the verifier
  still proves each capability has a live worker holding the tool grant.
* **One mission per plan revision.** Starting a plan creates its mission and a
  `plan_missions` row in one `BEGIN IMMEDIATE` transaction. Concurrent starts, in
  one process or across processes sharing a database, create exactly one mission.
  Re-executing returns the same mission.
* **Advancement.** The bridge calls `MissionService.run` once to start the mission.
  After that, the scheduler advances it. The bridge never runs a step itself.
* **Status mirror.** A mission change notifies the bridge through a mission observer
  (`MissionService.add_observer`). The bridge re-derives each step run and the plan
  status from the mission row, and writes only through the store's compare-and-set.
  The mirror is a read model. It never invents an outcome.
* **Approval.** A step whose tool requires approval goes through the mission's
  existing durable approval gate. The plan shows `waiting_approval` until the
  approval is decided. A denial fails the step; the tool body never runs.
* **Deadline.** The plan's `deadline_at` becomes the mission deadline. A plan already
  past its deadline is refused before a mission is created.
* **Cancellation.** `POST /v1/plans/{id}/cancel` on a mission plan cancels its
  mission. The mirror then records the terminal state on the plan and its steps.
* **Terminal missions close their steps.** When a mission ends, a step that has no
  recorded outcome is closed as `failed` (or `cancelled`). It is never closed as
  succeeded.

Failure semantics. A worker that reports `failed` fails its step. The mission then
fails each dependent with `dependency_failed`, so no dependent runs. A
non-idempotent step whose assignment expires is reported as an uncertain outcome
and goes to reconciliation. It is not re-run.

Not supported in mission mode:

* a mixed plan (some steps delegated, some not) is refused rather than split;
* dynamic replanning refuses mission plans, and `revise` is refused while the plan
  is `executing`, so a rewritten step list cannot orphan a running mission. A plan
  that has finished is terminal and cannot be revised either;
* the plan's token and cost budget (`max_tokens`, `max_cost_usd`) is not enforced by
  the mission path. Only the time limit is mapped to the mission deadline.

Claim boundary. The mission path gives at-least-once step dispatch, the same
guarantee as the underlying mission. It does not give exactly-once external side
effects. That requires the worker to supply an idempotency key that the external
system enforces. The research behind this choice is in
[`MISSION_WORKERS.md`](MISSION_WORKERS.md) and the Mission 4 notes: durable workflow
engines promise at-least-once activity execution, and make the activity body
responsible for idempotency (for example, Temporal's activity-retry documentation and
the Durable Workflow execution guarantees).
