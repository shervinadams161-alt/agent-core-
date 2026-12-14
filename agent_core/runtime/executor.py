"""Sequential task executor (Phase 1 runtime).

Execution semantics
-------------------
1. Only a ``queued`` task may be executed.  Claiming is an atomic conditional
   update (``queued -> running``), so a second concurrent call gets
   ``duplicate_execution``.
2. On success the task moves ``running -> succeeded``; on a tool failure
   ``running -> failed``; on an unexpected exception ``running -> failed`` with
   ``error.code = "runtime_error"`` (exception details are logged, never stored).
3. Tool steps are permission-checked (default-deny).  Sensitive tools return
   ``waiting_approval`` after an approval request is recorded; the task resumes
   once the approval is approved or rejected.
4. Tool calls are bounded by the agent's ``max_tool_calls_per_task``; exceeding
   the budget fails the task with ``tool_budget_exceeded``.
5. Every tool execution is persisted *before* the next permission decision, so
   the history never claims a step that did not run.
6. Every sensitive tool invocation needs its **own** approval: an approval is
   looked up only when its stored arguments structurally equal the step's
   arguments, and a consumed approval never authorizes another invocation — it
   triggers a fresh approval request instead.
7. Cancellation is cooperative and checked at every step boundary.  A tool
   step that is already executing runs to completion and is recorded; later
   steps do not start; the task stays ``cancelled`` and the agent is released
   from ``busy``.  Running tool code is **not** interrupted (there is no
   preemption in Phase 1).
"""

from __future__ import annotations

import threading
from typing import Any

from ..clock import Clock, SystemClock
from ..context.builder import ContextBuilder
from ..errors import ConflictError, DuplicateExecutionError, NotFoundError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..ids import execution_id as new_execution_id
from ..lifecycle.machines import agent_machine
from ..models import (
    Agent,
    AgentStatus,
    ApprovalStatus,
    Session,
    Task,
    TaskStatus,
    ToolExecution,
)
from ..observability.logging import JsonLogger, get_logger
from ..observability.tracing import TraceContext, Tracer
from ..permissions.policy import check_tool_permission
from ..persistence.repositories import UnitOfWork
from ..tasks.approvals import ApprovalService
from ..tasks.plan import parse_task_input
from ..tasks.service import TaskService
from ..tools.base import ToolContext
from ..tools.registry import ToolRegistry
from .base import ExecutionReport

TERMINAL_TASK_STATUSES = frozenset(
    {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.TIMED_OUT}
)
# Policy reasons that mean "a (fresh) operator approval may unblock this step".
# Rejected / expired / cancelled approvals are deliberately NOT here: they are
# hard denials for the current invocation.
_APPROVAL_REQUEST_REASONS = frozenset(
    {"approval_required", "approval_consumed", "approval_arguments_mismatch"}
)


class SequentialRuntime:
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
    ) -> None:
        self._uow = uow
        self._registry = registry
        self._tasks = tasks
        self._approvals = approvals
        self._events = events
        self._tracer = tracer
        self._log = logger or get_logger("agent_core.runtime")
        self._clock = clock or SystemClock()
        self._task_locks: dict[str, threading.Lock] = {}
        self._task_locks_guard = threading.Lock()
        self._context_builder = ContextBuilder(registry)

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
            return self._execute_locked(task_id, trace)

    def resume_after_approval(
        self, task_id: str, *, trace_id: str | None = None
    ) -> ExecutionReport:
        """Resume a task that was waiting for an approval decision."""
        trace = self._tracer.start_trace(trace_id)
        with trace.span("runtime.resume", task_id=task_id), self._lock_for(task_id):
            return self._resume_locked(task_id, trace)

    def cancel(
        self, task_id: str, *, reason: str | None = None, trace_id: str | None = None
    ) -> Task:
        return self._tasks.cancel(task_id, reason=reason, actor="operator", trace_id=trace_id)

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

        self._set_agent_status(
            claimed.agent_id,
            AgentStatus.BUSY,
            trace_id=trace.trace_id,
            reason=f"executing task {claimed.id}",
        )
        try:
            return self._run_plan(claimed.id, trace)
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
        # Refuse to resume when the task has nothing left to execute: for
        # example after an approval rejection on the final step.  Allowing it
        # would only produce a second, misleading failure.
        try:
            steps = parse_task_input(task.input)
        except Exception:  # invalid plan: let the executor fail it explicitly
            steps = []
        if steps and task.tool_calls >= len(steps):
            raise DuplicateExecutionError(
                f"task {task_id} has no remaining steps to resume",
                details={
                    "task_id": task_id,
                    "steps": len(steps),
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
                failed = self._tasks.transition(
                    task_id,
                    TaskStatus.FAILED,
                    reason="unexpected runtime error",
                    actor="runtime",
                    error={"code": "runtime_error", "message": "unexpected runtime error"},
                    trace_id=trace.trace_id,
                )
            else:
                failed = current
        except ConflictError:
            failed = self._tasks.get(task_id)
        self._release_agent_after_task(failed, trace_id=trace.trace_id)
        return ExecutionReport(task=failed, completed=False)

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

        executed: list[dict[str, Any]] = []
        # Resume offset: every successfully executed step increments tool_calls
        # by exactly one, so a task resuming from ``waiting_approval`` continues
        # at the step that parked instead of re-running completed steps.
        task = self._tasks.get(task_id)
        start_index = task.tool_calls
        for index, step in enumerate(plan):
            if index < start_index:
                continue
            task = self._tasks.get(task_id)
            if task.status in TERMINAL_TASK_STATUSES or task.status is TaskStatus.WAITING_APPROVAL:
                if task.status in TERMINAL_TASK_STATUSES:
                    # e.g. cancelled while this execution was running: stop
                    # before the next step and release the agent.
                    self._release_agent_after_task(task, trace_id=trace_id)
                return ExecutionReport(task=task, completed=False, tool_executions=executed)

            agent = self._uow.agents.get(task.agent_id)
            session = self._uow.sessions.get(task.session_id)
            if agent is None or session is None:
                raise NotFoundError("agent or session vanished during execution")

            if not self._registry.has(step.tool):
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
                self._approvals.latest_for_task_tool(task_id, step.tool, arguments=step.arguments)
                if spec.sensitive
                else None
            )
            decision = check_tool_permission(
                agent, spec, task_id=task_id, arguments=step.arguments, approval=approval
            )

            if not decision.allowed:
                if decision.reason in _APPROVAL_REQUEST_REASONS:
                    # Sensitive + granted, but no usable approval yet:
                    #  * approval_required        - none exists
                    #  * approval_consumed        - a previous invocation used it;
                    #                               a fresh approval is requested
                    #  * approval_arguments_mismatch - approval was for other args
                    return self._park_for_approval(
                        task,
                        agent,
                        session,
                        step,
                        trace_id=trace_id,
                        executed=executed,
                    )
                self._record_denied(
                    task, agent, session, step.tool, step.arguments, decision.reason, trace_id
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
                    step.arguments,
                    f"agent_{agent.status.value}",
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
                return self._finish_failure(
                    task,
                    executed,
                    code="tool_budget_exceeded",
                    message="agent tool call budget exhausted for this task",
                    reason="tool call budget exceeded",
                    trace_id=trace_id,
                )

            # Build the execution context (structural Phase 1 context).
            self._context_builder.build(agent=agent, session=session, task=task, trace_id=trace_id)
            tool_context = ToolContext(
                task_id=task.id,
                agent_id=agent.id,
                session_id=session.id,
                trace_id=trace_id,
            )
            with trace.span("tool.execute", tool=step.tool, step=index):
                result, duration_ms = self._registry.execute(
                    step.tool, step.arguments, tool_context
                )

            execution = ToolExecution(
                id=new_execution_id(),
                task_id=task.id,
                agent_id=agent.id,
                tool_name=step.tool,
                arguments=step.arguments,
                ok=result.ok,
                output=result.output,
                error=result.error,
                duration_ms=duration_ms,
                approval_id=(
                    approval.id
                    if (approval is not None and approval.status is ApprovalStatus.APPROVED)
                    else None
                ),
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
                    },
                    trace_id=trace_id,
                    occurred_at=self._clock.now(),
                )
            )

            if not result.ok:
                error = result.error or {}
                return self._finish_failure(
                    task,
                    executed,
                    code=str(error.get("code", "tool_error")),
                    message=str(error.get("message", "tool execution failed")),
                    reason=f"step {index}: tool {step.tool} failed",
                    trace_id=trace_id,
                )

            self._tasks.mark_tool_call(task_id, 1)
            if approval is not None and approval.status is ApprovalStatus.APPROVED:
                self._approvals.consume(approval.id)

        return self._finalize(
            task_id,
            TaskStatus.SUCCEEDED,
            executed=executed,
            reason="all steps completed",
            result={
                "steps_executed": len(executed),
                "outputs": [e.get("output") for e in executed],
            },
            error=None,
            trace_id=trace_id,
        )

    def _park_for_approval(
        self,
        task: Task,
        agent: Agent,
        session: Session,
        step: Any,
        *,
        trace_id: str,
        executed: list[dict[str, Any]],
    ) -> ExecutionReport:
        # Reuse an existing pending approval only when it is for this exact
        # tool AND this exact argument set; otherwise request a new one.
        pending = self._approvals.pending_for_task(
            task.id, tool_name=step.tool, arguments=step.arguments
        )
        if pending is None:
            pending = self._approvals.request(
                agent_id=agent.id,
                session_id=session.id,
                task_id=task.id,
                tool_name=step.tool,
                arguments=step.arguments,
                reason=f"tool {step.tool} is marked sensitive and requires operator approval",
                trace_id=trace_id,
            )
        try:
            waiting = self._tasks.transition(
                task.id,
                TaskStatus.WAITING_APPROVAL,
                reason=f"approval required for tool {step.tool}",
                actor="runtime",
                trace_id=trace_id,
            )
        except ConflictError:
            # The task was cancelled (or otherwise changed) concurrently while
            # the approval request was being recorded.  The concurrent state
            # wins: cancel the approval we just requested and report it.
            current = self._tasks.get(task.id)
            if current.status is TaskStatus.CANCELLED:
                self._approvals.cancel_pending_for_task(task.id, actor="runtime")
            self._release_agent_after_task(current, trace_id=trace_id)
            return ExecutionReport(task=current, completed=False, tool_executions=executed)
        self._release_busy_agent(agent.id, trace_id=trace_id, reason="waiting for approval")
        return ExecutionReport(
            task=waiting,
            completed=False,
            tool_executions=executed,
            pending_approval_id=pending.id,
        )

    def _record_denied(
        self,
        task: Task,
        agent: Agent,
        session: Session,
        tool: str,
        arguments: dict[str, Any],
        reason: str,
        trace_id: str,
    ) -> None:
        now = self._clock.now()
        execution = ToolExecution(
            id=new_execution_id(),
            task_id=task.id,
            agent_id=agent.id,
            tool_name=tool,
            arguments=arguments,
            ok=False,
            output=None,
            error={"code": "permission_denied", "message": f"permission denied: {reason}"},
            duration_ms=0.0,
            approval_id=None,
            trace_id=trace_id,
            created_at=now,
        )
        self._uow.executions.add(execution)
        self._events.emit(
            Event(
                event_type=EventType.TOOL_DENIED,
                aggregate_type="task",
                aggregate_id=task.id,
                payload={"tool": tool, "reason": reason, "agent_id": agent.id},
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        _ = session

    def _finish_failure(
        self,
        task: Task,
        executed: list[dict[str, Any]],
        *,
        code: str,
        message: str,
        reason: str,
        trace_id: str,
    ) -> ExecutionReport:
        return self._finalize(
            task.id,
            TaskStatus.FAILED,
            executed=executed,
            reason=reason,
            result=None,
            error={"code": code, "message": message},
            trace_id=trace_id,
        )

    def _finalize(
        self,
        task_id: str,
        target: TaskStatus,
        *,
        executed: list[dict[str, Any]],
        reason: str,
        result: dict[str, Any] | None,
        error: dict[str, Any] | None,
        trace_id: str,
    ) -> ExecutionReport:
        """Move a running task to its terminal state, tolerating a concurrent cancel.

        If another actor (a cancel) already finalized the task, that state
        wins: the runtime reports it instead of overwriting it, never claims
        success for it, and still releases the agent.
        """
        try:
            current = self._tasks.get(task_id)
            if current.status is TaskStatus.RUNNING:
                done = self._tasks.transition(
                    task_id,
                    target,
                    reason=reason,
                    actor="runtime",
                    result=result,
                    error=error,
                    trace_id=trace_id,
                )
            else:
                done = current
        except ConflictError:
            done = self._tasks.get(task_id)
        self._release_agent_after_task(done, trace_id=trace_id)
        return ExecutionReport(
            task=done,
            completed=done.status is TaskStatus.SUCCEEDED,
            tool_executions=executed,
        )

    def _release_agent_after_task(self, task: Task, *, trace_id: str) -> None:
        if task.status not in TERMINAL_TASK_STATUSES:
            return
        self._release_busy_agent(
            task.agent_id, trace_id=trace_id, reason=f"task {task.id} {task.status.value}"
        )

    def _release_busy_agent(self, agent_id: str, *, trace_id: str, reason: str) -> None:
        """Restore an agent from ``busy`` to ``ready`` — never overriding other states.

        An operator may have suspended the agent while the task ran; that
        state is left untouched.  A missing or non-busy agent is a no-op.
        """
        agent = self._uow.agents.get(agent_id)
        if agent is None or agent.status is not AgentStatus.BUSY:
            return
        self._set_agent_status(agent.id, AgentStatus.READY, trace_id=trace_id, reason=reason)

    def _set_agent_status(
        self, agent_id: str, target: AgentStatus, *, trace_id: str, reason: str
    ) -> None:
        agent = self._uow.agents.get(agent_id)
        if agent is None or agent.status is target:
            return
        if not agent_machine().can_transition(agent.status, target):
            return
        now = self._clock.now()
        updated = agent.with_status(target, at=now, reason=reason)
        self._uow.agents.update(updated)
        self._events.emit(
            Event(
                event_type=EventType.AGENT_STATUS_CHANGED,
                aggregate_type="agent",
                aggregate_id=updated.id,
                payload={"from": agent.status.value, "to": target.value, "reason": reason},
                trace_id=trace_id,
                occurred_at=now,
            )
        )
