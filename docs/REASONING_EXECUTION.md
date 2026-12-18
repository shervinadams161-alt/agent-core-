# Reasoning-to-Execution Integration

Agent Core uses two cooperating planning layers and one canonical task runtime:

1. `agent_core/reasoning/PlanningEngine` requests one or more candidate `PlanProposal`s from a `PlanningStrategy`, validates every candidate against the current graph/resources/prerequisites/deadline, and selects from feasible candidates with `DecisionEngine`.
2. `GoalRunner` executes the selected plan through `PlanExecutor` and a `PlanOrchestrator`. It evaluates the aggregated result against explicit `EvaluationCriteria`, then completes, fails, or creates a bounded revision using observed task outcomes, completed results, evaluation gaps, refreshed context, and additional evidence.
3. `ReasoningOrchestrationBridge` maps the selected task specs into canonical `TaskService` tasks and dispatches them through Agent Core's existing `SequentialRuntime`; it does not call tools itself.
4. The separate persisted `agent_core/planning/PlanningService` generates/verifies plans for the public planning API. Its sequential and DAG executors also use the canonical task runtime and persisted step state.

## Model-backed candidate planning

`ModelBackedPlanningStrategy` calls `ModelRouter` with a provider JSON schema and requires a model advertising structured-output support. It asks for at most three alternatives with explicit strategy IDs, concise decision rationales, and typed tasks. Its bounded request includes the goal's explicit acceptance criteria, deadline/resource constraints, available prerequisites, bounded completed results, recent failures, prior revision context, and new evidence. The complete serialized prompt is capped at 24,000 characters; supporting evidence/results are trimmed deterministically before the request is refused, and output tokens are bounded/configurable.

Every response is parsed and checked again in host code; provider schema enforcement is not treated as sufficient validation. The planning engine then independently rejects candidates with invalid dependencies, missing prerequisites, resource conflicts, or estimates that exceed the deadline. The deterministic `DecisionEngine` ranks only valid alternatives by estimated critical-path duration, task count, resource demand, and priority. This is a transparent heuristic comparison, not an LLM quality guarantee or calibrated probability.

If routing/provider generation fails or the response is malformed, the strategy can use a configured fallback or its deterministic execute-and-verify proposal. The returned rationale explicitly identifies fallback and a bounded reason code. The `auto` behavior is therefore visible to callers and is still subject to the same `PlanningEngine.validate` step; a fallback proposal is not implicitly trusted.

## Strict Schema Validation at the tool boundary

- Every planned `TaskSpec` is mapped to a registered tool in `ToolRegistry` and checked against the agent's `allowed_tools` (raising `PermissionDeniedError` if unauthorized or `PlanningError` if unregistered).
- **No Generic Echo Fallback**: Each step's arguments (`arguments_by_step[spec.id]`, or `spec.metadata["arguments"]` if provided) is validated against `ToolSpec.input_schema` via `ToolRegistry.validate(...)`.
- Only defaults explicitly declared in `input_schema.properties.<field>.default` are applied; missing required fields or invalid argument types raise `PlanningError` before execution starts.
- Dependency order and plan batch constraints are validated before materialization. The canonical runtime continues to enforce task dependencies and executes tool steps sequentially within each materialized task.

## Runtime security and recovery

Model-generated plans and task specs are descriptions, not executable code. The bridge maps declared task actions to registered tools; it does not run arbitrary model-generated commands. Each actual call continues through the canonical tool schema validation, agent grant, permission, approval, timeout, idempotency, persisted checkpoint, and audit/event handling. Approval is never bypassed by planning or model output.

The reasoning package's goal/evaluation records are in-memory. Durable recovery, approval parking, step-level resume, and audit history are provided by the persisted task/planning services where used. `GoalRunner` is not itself a persistent multi-turn conversation store; embedding applications must preserve any higher-level state they need across process restarts.

## Loop boundary and limitations

The reasoning runner supports a bounded **plan → execute → evaluate → revise** cycle. On a revision, the model-backed planner sees summarized structured execution evidence and can propose alternatives; it does not receive a hidden chain-of-thought trace. This is distinct from an autonomous per-tool model → tool → observation → model loop.

Normal model tasks still call the model once per task. Tool-call proposals are persisted and gated; after an approved action the tool result is recorded for a later task/session turn, not returned to the model within that same task. No general model-directed tool feedback loop is implemented. See [`LIMITATIONS.md`](LIMITATIONS.md) for model-turn, memory, provider, and deployment boundaries.
