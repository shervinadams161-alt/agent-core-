"""Sequential task executor (Phase 1 runtime, extended in Phases 2 and 3).

Execution semantics
-------------------
1. Only a ``queued`` task may be executed.  Claiming is an atomic conditional
   update (``queued -> running``), so a second concurrent call gets
   ``duplicate_execution``.  Claiming also checks task dependencies and the
   ``not_before`` schedule.
2. Each claim opens an execution *attempt* (``task_attempts`` row).  On success
   the task moves ``running -> succeeded``; on a tool failure
   ``running -> failed``; on an unexpected exception ``running -> failed`` with
   ``error.code = "runtime_error"`` (exception details are logged, never
   stored); when the task's ``timeout_seconds`` elapses
   ``running -> timed_out``.
3. A retryable failure with attempts remaining (``max_attempts``) does **not**
   become terminal: the task is parked as ``retry_scheduled`` with an
   exponential backoff and re-enters the queue through
   :meth:`agent_core.tasks.service.TaskService.release_retry` (the worker does
   this automatically; :meth:`execute` never loops on its own).
4. Tool steps are permission-checked (default-deny).  Sensitive tools return
   ``waiting_approval`` after an approval request is recorded; the task resumes
   once the approval is approved or rejected.
5. Tool calls are bounded by the agent's ``max_tool_calls_per_task``; exceeding
   the budget fails the task with ``tool_budget_exceeded``.
6. Every tool execution is persisted *before* the next permission decision, so
   the history never claims a step that did not run.
7. Every sensitive tool invocation needs its **own** approval: an approval is
   looked up only when its stored arguments structurally equal the step's
   arguments, and a consumed approval never authorizes another invocation — it
   triggers a fresh approval request instead.
8. Cancellation is cooperative and checked at every step boundary.  A tool
   step that is already executing runs to completion and is recorded; later
   steps do not start; the task stays ``cancelled`` and the agent is released
   from ``busy``.  Running tool code is **not** interrupted (there is no
   preemption); a tool that outlives its timeout is contained instead.
9. **Phase 2:** a task whose input is ``{"prompt": "..."}`` is a *model task*.
   It is dispatched to :class:`~agent_core.runtime.model_executor.ModelTaskRunner`
   (build context -> route -> call model -> persist metadata -> gate any
   model-proposed tool calls through the same permission/approval system).
   Tool-plan tasks are unaffected.
10. **Phase 3:** tool-plan execution is driven by persisted step checkpoints
    (``task_steps``).  A step runs only when every step it depends on has
    succeeded; ``{"$from": ...}`` argument references are resolved against
    those checkpoints immediately before the permission gate; a resumed or
    retried task continues from the first unfinished step and never re-runs a
    step that already succeeded.
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..clock import Clock, SystemClock, format_iso
from ..context.builder import ContextBuilder
from ..errors import ApprovalExpiredError, ConflictError, DuplicateExecutionError, NotFoundError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..ids import execution_id as new_execution_id
from ..models import (
    AgentStatus,
    ApprovalStatus,
    StepStatus,
    Task,
    TaskStatus,
    TaskStep,
    ToolExecution,
)
from ..observability.logging import JsonLogger, get_logger
from ..observability.tracing import TraceContext, Tracer
from ..permissions.policy import check_tool_permission
from ..persistence.repositories import UnitOfWork
from ..tasks.approvals import ApprovalService
from ..tasks.plan import (
    StepPlan,
    UnresolvedReferenceError,
    is_model_task_input,
    parse_task_input,
    resolve_arguments,
)
from ..tasks.service import TaskService
from ..tasks.step_gates import evaluate_expectations
from ..tasks.steps import StepService
from ..tools.base import ToolContext, ToolResult
from ..tools.intelligence import SqliteToolIdempotencyStore, ToolHealthMonitor, ToolIdempotencyStore
from ..tools.registry import ToolRegistry
from .base import ExecutionReport
from .support import APPROVAL_REQUEST_REASONS, TERMINAL_TASK_STATUSES, RuntimeSupport

if TYPE_CHECKING:
    from .model_executor import ModelTaskRunner

# Kept as a module-level alias for backward compatibility with Phase 1 imports.
_APPROVAL_REQUEST_REASONS = APPROVAL_REQUEST_REASONS


class _StepChanged(Exception):
    """A step checkpoint changed under us (concurrent cancel); re-read state."""


class SequentialRuntime(RuntimeSupport):
    def __init__(
        self,
        uow: UnitOfWork,
        registry: ToolRegistry,
        *,
        tasks: TaskService,
        approvals: ApprovalService,
        events: EventBus,
        tracer: Tracer,
        logger: JsonLogger | None = None,
        clock: Clock | None = None,
        model_runner: ModelTaskRunner | None = None,
        steps: StepService | None = None,
        tool_idempotency: ToolIdempotencyStore | SqliteToolIdempotencyStore | None = None,
        tool_health: ToolHealthMonitor | None = None,
    ) -> None:
        resolved_clock = clock or SystemClock()
        resolved_steps = steps or StepService(uow, events=events, clock=resolved_clock)
        self._init_support(
            uow=uow,
            tasks=tasks,
            approvals=approvals,
            events=events,
            logger=logger or get_logger("agent_core.runtime"),
            clock=resolved_clock,
            steps=resolved_steps,
        )
        self._registry = registry
        self._tracer = tracer
        self._task_locks: dict[str, threading.Lock] = {}
        self._task_locks_guard = threading.Lock()
        self._context_builder = ContextBuilder(registry)
        self._model_runner = model_runner
        self._tool_idempotency = tool_idempotency
        self._tool_health = tool_health

    # -- locking ------------------------------------------------------------
    def _lock_for(self, task_id: str) -> threading.Lock:
        with self._task_locks_guard:
            lock = self._task_locks.get(task_id)
            if lock is None:
                lock = threading.Lock()
                self._task_locks[task_id] = lock
            return lock

    # -- public API ---------------------------------------------------------
    def execute(self, task_id: str, *, trace_id: str | None = None) -> ExecutionReport:
        trace = self._tracer.start_trace(trace_id)
        with trace.span("runtime.execute", task_id=task_id), self._lock_for(task_id):
            return self._enrich(self._execute_locked(task_id, trace))

    def resume_after_approval(
        self, task_id: str, *, trace_id: str | None = None
    ) -> ExecutionReport:
        """Resume a task that was waiting for an approval decision."""
        trace = self._tracer.start_trace(trace_id)
        with trace.span("runtime.resume", task_id=task_id), self._lock_for(task_id):
            return self._enrich(self._resume_locked(task_id, trace))

    def cancel(
        self, task_id: str, *, reason: str | None = None, trace_id: str | None = None
    ) -> Task:
        return self._tasks.cancel(task_id, reason=reason, actor="operator", trace_id=trace_id)

    def _enrich(self, report: ExecutionReport) -> ExecutionReport:
        """Attach attempt / step / retry metadata read from persisted state."""
        task = report.task
        steps: list[dict[str, Any]] = []
        if self._steps is not None and not is_model_task_input(task.input):
            steps = [step.to_dict() for step in self._steps.list(task.id)]
        return replace(
            report,
            attempt=task.attempt,
            steps=steps,
            next_attempt_at=format_iso(task.next_attempt_at),
        )

    # -- internals ----------------------------------------------------------
    def _execute_locked(self, task_id: str, trace: TraceContext) -> ExecutionReport:
        task = self._tasks.get(task_id)
        if task.status is TaskStatus.WAITING_APPROVAL:
            # Idempotent: report the pending approval, or resume if it was decided.
            pending = self._approvals.pending_for_task(task_id)
            if pending is not None:
                return ExecutionReport(task=task, completed=False, pending_approval_id=pending.id)
            return self._resume_locked(task_id, trace)
        if task.status in TERMINAL_TASK_STATUSES:
            raise DuplicateExecutionError(
                f"task {task_id} is already terminal ({task.status.value})",
                details={"task_id": task_id, "status": task.status.value},
            )

        with trace.span("task.claim", task_id=task_id):
            claimed = self._tasks.claim_for_execution(task_id, trace_id=trace.trace_id)
            self._tasks.begin_attempt(task_id, trace_id=trace.trace_id)

        self._set_agent_status(
            claimed.agent_id,
            AgentStatus.BUSY,
            trace_id=trace.trace_id,
            reason=f"executing task {claimed.id}",
        )
        try:
            return self._run_task(claimed.id, trace)
        except Exception as exc:
            return self._fail_unexpected(claimed.id, exc, trace)

    def _resume_locked(self, task_id: str, trace: TraceContext) -> ExecutionReport:
        task = self._tasks.get(task_id)
        if task.status is not TaskStatus.WAITING_APPROVAL:
            raise DuplicateExecutionError(
                f"task {task_id} is not waiting for approval (status={task.status.value})",
                details={"task_id": task_id, "status": task.status.value},
            )
        pending = self._approvals.pending_for_task(task_id)
        if pending is not None:
            return ExecutionReport(task=task, completed=False, pending_approval_id=pending.id)
        if is_model_task_input(task.input):
            return self._resume_model_task(task, trace)
        # Refuse to resume when the task has nothing left to execute: for
        # example after an approval rejection on the final step.  Allowing it
        # would only produce a second, misleading failure.
        try:
            plan = parse_task_input(task.input)
        except Exception:  # invalid plan: let the executor fail it explicitly
            plan = []
        if plan and self._steps is not None:
            self._steps.ensure_for_task(task, plan, trace_id=trace.trace_id)
            if not self._steps.has_open_steps(task_id):
                raise DuplicateExecutionError(
                    f"task {task_id} has no remaining steps to resume",
                    details={
                        "task_id": task_id,
                        "steps": len(plan),
                        "tool_calls": task.tool_calls,
                    },
                )
        with trace.span("task.resume", task_id=task_id):
            self._tasks.resume_from_approval(task_id, trace_id=trace.trace_id)
        self._set_agent_status(
            task.agent_id,
            AgentStatus.BUSY,
            trace_id=trace.trace_id,
            reason=f"resuming task {task_id}",
        )
        try:
            return self._run_plan(task_id, trace)
        except Exception as exc:
            return self._fail_unexpected(task_id, exc, trace)

    def _resume_model_task(self, task: Task, trace: TraceContext) -> ExecutionReport:
        if self._model_runner is None:
            raise DuplicateExecutionError(
                f"task {task.id} is a model task but no model runtime is configured",
                details={"task_id": task.id},
            )
        with trace.span("task.resume", task_id=task.id):
            self._tasks.resume_from_approval(task.id, trace_id=trace.trace_id)
        self._set_agent_status(
            task.agent_id,
            AgentStatus.BUSY,
            trace_id=trace.trace_id,
            reason=f"resuming model task {task.id}",
        )
        try:
            return self._model_runner.continue_task(task.id, trace)
        except Exception as exc:
            return self._fail_unexpected(task.id, exc, trace)

    def _run_task(self, task_id: str, trace: TraceContext) -> ExecutionReport:
        """Dispatch to the model runner for model tasks, else the tool-plan runner."""
        task = self._tasks.get(task_id)
        if is_model_task_input(task.input):
            if self._model_runner is None:
                return self._finish_failure(
                    task,
                    [],
                    code="model_runtime_unavailable",
                    message="task requires a model runtime but none is configured",
                    reason="no model runtime configured",
                    trace_id=trace.trace_id,
                )
            return self._model_runner.run_task(task_id, trace)
        return self._run_plan(task_id, trace)

    def _fail_unexpected(
        self, task_id: str, exc: Exception, trace: TraceContext
    ) -> ExecutionReport:
        self._log.error(
            "runtime.unexpected_error",
            task_id=task_id,
            error_type=type(exc).__name__,
            trace_id=trace.trace_id,
        )
        try:
            current = self._tasks.get(task_id)
            if current.status is TaskStatus.RUNNING:
                return self._finish_failure(
                    current,
                    [],
                    code="runtime_error",
                    message="unexpected runtime error",
                    reason="unexpected runtime error",
                    trace_id=trace.trace_id,
                )
            self._release_agent_after_task(current, trace_id=trace.trace_id)
            return ExecutionReport(task=current, completed=False)
        except ConflictError:
            failed = self._tasks.get(task_id)
            self._release_agent_after_task(failed, trace_id=trace.trace_id)
            return ExecutionReport(task=failed, completed=False)

    # -- tool-plan execution ---------------------------------------------------
    def _run_plan(self, task_id: str, trace: TraceContext) -> ExecutionReport:
        trace_id = trace.trace_id
        task = self._tasks.get(task_id)
        try:
            plan = parse_task_input(task.input)
        except Exception as exc:  # plan was validated at creation; defensive only
            self._log.error("runtime.invalid_plan", task_id=task_id, error=str(exc))
            return self._finish_failure(
                task,
                [],
                code="invalid_task_plan",
                message="task input is not a valid execution plan",
                reason="invalid task plan",
                trace_id=trace_id,
            )
        if self._steps is None:  # pragma: no cover - always wired by the constructor
            raise NotFoundError("step service is not configured")
        self._steps.ensure_for_task(task, plan, trace_id=trace_id)
        gates = {index: step.expect for index, step in enumerate(plan) if step.expect}
        deadline = self._deadline_for(task)

        executed: list[dict[str, Any]] = []
        while True:
            task = self._tasks.get(task_id)
            if task.status in TERMINAL_TASK_STATUSES or task.status is TaskStatus.WAITING_APPROVAL:
                if task.status in TERMINAL_TASK_STATUSES:
                    # e.g. cancelled while this execution was running: stop
                    # before the next step and release the agent.
                    self._release_agent_after_task(task, trace_id=trace_id)
                return ExecutionReport(task=task, completed=False, tool_executions=executed)

            step = self._steps.next_ready(task_id)
            if step is None:
                break
            try:
                outcome = self._run_step(
                    task, step, executed, trace, deadline, gates.get(step.position, ())
                )
            except _StepChanged:
                continue
            if outcome is not None:
                return outcome

        steps = self._steps.list(task_id)
        incomplete = [s.position for s in steps if s.status is not StepStatus.SUCCEEDED]
        if incomplete:
            stale = [s.position for s in steps if s.status is StepStatus.RUNNING]
            message = (
                "a step was left running by another executor; recover the task before executing it"
                if stale
                else "plan finished without every step succeeding"
            )
            return self._finish_failure(
                task,
                executed,
                code="incomplete_plan",
                message=message,
                reason=f"step(s) {incomplete} did not succeed",
                trace_id=trace_id,
            )
        return self._finalize(
            task_id,
            TaskStatus.SUCCEEDED,
            executed=executed,
            reason="all steps completed",
            result={
                "steps_executed": len(steps),
                "outputs": [step.output for step in steps],
            },
            error=None,
            trace_id=trace_id,
        )

    @staticmethod
    def _idempotency_key(
        agent_id: str, task_id: str, step: TaskStep, arguments: dict[str, Any]
    ) -> str:
        """Stable idempotency scope for one tool step invocation.

        The key binds the *resolved* arguments, not only the step position, so
        a cached result is reused only when the exact same invocation is
        repeated (same agent, task, step and tool with identical arguments).
        Arguments that cannot be JSON-encoded fall back to their ``repr``, so
        the key is always deterministic for equal inputs.
        """
        try:
            canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=str)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            canonical = repr(arguments)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        return f"{agent_id}:{task_id}:{step.position}:{step.tool}:{digest}"

    def _run_step(
        self,
        task: Task,
        step: TaskStep,
        executed: list[dict[str, Any]],
        trace: TraceContext,
        deadline: datetime | None,
        expect: tuple[dict[str, Any], ...] = (),
    ) -> ExecutionReport | None:
        """Run one step.  Returns a report when execution must stop, else ``None``."""
        trace_id = trace.trace_id
        index = step.position
        steps = self._steps
        if steps is None:  # pragma: no cover - always wired by the constructor
            raise NotFoundError("step service is not configured")
        agent = self._uow.agents.get(task.agent_id)
        session = self._uow.sessions.get(task.session_id)
        if agent is None or session is None:
            raise NotFoundError("agent or session vanished during execution")

        # Resolve argument references against the checkpointed outputs of this
        # step's dependencies.  The resolved arguments are what the permission
        # and approval gate sees, so a reference can never smuggle different
        # values past an approval bound to other arguments.
        try:
            arguments = resolve_arguments(step.arguments, steps.outputs(task.id))
        except UnresolvedReferenceError as exc:
            self._fail_step(step, {"code": exc.code, "message": exc.message}, trace_id)
            return self._finish_failure(
                task,
                executed,
                code=exc.code,
                message=exc.message,
                reason=f"step {index}: unresolved argument reference",
                trace_id=trace_id,
                error_details=exc.details,
            )

        if not self._registry.has(step.tool):
            self._fail_step(
                step, {"code": "tool_not_found", "message": f"tool {step.tool} not found"}, trace_id
            )
            return self._finish_failure(
                task,
                executed,
                code="tool_not_found",
                message=f"tool not registered: {step.tool}",
                reason=f"step {index}: tool not found",
                trace_id=trace_id,
            )
        spec = self._registry.spec(step.tool)

        # Approvals are bound to exact arguments: only an approval stored
        # for this step's argument set is even considered.  An approval
        # for another argument set is never returned, so it can never
        # authorize this invocation.
        approval = (
            self._approvals.latest_for_task_tool(task.id, step.tool, arguments=arguments)
            if spec.requires_approval
            else None
        )
        decision = check_tool_permission(
            agent,
            spec,
            task_id=task.id,
            session_id=session.id,
            arguments=arguments,
            approval=approval,
            now=self._clock.now(),
        )

        if not decision.allowed:
            if decision.reason in APPROVAL_REQUEST_REASONS:
                # Sensitive + granted, but no usable approval yet:
                #  * approval_required        - none exists
                #  * approval_consumed        - a previous invocation used it;
                #                               a fresh approval is requested
                #  * approval_arguments_mismatch - approval was for other args
                report = self._park_for_approval(
                    task,
                    agent,
                    session,
                    step.tool,
                    arguments,
                    risk=spec.risk.value,
                    trace_id=trace_id,
                    executed=executed,
                )
                if (
                    report.task.status is TaskStatus.WAITING_APPROVAL
                    and report.pending_approval_id is not None
                ):
                    steps.mark_awaiting_approval(
                        step, approval_id=report.pending_approval_id, trace_id=trace_id
                    )
                return report
            self._record_denied(
                task, agent, session, step.tool, arguments, decision.reason, trace_id
            )
            self._fail_step(
                step,
                {"code": "permission_denied", "message": f"permission denied: {decision.reason}"},
                trace_id,
            )
            return self._finish_failure(
                task,
                executed,
                code="permission_denied",
                message=f"permission denied for tool {step.tool}: {decision.reason}",
                reason=f"step {index}: permission denied ({decision.reason})",
                trace_id=trace_id,
            )

        if agent.status is not AgentStatus.BUSY:
            # The agent was paused/suspended after the task was queued.
            self._record_denied(
                task,
                agent,
                session,
                step.tool,
                arguments,
                f"agent_{agent.status.value}",
                trace_id,
            )
            self._fail_step(
                step,
                {"code": "agent_unavailable", "message": f"agent is {agent.status.value}"},
                trace_id,
            )
            return self._finish_failure(
                task,
                executed,
                code="agent_unavailable",
                message=f"agent is {agent.status.value}",
                reason=f"step {index}: agent is {agent.status.value}",
                trace_id=trace_id,
            )

        if task.tool_calls >= agent.max_tool_calls_per_task:
            self._fail_step(
                step,
                {"code": "tool_budget_exceeded", "message": "tool call budget exhausted"},
                trace_id,
            )
            return self._finish_failure(
                task,
                executed,
                code="tool_budget_exceeded",
                message="agent tool call budget exhausted for this task",
                reason="tool call budget exceeded",
                trace_id=trace_id,
            )

        remaining = self._remaining_seconds(deadline)
        if remaining is not None and remaining <= 0:
            return self._finish_timeout(
                task,
                executed,
                trace_id=trace_id,
                reason=f"task exceeded its {task.timeout_seconds}s timeout before step {index}",
            )

        try:
            running = steps.start(step, attempt=task.attempt, trace_id=trace_id)
        except ConflictError as exc:
            raise _StepChanged from exc

        # Build the execution context (structural Phase 1 context).
        self._context_builder.build(agent=agent, session=session, task=task, trace_id=trace_id)
        tool_context = ToolContext(
            task_id=task.id,
            agent_id=agent.id,
            session_id=session.id,
            trace_id=trace_id,
        )
        timeouts = [
            value
            for value in (self._registry.effective_timeout(step.tool), remaining)
            if value is not None
        ]
        if self._tool_health is not None and not self._tool_health.is_healthy(step.tool):
            self._fail_step(
                step,
                {"code": "tool_unhealthy", "message": f"tool {step.tool} is marked unhealthy"},
                trace_id,
            )
            return self._finish_failure(
                task,
                executed,
                code="tool_unhealthy",
                message=f"tool {step.tool} is unhealthy",
                reason=f"step {index}: tool unhealthy",
                trace_id=trace_id,
            )

        approval_id = (
            approval.id
            if approval is not None and approval.status is ApprovalStatus.APPROVED
            else None
        )
        if approval_id is not None:
            try:
                # Consume at the invocation commit point, before a cache hit or registry
                # call can produce an effect.  A crash can then only require a fresh
                # approval, never replay the old one.
                self._approvals.consume(approval_id)
            except (ConflictError, ApprovalExpiredError) as exc:
                self._fail_step(
                    running,
                    {"code": "approval_unavailable", "message": str(exc)},
                    trace_id,
                )
                return self._finish_failure(
                    task,
                    executed,
                    code="approval_unavailable",
                    message="approval is no longer usable",
                    reason=f"step {index}: approval could not be consumed",
                    trace_id=trace_id,
                )

        idem_key = self._idempotency_key(agent.id, task.id, step, arguments)
        idem_hit = False
        cached_result: Any = None
        if self._tool_idempotency is not None:
            idem_hit, cached_result = self._tool_idempotency.get(idem_key)

        if idem_hit and isinstance(cached_result, dict):
            result = ToolResult(
                ok=bool(cached_result.get("ok", True)),
                output=cached_result.get("output"),
                error=cached_result.get("error"),
            )
            duration_ms = 0.0
        else:
            execution_capability = (
                self._registry._grant_execution(step.tool) if approval_id is not None else None
            )
            with trace.span("tool.execute", tool=step.tool, step=index):
                result, duration_ms = self._registry.execute(
                    step.tool,
                    arguments,
                    tool_context,
                    timeout_seconds=min(timeouts) if timeouts else None,
                    execution_capability=execution_capability,
                )
            if self._tool_health is not None:
                self._tool_health.record(
                    step.tool, succeeded=result.ok, latency_ms=float(duration_ms)
                )
            if result.ok and self._tool_idempotency is not None:
                if isinstance(self._tool_idempotency, SqliteToolIdempotencyStore):
                    self._tool_idempotency.put(idem_key, result.to_dict(), tool_name=step.tool)
                else:
                    self._tool_idempotency.put(idem_key, result.to_dict())

        execution = ToolExecution(
            id=new_execution_id(),
            task_id=task.id,
            agent_id=agent.id,
            tool_name=step.tool,
            arguments=arguments,
            ok=result.ok,
            output=result.output,
            error=result.error,
            duration_ms=duration_ms,
            approval_id=approval_id,
            trace_id=trace_id,
            created_at=self._clock.now(),
        )
        self._uow.executions.add(execution)
        executed.append(execution.to_dict())
        self._events.emit(
            Event(
                event_type=EventType.TOOL_EXECUTED,
                aggregate_type="task",
                aggregate_id=task.id,
                payload={
                    "tool": step.tool,
                    "ok": result.ok,
                    "duration_ms": round(duration_ms, 3),
                    "agent_id": agent.id,
                    "step": index,
                    "attempt": task.attempt,
                    "approval_id": approval_id,
                },
                trace_id=trace_id,
                occurred_at=self._clock.now(),
            )
        )

        if not result.ok:
            error = result.error or {}
            try:
                steps.fail(
                    running,
                    error=error,
                    execution_id=execution.id,
                    approval_id=approval_id,
                    trace_id=trace_id,
                )
            except ConflictError as exc:
                raise _StepChanged from exc
            # The invocation commit consumed the approval before the tool ran;
            # a failed tool still requires a fresh approval on retry.
            if error.get("code") == "tool_timeout" and self._deadline_passed(deadline):
                return self._finish_timeout(
                    task,
                    executed,
                    trace_id=trace_id,
                    reason=f"task exceeded its {task.timeout_seconds}s timeout during step {index}",
                )
            return self._finish_failure(
                task,
                executed,
                code=str(error.get("code", "tool_error")),
                message=str(error.get("message", "tool execution failed")),
                reason=f"step {index}: tool {step.tool} failed",
                trace_id=trace_id,
                error_details=error.get("details")
                if isinstance(error.get("details"), dict)
                else None,
            )

        if expect:
            # Programmatic gate: the step's output must satisfy the declared
            # expectations before the checkpoint is written.  A violated gate
            # is a deterministic failure (never retried automatically).
            violation = evaluate_expectations(expect, result.output)
            if violation is not None:
                gate_error = violation.to_error()
                try:
                    steps.fail(
                        running,
                        error=gate_error,
                        execution_id=execution.id,
                        approval_id=approval_id,
                        trace_id=trace_id,
                    )
                except ConflictError as exc:
                    raise _StepChanged from exc
                self._tasks.mark_tool_call(task.id, 1)
                return self._finish_failure(
                    task,
                    executed,
                    code=gate_error["code"],
                    message=gate_error["message"],
                    reason=f"step {index}: output failed its expectation gate",
                    trace_id=trace_id,
                    error_details=gate_error["details"],
                )

        try:
            steps.succeed(
                running,
                output=result.output,
                execution_id=execution.id,
                approval_id=approval_id,
                trace_id=trace_id,
            )
        except ConflictError as exc:
            raise _StepChanged from exc
        self._tasks.mark_tool_call(task.id, 1)
        return None

    # -- step helpers ----------------------------------------------------------
    def _fail_step(self, step: TaskStep, error: dict[str, Any], trace_id: str) -> None:
        """Fail a step that never started (denied, unknown tool, bad reference)."""
        steps = self._steps
        if steps is None:  # pragma: no cover - always wired
            return
        try:
            steps.fail(step, error=error, trace_id=trace_id)
        except ConflictError as exc:
            raise _StepChanged from exc

    def _deadline_passed(self, deadline: datetime | None) -> bool:
        remaining = self._remaining_seconds(deadline)
        return remaining is not None and remaining <= 0


__all__ = ["SequentialRuntime", "StepPlan"]
