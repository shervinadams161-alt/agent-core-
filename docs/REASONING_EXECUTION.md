# Reasoning-to-Execution Integration

`ReasoningOrchestrationBridge` (`agent_core/reasoning/bridge.py`) compiles `Plan` objects into canonical `TaskService` tasks (`steps` payload) without fabricating placeholder arguments.

## Strict Schema Validation
- Every planned `TaskSpec` is mapped to a registered tool in `ToolRegistry` and checked against the agent's `allowed_tools` (raising `PermissionDeniedError` if unauthorized or `PlanningError` if unregistered).
- **No Generic Echo Fallback**: The legacy `{"message": spec.description}` fallback has been removed. Each step's arguments (`arguments_by_step[spec.id]`, or `spec.metadata["arguments"]` if provided) are validated against `ToolSpec.input_schema` via `ToolRegistry.validate(...)`.
- Only defaults explicitly declared in `input_schema.properties.<field>.default` are applied; missing required fields or invalid argument types raise `PlanningError` before execution starts.
- Dependency order and `batches` are preserved when materializing and executing plans via `SequentialRuntime`, and `GoalManager` status reflects task completion or failure.
