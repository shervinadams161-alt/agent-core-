# Reasoning & Goal-Oriented Planning Engine

## Modules (`agent_core/reasoning/`)
- `models.py`: Immutable contracts (`Goal`, `TaskSpec`, `Plan`, `PlanProposal`, `EvaluationCriteria`, `TaskOutcome`, `DecisionRecord`).
- `goals.py`: `GoalManager` with parent/child goal hierarchies and TTL expiry.
- `graph.py`: `DependencyGraph` with cycle detection and topological batching.
- `planning.py` & `strategies.py`: `PlanningEngine`, `DeterministicPlanningStrategy`, `ScriptedPlanningStrategy`.
- `advanced.py`: `HierarchicalGoalPlanner` (resource-budgeted sub-goal decomposition), `ConfidenceTracker` (confidence/uncertainty scoring & replanning threshold), `ModelBackedPlanningStrategy` (uses `ModelRouter` with deterministic fallback).
- `execution.py` & `runner.py`: `PlanExecutor` and `GoalRunner` executing Goal -> Plan -> Validate -> Execute -> Evaluate -> Replan loops.
- `bridge.py`: `ThreadPoolPlanOrchestrator` and `ReasoningOrchestrationBridge` (`materialize_task` persists canonical `Task` rows into `TaskService` and emits `EventBus` events).
