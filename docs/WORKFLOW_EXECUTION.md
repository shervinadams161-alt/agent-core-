# Workflow Execution & Recovery

The canonical workflow engine (`agent_core/workflow/engine.py`) provides deterministic DAG execution with honest timeout, cancellation, and crash-recovery semantics backed by `SqliteWorkflowStore`.

## Timeout & Cancellation Semantics
- **Cooperative Execution Context (`WorkflowStepContext`)**: Step actions accepting `(outputs, ctx)` receive `cancel_event`, `deadline_monotonic`, `workflow_cancel_event`, `is_cancelled()`, and `remaining_seconds()`. Handlers must observe these signals and stop cooperatively; the engine cannot forcibly terminate arbitrary Python thread code.
- **Honest Timeout Tracking**: When a non-cooperative step exceeds `timeout_s` and its background thread does not stop within the cooperative grace window, `StepExecutionRecord` records `status="timed_out"`, `timeout_requested=True`, `cancellation_requested=True`, `cancellation_confirmed=False`, and `execution_uncertain=True`. The handler may continue running after the workflow returns, and any side effect it performs may still occur; the timeout is not a security or process-isolation boundary.
- **Late Completion Tracking**: Background threads that finish after a timeout invoke `SqliteWorkflowStore.mark_late_completion(workflow_id, step_id)`, setting `late_completion=True`.
- **Safe Retry & Compensation Suppression**: Steps marked `execution_uncertain=True` are never automatically retried. Rollback compensation of previously completed steps is suppressed (`compensation_status="suppressed_uncertain"`, `WorkflowRunResult.compensation_suppressed=True`) whenever an uncertain step may still be mutating external state.

## Persistence & Crash Recovery
- `SqliteWorkflowStore` persists full `StepExecutionRecord` state (status, attempts, timestamps, errors, idempotency keys, cancellation/timeout flags, uncertainty, compensation status, and late completion).
- On `WorkflowEngine.run(spec, resume=True)`:
  - Version mismatches (`saved["version"] != spec.version`) raise `PlanningError`.
  - Completed/checkpointed steps are skipped and their outputs restored.
  - Interrupted `"running"` steps are checked against `idempotency_key` if present; otherwise they are reconciled as `status="uncertain"` (`execution_uncertain=True`) rather than blindly re-executed.
  - Confirmed non-uncertain `"failed"` steps can be retried cleanly, and previously compensated steps (`compensation_status == "compensated"`) are never double-compensated.
