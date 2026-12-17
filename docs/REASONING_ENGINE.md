# Reasoning & Goal-Oriented Planning Engine

> `agent_core/reasoning/` and `agent_core/planning/` are distinct but
> integrated layers, not competing execution engines. The newer persisted
> `PlanningService` is the plan-generation/verification/evaluation API and
> compiles work to canonical tasks. The reasoning package supplies goal
> hierarchies, dependency analysis, strategy interfaces, and a compatibility
> bridge; both must retain the same task-runtime permission and approval gates.
> See [`PLANNING_ENGINE.md`](PLANNING_ENGINE.md) for the detailed plan lifecycle.

## Modules (`agent_core/reasoning/`)
- `models.py`: Immutable contracts (`Goal`, `TaskSpec`, `Plan`, `PlanProposal`, `EvaluationCriteria`, `TaskOutcome`, `DecisionRecord`).
- `goals.py`: `GoalManager` with parent/child goal hierarchies and TTL expiry.
- `graph.py`: `DependencyGraph` with cycle detection and topological batching.
- `planning.py` & `strategies.py`: `PlanningEngine`, `DeterministicPlanningStrategy`, `ScriptedPlanningStrategy`.
- `advanced.py`: `HierarchicalGoalPlanner` (resource-budgeted sub-goal decomposition), `ConfidenceTracker` (confidence/uncertainty scoring & replanning threshold), `ModelBackedPlanningStrategy` (uses `ModelRouter` with deterministic fallback).
- `execution.py` & `runner.py`: `PlanExecutor` and `GoalRunner` executing Goal -> Plan -> Validate -> Execute -> Evaluate -> Replan loops.
- `bridge.py`: `ThreadPoolPlanOrchestrator` and `ReasoningOrchestrationBridge` (`materialize_task` persists canonical `Task` rows into `TaskService` and emits `EventBus` events).

## Goal assessment and model plan boundaries

`GoalSpec` now carries a reproducible `GoalAssessment`: intent category,
coarse complexity, likely tool/delegation needs, and the lexical signals used.
It is a deterministic heuristic—not a confidence score, semantic guarantee,
permission decision, agent selector, or evidence that a goal is achieved.
Ambiguous goals should still use the existing clarification path.

Model-generated plans go through the existing `ModelPlanner` and `ModelRouter`.
Where the selected provider advertises structured-output support, requests
include a JSON schema; the response parser accepts only one complete document.
`ModelBackedPlanningStrategy` can return up to three structured candidate plans;
`PlanningEngine` independently checks dependency, prerequisite, resource,
parallelism, and deadline constraints, then `DecisionEngine` selects only from
valid candidates. Revision requests include bounded completed outputs, failures,
evaluation gaps, and new evidence. Fallback proposals identify the reason in
their strategy rationale rather than silently presenting themselves as model
plans. A concise rationale may be retained, but hidden chain-of-thought is
neither requested nor stored. Sequential and DAG completion both evaluate
caller-supplied acceptance checks against persisted step outputs; task success
alone is not sufficient evidence of goal success.

The architecture deliberately does **not** introduce a general autonomous
model/tool/model loop. Normal model tasks still produce proposals which pass
through existing tool permission, approval, timeout, persistence, and audit
controls. Any future iterative loop must be bounded and durable on those same
components before it is described as supported.
