# Task Orchestration & Workflow Engine

## Unified Execution Model
- **Canonical Persistence**: `TaskService`, `TaskQueue`, `StepService`, `ApprovalService`, and `TaskWorker` (`agent_core/tasks/`, `agent_core/runtime/`) remain the durable SQLite-backed task engine.
- **DAG Workflow Engine (`agent_core/workflow/`)**:
  - `WorkflowSpec`, `WorkflowStep`, `Condition`, `Compensation`, and `plan_to_workflow()` (compiles a `Reasoning` `Plan` directly into a `WorkflowSpec`).
  - `WorkflowEngine`: parallel execution via `ThreadPoolExecutor`, priority scheduling, conditional branching/skipping, idempotency cache, checkpoint resumption, deadline enforcement, and reverse-order compensation/rollback on failure.
