# Advanced architecture and integration map

This document is the current map of the repository's integrated control plane:
how the HTTP surface, planning, canonical task runtime, multi-agent supervisor,
reasoning graph, persistence and provider governance fit together.  It also
records the external designs that informed the advanced planning work and the
places where this repository deliberately makes a different trade-off.

## 1. System at a glance

```text
                         ┌──────────────────────────────┐
                         │  API / CLI / in-process caller│
                         └──────────────┬───────────────┘
                                        │
                       authn/authz + ownership + validation
                                        │
              ┌─────────────────────────▼─────────────────────────┐
              │                 bootstrap.Container                │
              │  (the only composition root; services are wired     │
              │   once and share one SQLite unit of work)           │
              └───────────────┬───────────────────┬───────────────┘
                              │                   │
                    ┌─────────▼─────────┐ ┌───────▼──────────┐
                    │  PlanningService  │ │  WorkflowEngine  │
                    │  plan/revise/run  │ │  persisted DAGs  │
                    └───┬───────────┬───┘ └───────┬──────────┘
                        │           │             │
             sequential │           │ dag         │ canonical tasks
                        │           │             │
              ┌─────────▼───┐ ┌─────▼──────────┐  │
              │ PlanExecutor│ │ DagPlanExecutor│  │
              │ one task    │ │ one task/step  │  │
              └─────────┬───┘ └─────┬──────────┘  │
                        └───────────┼─────────────┘
                                    ▼
                         ┌──────────────────────┐
                         │      TaskService     │
                         │ lifecycle, approvals │
                         │ retries, idempotency │
                         └──────────┬───────────┘
                                    ▼
                         ┌──────────────────────┐
                         │   SequentialRuntime  │
                         │ canonical tool gates │
                         └──────────┬───────────┘
                                    ▼
                         ┌──────────────────────┐
                         │ ToolRegistry / tools │
                         └──────────────────────┘
```

There is **one tool execution path**.  Planning, workflows and supervisor
delegation all compile work into canonical tasks; none of them calls a tool
handler directly.  Permission checks, approvals bound to exact arguments,
input/output validation, idempotency records, retries, timeouts, step
checkpoints and audit events therefore behave the same regardless of which
control-plane feature initiated the work.

The model-provider path is separate but equally governed:

```text
PlanningService / ModelTaskRunner
              │
              ▼
         ModelRouter ──► BudgetLedger (atomic reservation/commit)
              │
              ▼
      ProviderRegistry ──► mock | Anthropic | Gemini
              │
              ▼
  ModelInvocationRepository (metadata only, never credentials/prompts)
```

## 2. Package responsibilities

| Package | Owns | Deliberately does not own |
|---|---|---|
| `api/` | `/v1` routing, request ids, paging, authn/authz integration, OpenAPI | Domain decisions or tool execution |
| `permissions/` | Default-deny policy and route scopes | Persistence of approvals/grants |
| `agents/`, `sessions/` | Identity, lifecycle, grants, session deadlines | Task execution |
| `tasks/` | Canonical task contract, state machine, attempts, retries, approvals, queue, checkpoints, recovery | Tool handlers |
| `runtime/` | `SequentialRuntime` and model task runner | Planning/persistence of plans |
| `tools/` | Tool specs, registry, validation, risk, timeouts, idempotency | Authorization policy |
| `planning/` | Verified plans, DAG analysis, scheduling, step state, replanning, plan budgets, success evaluation | Tool invocation; provider SDK details |
| `reasoning/` | Goals, strategies, `TaskSpec`/`DependencyGraph`, bounded `GoalRunner`, orchestration bridge | Canonical task state |
| `workflow/` | Persisted workflow definitions and task-backed DAG dispatch | A second task runtime |
| `multi_agent/` | Capability discovery, route-authorized messages, supervisor coordination | Cross-agent private memory or unbounded delegation |
| `providers/` | Provider protocols, routing, fallback, circuit state, budget ledger, invocation accounting | Agent/task business rules |
| `memory/` | Scoped memory, BM25/local-embedding retrieval, consolidation | Hosted/neural embeddings |
| `persistence/` | SQLite handle, atomic append-only migrations, repositories | Business rules |
| `observability/` | Logs, redaction, traces, metrics, diagnostics, events/audit support | Domain state |
| `bootstrap.py` | Construction and wiring of the complete object graph | Per-request branching |

## 3. Planning data model and lifecycle

### 3.1 Two execution modes

| | `sequential` | `dag` |
|---|---|---|
| Materialization | One canonical task containing all steps | One canonical task per step |
| Ordering | Declaration order; dependencies must point backward | Topological order; forward references are valid |
| Concurrency | 1 | Bounded by plan and configured limits |
| Dependencies | Canonical task dependencies | `PlanGraph` readiness plus durable `plan_steps` |
| Resume | Canonical task checkpoint | Per-step rows plus canonical task checkpoint |
| Dynamic replanning | Not allowed; use `revise_plan` | Allowed within revision/iteration bounds |
| Delegation | Rejected | Explicit agent or capability, supervisor-mediated |

The DAG-only replanning rule is intentional.  A sequential plan is one
canonical task, so re-running a "preserved" successful portion would repeat
its external effects.  A new sequential revision is an explicit operator
action through `revise_plan`, not an automatic replay.

### 3.2 State owned by a plan

A `PlanRecord` holds the immutable revision contract and mutable execution
linkage:

- goal, structured goal document, success criteria;
- revision, strategy, verified steps and verification report;
- revision history and replanning count;
- owner/agent/session bindings and the authority bit `delegation_allowed`;
- execution mode, concurrency, deadline and plan budget;
- canonical `task_id`, pending approval, error/result/evaluation;
- timestamps used for optimistic compare-and-set writes.

Per-step state lives in `plan_steps` keyed by
`(plan_id, revision, step_id)`.  A step row carries its canonical task id,
status, output, error, attempts and a `preserved` marker.  The plan row is
therefore the **revision and control record**, while step rows are the
**execution checkpoints**.

### 3.3 Revision transitions

```text
ready ──execute──► executing ──► completed
  │                   │  │
  │                   │  ├────► waiting_approval ──resume──► executing
  │                   │  └────► retry_scheduled ──resume──► executing
  │                   └───────► failed ──replan──► ready (revision + 1)
  └────revise────► ready (revision + 1)
```

`revise_plan` replaces the whole contract for an explicit new revision.
`replan_plan` replaces only the failed/blocked subgraph.  Both write a new
revision and both preserve the original authority boundary; a replan never
re-verifies less strictly than a newly created plan.

## 4. DAG scheduling and delegation

`PlanGraph` adapts `PlanStep` to the existing
`agent_core.reasoning.graph.DependencyGraph` rather than maintaining a second
graph implementation.  It reuses cycle/missing-dependency validation,
priority ordering, resource-aware scheduling and topological ordering, and
adds read-only critical-path and failure-blast-radius analysis.

The scheduler loop is deliberately small:

1. reconcile any `RUNNING` step row with its canonical task;
2. mark descendants of failed/blocked steps blocked;
3. select a deterministic ready set (priority, declaration order, id);
4. pack it under `max_concurrent` and resource capacities;
5. execute each step through its canonical one-step task;
6. persist outcomes and refresh plan-scoped usage after the batch;
7. run independent healthy branches before attempting a best-effort replan;
8. finish with a deterministic evaluation of the persisted outcomes.

Delegation has two forms:

- `agent_id`: a specific worker; its session is separate from the caller's;
- `capability`: `SupervisorAgent` selects a healthy profile that advertises
  the capability **and** the required tool grant.

The supervisor syncs its capability registry from `AgentService`, so tool
grants are part of candidate selection rather than an after-the-fact failure.
A worker executes through the same canonical task path.  Once a worker may
have caused an external effect, the supervisor raises
`TerminalDelegationError` and does **not** fail over to another worker.  Only
preflight failures that provably executed nothing may be retried elsewhere.

## 5. Reliability invariants

The advanced planning implementation is built around the following
invariants.  Tests and module docstrings reference these names.

| Invariant | Mechanism |
|---|---|
| No unverified execution | Deterministic verifier before persistence and again at execution; target-aware checks for delegates |
| One authoritative tool path | Plans/workflows/delegation create canonical tasks; runtime owns permission, approval, validation, idempotency and retries |
| Stable identity across retry | Sequential task id and DAG per-step task ids derive from immutable `(plan, revision[, step])` identity |
| No re-run of successful DAG siblings | Per-step rows and outputs are persisted as each step completes; replanning carries them forward |
| Atomic revision/checkpoint transition | `save_with_step_runs` writes the new revision and all preserved/pending step rows in one SQLite transaction |
| No duplicate execution of an uncertain task | A `RUNNING` task without a live owner is left for explicit recovery; scheduler does not execute it again |
| Scoped recovery | Recovery selects only deterministic task ids belonging to the plan, never every running task in the process |
| Bounded autonomy | Step count, dependency count, concurrency, attempts, replanning iterations, revisions, wall-clock deadline, token/cost ceilings and scheduler rounds are bounded |
| Cost accounting survives crashes | Plan budget stores both cumulative usage and the revision baseline; resume uses the baseline plus the cumulative invocation snapshot instead of adding a delta twice |
| Authority cannot widen during replanning | `delegation_allowed` is a first-class persisted column (migration v10), and target grants are re-verified |
| Best-effort autonomy cannot strand execution | Automatic replanning catches expected and unexpected planner errors, leaves the original failed revision authoritative, and lets the plan finish with its persisted error |

### 5.1 Crash windows that are closed

1. **Task created, plan linkage not written.** Deterministic task identity is
   looked up before creation.  The existing task is validated against plan,
   revision, agent and session, then linked instead of duplicated.
2. **Step task created, `plan_steps.task_id` not written.** The DAG executor
   derives the same id and rediscovers the task.
3. **Task finished, result not linked.** Terminal task state is adopted into
   the plan/step and is not executed again.
4. **Process died while task is `RUNNING`.** Recovery closes the open attempt,
   preserves successful checkpoints, applies retry policy, and only then
   resumes the plan.  If ownership is uncertain, explicit recovery is required.
5. **New revision written, step rows not written.** Revision and step rows
   commit atomically; a reader sees either the old revision or the complete
   new revision plus preserved checkpoints.
6. **Provider usage recorded, plan budget not yet updated.** The persisted
   revision baseline plus canonical invocation rows reconstruct the total.

### 5.2 What remains impossible to guarantee

No local transaction can atomically commit a remote provider's side effect
and the local result.  If a process dies after an external system commits but
before the local checkpoint is durable, recovery needs provider-side
idempotency or operator reconciliation.  Likewise, Python tool threads cannot
be forcibly killed: cancellation and timeouts are cooperative, and a running
tool may finish after the control plane has recorded a cancellation request.
These limits are documented rather than hidden behind an "exactly once"
claim.

## 6. Persistence and migrations

| Migration | Planning-relevant content |
|---|---|
| v8 `multi_step_plans` | `plans` aggregate: goal, revision, steps, verification, history, bindings, task linkage |
| v9 `advanced_planning_state` | execution mode, concurrency, replanning count, evaluation, budget, deadline, goal spec, auto-replan; `plan_steps` table and indexes |
| v10 `plan_delegation_authority` | first-class `delegation_allowed`; read compatibility with the earlier private goal-document key |

All migrations are append-only and each DDL/version-row unit is atomic.  Plan
writes use `(id, revision, updated_at)` compare-and-set semantics.  The
revision/checkpoint writer extends that CAS into a single transaction so a
stale writer cannot overwrite a newer revision.

## 7. External research → repository decisions

### 7.1 LLMCompiler: planner, task fetching unit, executor

Source: Sehoon Kim et al., *An LLM Compiler for Parallel Function Calling*,
ICML 2024, [arXiv:2312.04511](https://arxiv.org/abs/2312.04511) and the
[paper HTML](https://arxiv.org/html/2312.04511v3).  The paper separates a
Function Calling Planner that emits a dependency DAG, a Task Fetching Unit
that dispatches ready tasks, and an Executor that runs independent tasks in
parallel; it also describes a feedback loop from executor results back to the
planner for replanning.

**Adopted:** the same three-way separation: `DeterministicPlanner` /
`ModelPlanner` + `PlanVerifier` produce the contract; `PlanGraph` and
`DagPlanExecutor` compute readiness and dispatch; canonical task runtime is
the executor.  The feedback path is `PlanReplanner`, which receives failure
information and produces a new verified revision.

**Adapted:** this repository does not stream a partially emitted DAG and does
not let the planner execute anything.  Verification is a separate
deterministic gate, and the executor is the existing governed task runtime,
not a collection of directly invoked functions.

### 7.2 Temporal: durable history, replay and idempotency

Sources: Temporal's
[Events and Event History](https://docs.temporal.io/workflow-execution/event),
[Durable Execution](https://docs.temporal.io/durable-execution) and
[Activity Definition / Idempotency](https://docs.temporal.io/activity-definition).
Temporal records scheduling, attempts, completion and failure in an
append-only history; completed activities are not re-executed during replay,
while an activity that never reports completion may be retried.  Its
guidance therefore emphasizes idempotency and stable business operation keys.

**Adopted:** durable attempt/outcome state, deterministic operation identity,
retry classification, explicit distinction between completed work and
uncertain work, and the rule that retries must be safe in the presence of
external effects.  The plan step id and revision form the stable business key
for canonical task identity.

**Adapted:** this is not Temporal-style deterministic workflow-code replay.
The scheduler is a bounded state machine over SQLite; recovery reconciles
persisted tasks and step rows.  Retryable transport/runtime failures and
non-retryable policy/contract failures are separated, and the plan's
automatic retry/replan bounds are much smaller than a general durable
workflow system.

### 7.3 LangGraph: checkpoints and successful sibling writes

Source: LangGraph's
[Checkpointers](https://docs.langchain.com/oss/python/langgraph/checkpointers)
documentation.  LangGraph checkpoints at super-step boundaries and also
persists per-node writes within an in-progress super-step.  If one node fails,
successful sibling writes are already durable and are not re-run on resume.

**Adopted:** the same distinction between a batch/round boundary and per-step
writes.  `plan_steps` is updated as each step completes, so an independent
sibling's output survives another sibling's failure.  Replanning copies those
successful rows into the new revision atomically.

**Adapted:** LangGraph checkpoints serialized graph state; this repository
checkpoints explicit domain records (plan revision, task id, step output,
error, attempts, evaluation) and delegates canonical step internals to the
task runtime.  Historical replay from an arbitrary old checkpoint is not
exposed as an execution API.

### 7.4 Design consequences

The research did not lead to copying another framework.  It led to four
local rules:

1. **Persist per unit of work, not only per batch.**
2. **Derive retry identity from business identity.**
3. **Never fail over after an uncertain external effect.**
4. **Separate plan revision from execution replay: revise deliberately,
   replay only persisted unfinished/unlinked work.**

## 8. Verification map

| Concern | Primary tests |
|---|---|
| Deterministic verification and planning API | `tests/unit/test_planning_engine.py`, `tests/unit/test_planning_api.py` |
| DAG scheduling, forwarding, resources, critical path | `tests/unit/test_advanced_planning.py` |
| Replanning, preservation, bounds, crash windows | `tests/unit/test_advanced_planning.py` |
| Supervisor delegation and no failover after execution | `tests/unit/test_multi_agent_supervisor.py` |
| Canonical runtime, approvals, retries, idempotency | `tests/unit/test_runtime.py`, `test_task_plan.py`, `test_task_retries.py`, `test_task_scheduling.py`, `test_approval_atomicity.py` |
| Migration atomicity | `tests/unit/test_planning_engine.py`, `tests/integration/test_hardening_and_security_repairs.py` |
| Workflow replay and cancellation safety | `tests/integration/test_workflow_runtime_safety.py`, `test_workflow_api_cancellation.py` |
| Route scopes and owner scoping | `tests/unit/test_authorization.py`, `tests/unit/test_planning_api.py` |
| Budget accounting/configuration | `tests/unit/test_budget_ledger_persistence.py`, `tests/unit/test_advanced_planning.py` |

## 9. Operational entry points

```bash
# Lint, type-check and full offline suite
.venv/bin/ruff check agent_core tests
.venv/bin/mypy agent_core
.venv/bin/python -m pytest tests -o addopts='' -q

# Focused planning/delegation suites
.venv/bin/python -m pytest \
  tests/unit/test_advanced_planning.py \
  tests/unit/test_planning_engine.py \
  tests/unit/test_planning_api.py \
  tests/unit/test_multi_agent_supervisor.py -q
```

The API surface for plans is documented in [`API.md`](API.md); planning
semantics and limits are in [`PLANNING_ENGINE.md`](PLANNING_ENGINE.md);
configuration is in [`CONFIGURATION.md`](CONFIGURATION.md).
