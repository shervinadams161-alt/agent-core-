# Phase 5 — Goal-Oriented Intelligence and Reasoning Core

This document describes the offline-first reasoning subsystem introduced in Phase 5. The API is additive: existing `AgentConfig`, `Agent`, `Orchestrator`, and task behavior remain unchanged unless an application explicitly constructs and uses the reasoning classes.

## Scope and guarantees

The subsystem provides typed goal, plan, task, decision, evaluation, and execution records. It supports goal priority and parent/child relationships; cancellation, deadlines, and expiration; dependency and prerequisite validation; deterministic resource-aware batches; candidate-plan validation and selection; bounded retries and replanning; explicit self-evaluation; and an adapter over the existing `Orchestrator` and optional running `Agent`.

The default planner is deliberately modest. It decomposes a description only at explicit newlines, semicolons, or the word `then`. It is deterministic and makes no model/API call. This is not general natural-language understanding. Applications can inject a provider-independent `PlanningStrategy`, `Evaluator`, or `TaskHandler` for richer behavior without changing the execution contracts.

## Architecture

The components separate intent, planning, execution, and evaluation:

1. **`GoalManager`** creates immutable `Goal` records and owns their lifecycle, hierarchy, deadlines, and cancellation events. Goals transition from `ACTIVE` to `COMPLETED`, `FAILED`, `CANCELLED`, or `EXPIRED`. Cancelling or expiring a parent cascades to active descendants by default.
2. **`PlanningStrategy`** receives a `PlanningRequest` and returns one or more `PlanProposal` candidates. A strategy describes work; it does not execute it.
3. **`PlanningEngine`** validates candidate size, task dependencies, external prerequisites, resource capacity, parallelism, and estimated critical-path duration against the deadline. It rejects infeasible candidates and asks `DecisionEngine` to select among valid ones.
4. **`DependencyGraph`** detects missing edges and cycles, returns topological order, and builds deterministic batches while respecting declared resource budgets.
5. **`DecisionEngine`** selects the lowest estimated critical-path plan, then prefers fewer tasks, lower declared resource demand, and higher aggregate task priority. Each selection/evaluation decision has a rationale, confidence value, constraints, options, and timestamp. The confidence is a deterministic ranking signal, **not** a calibrated probability.
6. **`PlanExecutor`** submits ready tasks to the existing bounded `Orchestrator`. A `TaskHandler` receives a `TaskSpec` and immutable `TaskContext`, including declared dependency outputs, the effective timeout, and a cancellation event.
7. **`SelfEvaluator`** checks explicit text-output criteria. `GoalRunner` connects goal management, planning, execution, evaluation, bounded follow-up, and the optional existing `Agent` lifecycle.

```text
GoalManager -> PlanningStrategy -> PlanningEngine / DependencyGraph
                                      |                |
                                DecisionEngine     validated Plan
                                                       |
                                    Orchestrator <- PlanExecutor <- TaskHandler
                                                       |
                                      SelfEvaluator <- aggregate output
                                                       |
                                                   GoalRunner
```

`GoalRunner` does not own or shut down the supplied `Orchestrator`. The caller retains control of the shared scheduler and must call `shutdown()` when appropriate. Goal and decision histories are in-memory only; this phase does not add persistence or restart recovery.

## Minimal workflow

```python
from agent_core import AgentConfig, Orchestrator
from agent_core.reasoning import (
    EvaluationCriteria,
    GoalManager,
    GoalRunner,
    GoalStatus,
    ReasoningConfig,
)

limits = ReasoningConfig(max_parallel_tasks=4)
goals = GoalManager(limits)
goal = goals.create(
    "research; draft; review",
    priority=80,
    criteria=EvaluationCriteria(
        required_terms=("approved",),
        any_of=(("review", "audit"),),
        min_chars=5,
    ),
    ttl_seconds=300,
)
orchestrator = Orchestrator(AgentConfig(max_workers=4, default_timeout=10.0))


def handle(task, context):
    if task.id == "step-1":
        return "Research findings"
    if task.id == "step-2":
        return f"Draft based on: {context.dependency_results['step-1']}"
    return "Review complete: approved."


try:
    result = GoalRunner(goals, orchestrator, config=limits).run_goal(
        goal.id,
        handler=handle,
    )
    assert result.status == GoalStatus.COMPLETED
    print(result.output)
finally:
    orchestrator.shutdown()
```

A runnable version is in [`examples/goal_workflow.py`](../examples/goal_workflow.py). A second example, [`examples/constrained_plan.py`](../examples/constrained_plan.py), demonstrates custom alternatives and CPU-aware parallel scheduling.

## Public contracts

The package is available from `agent_core.reasoning`; the main contracts are also exported by `agent_core`:

- Goal lifecycle: `GoalManager`, `Goal`, `GoalStatus`, `EvaluationCriteria`.
- Planning: `PlanningStrategy`, `PlanningRequest`, `PlanningEngine`, `PlanProposal`, `Plan`, `PlanningContext`, `PlanValidation`, `DeterministicPlanningStrategy`, `ScriptedPlanningStrategy`.
- Dependencies/resources: `TaskSpec`, `DependencyGraph`.
- Decisions/evaluation: `DecisionEngine`, `DecisionRecord`, `Evaluator`, `SelfEvaluator`, `EvaluationResult`.
- Execution/integration: `TaskHandler`, `TaskContext`, `PlanExecutor`, `PlanExecutionResult`, `GoalRunner`, `GoalRunResult`.
- Limits and errors: `ReasoningConfig`, `PlanningError` (`agent_core.PlanningError` and `agent_core.errors.PlanningError`).

### Goals and hierarchy

`GoalManager.create(description, *, priority=50, parent_id=None, criteria=None, deadline_at=None, ttl_seconds=None, goal_id=None)` returns an immutable `Goal`. Priority is an integer from 1 through 100; larger values sort first. A child requires an existing active parent. Supply either an absolute `deadline_at` timestamp or a positive `ttl_seconds` (up to one year), not both. `expire_due()` marks overdue active goals and signals cancellation. `cancel(goal_id, cascade=True)` is idempotent for terminal goals and cascades by default.

A parent cannot complete until each direct child is `COMPLETED`. `GoalRunner.run_goal` rejects a parent that still has unfinished children; it does not automatically create or run child goals. Completed, failed, cancelled, and expired goal records remain in the manager. A manager with `max_goals` retained records rejects additional goals rather than evicting history.

### Planning and constraints

A custom strategy implements `propose(request: PlanningRequest) -> Sequence[PlanProposal]`. The engine bounds each proposal to 10,000 tasks (and each response to 100 candidates); `ReasoningConfig.max_tasks_per_plan` is the usually smaller application limit. Each task has a unique identifier, an action label, optional dependencies on other task IDs, named external prerequisites, integer resource requirements, an estimated duration, and priority.

`PlanningContext` is a snapshot containing `available_prerequisites`, `resource_capacities`, `max_parallel_tasks`, optional `deadline_at`, and `now`. A missing external prerequisite, a dependency cycle, an individual resource over-capacity request, or an estimated critical path beyond the remaining deadline makes that candidate invalid. The resulting `Plan` carries its resource-capacity snapshot and effective parallel limit; `PlanExecutor` rechecks every batch against those limits before submitting work. Tasks without declared resource requirements consume no named resource budget, but are still bounded by `max_parallel_tasks`.

`GoalRunner.run_goal(..., context=...)` accepts a snapshot or a callable returning a fresh `PlanningContext`. The callable is evaluated before initial planning and before each revision, which lets applications report changed resources or newly satisfied prerequisites. `estimated_seconds` is a planning estimate; runtime is bounded separately by task timeouts and the goal deadline.

### Decisions and evaluation

`DecisionRecord` stores the chosen option, rationale, confidence, constraints, considered options, and timestamp. `DecisionEngine.history(goal_id=...)` exposes its bounded in-memory history. A `GoalRunResult` includes only the decisions made by that run plus its plans, task outcomes/history, evaluations, revision counts, output, status, and error.

`EvaluationCriteria` applies case-insensitive substring matching: every `required_terms` entry must occur; each `any_of` group must have at least one match; no `forbidden_terms` entry may occur; and output length must meet `min_chars` (default 1). `SelfEvaluator` is deterministic. A custom `Evaluator` can implement `evaluate(output, criteria) -> EvaluationResult`.

When an explicit criterion is unmet, `GoalRunner` may request a bounded follow-up. It stops when the criteria pass or when evaluation/revision limits are reached. Follow-up is not a claim that a result is factually correct; applications requiring semantic validation should inject a suitable evaluator and define acceptance criteria accordingly.

### Revisions, failures, and cancellation

A revision carries successful task outputs forward. The planning engine removes already-completed task IDs from new proposals, so successful work is not executed again. Failed or timed-out task strategies are excluded from reconsideration unless the caller supplies new evidence or the constraint signature changes. The default deterministic strategy proposes a distinct recovery action for failed tasks; it does not retry the exact failed strategy indefinitely. Retries within a task are disabled by default and are separately bounded by `max_task_attempts`.

A task handler should periodically inspect `context.cancellation_event.is_set()` when it can cooperate. Cancelling a goal signals that event and cancels pending/running orchestrator tasks. As with the existing `Orchestrator`, Python cannot forcibly stop arbitrary running threads: a timed-out/cancelled callable may continue in a bounded detached worker, and its late result is discarded. Do not use this interface as a process-isolation or hard-kill security boundary.

## Configuration

Pass an explicit `ReasoningConfig`, or construct one from the documented `AGENT_CORE_REASONING_` environment prefix with `ReasoningConfig.from_env()`. `AgentConfig` remains the source of scheduler worker, queue, and default-timeout settings.

| Field | Environment variable | Default | Allowed range |
|---|---|---:|---:|
| `max_goals` | `AGENT_CORE_REASONING_MAX_GOALS` | 10,000 | 1–100,000 |
| `max_tasks_per_plan` | `AGENT_CORE_REASONING_MAX_TASKS_PER_PLAN` | 1,000 | 1–10,000 |
| `max_parallel_tasks` | `AGENT_CORE_REASONING_MAX_PARALLEL_TASKS` | 4 | 1–32 |
| `max_plan_revisions` | `AGENT_CORE_REASONING_MAX_PLAN_REVISIONS` | 2 | 0–10 |
| `max_evaluation_rounds` | `AGENT_CORE_REASONING_MAX_EVALUATION_ROUNDS` | 2 | 0–10 |
| `max_task_attempts` | `AGENT_CORE_REASONING_MAX_TASK_ATTEMPTS` | 1 | 1–5, includes the first attempt |
| `max_decisions` | `AGENT_CORE_REASONING_MAX_DECISIONS` | 10,000 | 1–100,000 |
| `task_timeout` | `AGENT_CORE_REASONING_TASK_TIMEOUT` | unset | finite, positive, at most 600 seconds |

Malformed or out-of-range values fail closed with `ConfigurationError`. An unset `task_timeout` uses the existing orchestrator's `default_timeout`. A configured task timeout and each goal deadline can shorten the effective execution window. Revisions count all plan changes (failure recovery and evaluation follow-up); the initial plan is revision zero.

## Validation and limitations

Run the deterministic suite without API keys or network access:

```sh
python3 -m unittest discover -v
python3 -m compileall -q agent_core tests scripts examples
python3 examples/goal_workflow.py
python3 examples/constrained_plan.py
python3 scripts/bench_phase5.py --repetitions 3 --tasks 100
```

Tests cover goal hierarchy/lifecycle, criteria, dependency cycles and long chains, resources/deadlines, alternative selection, failure recovery, preserved work, cancellation, task timeouts, evaluator follow-up, and configured bounds. The planner and evaluator are interfaces, not an autonomous general-purpose language model. No provider keys are needed by these tests or examples.
