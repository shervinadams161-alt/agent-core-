"""Shared runtime lifecycle helpers used by the tool-plan and model-task runners.

These helpers implement the task-lifecycle invariants once, for both execution
paths:

* atomic finalization that tolerates a concurrent cancel (the cancel wins);
* attempt bookkeeping (one ``task_attempts`` row per execution attempt);
* bounded retries: a retryable failure with attempts left parks the task as
  ``retry_scheduled`` instead of failing it terminally;
* agent restore from ``busy`` to ``ready`` (never overriding a suspension),
  with the matching lifecycle event, and ``agent.degraded`` when a task of an
  active agent fails terminally;
* approval parking that reuses a pending approval only for identical arguments;
* denial recording (``tool_executions`` row + ``tool.denied`` event).

Subclasses provide the collaborators (``_uow``, ``_tasks``, ``_approvals``,
``_events``, ``_clock``, ``_log``).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ..agents.events import emit_agent_degraded, emit_agent_status_changed
from ..clock import Clock
from ..errors import ConflictError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..ids import execution_id as new_execution_id
from ..lifecycle.machines import TERMINAL_TASK_STATES as TERMINAL_TASK_STATUSES
from ..lifecycle.machines import agent_machine
from ..models import Agent, AgentStatus, Session, Task, TaskStatus, ToolExecution
from ..observability.logging import JsonLogger
from ..persistence.repositories import UnitOfWork
from ..tasks.approvals import ApprovalService
from ..tasks.service import TaskService
from ..tasks.steps import StepService
from .base import ExecutionReport

# Policy reasons that mean "a (fresh) operator approval may unblock this step".
# Rejected / expired / cancelled approvals are deliberately NOT here: they are
# hard denials for the current invocation.
APPROVAL_REQUEST_REASONS = frozenset(
    {"approval_required", "approval_consumed", "approval_arguments_mismatch"}
)

#: Failure codes that a later attempt may succeed on.  Everything else
#: (permission decisions, invalid input, deterministic tool errors, budget
#: exhaustion) is a hard failure and is never retried automatically.
RETRYABLE_ERROR_CODES = frozenset(
    {
        "task_timeout",
        "tool_timeout",
        "internal_tool_error",
        "runtime_error",
        "interrupted",
        "provider_rate_limited",
        "provider_timeout",
        "provider_unavailable",
    }
)

#: Statuses in which the task no longer occupies its agent.
_RELEASING_STATUSES = TERMINAL_TASK_STATUSES | {TaskStatus.RETRY_SCHEDULED}


class RuntimeSupport:
    """Mixin with the shared task-lifecycle mechanics."""

    _uow: UnitOfWork
    _tasks: TaskService
    _approvals: ApprovalService
    _events: EventBus
    _clock: Clock
    _log: JsonLogger
    _steps: StepService | None

    def _init_support(
        self,
        *,
        uow: UnitOfWork,
        tasks: TaskService,
        approvals: ApprovalService,
        events: EventBus,
        logger: JsonLogger,
        clock: Clock,
        steps: StepService | None = None,
    ) -> None:
        self._uow = uow
        self._tasks = tasks
        self._approvals = approvals
        self._events = events
        self._log = logger
        self._clock = clock
        self._steps = steps

    # -- timeouts -----------------------------------------------------------
    def _deadline_for(self, task: Task) -> datetime | None:
        """Absolute deadline of the current active execution, if any.

        ``timeout_seconds`` bounds the *active* execution time of one attempt:
        it starts when the task enters ``running`` (claim or resume) and does
        not include time spent waiting for an operator approval.
        """
        if task.timeout_seconds is None:
            return None
        return self._clock.now() + timedelta(seconds=float(task.timeout_seconds))

    def _remaining_seconds(self, deadline: datetime | None) -> float | None:
        if deadline is None:
            return None
        return (deadline - self._clock.now()).total_seconds()

    def _finish_timeout(
        self,
        task: Task,
        executed: list[dict[str, Any]],
        *,
        trace_id: str,
        reason: str,
    ) -> ExecutionReport:
        return self._finalize(
            task.id,
            TaskStatus.TIMED_OUT,
            executed=executed,
            reason=reason,
            result=None,
            error={
                "code": "task_timeout",
                "message": "task exceeded its execution timeout",
                "details": {"timeout_seconds": task.timeout_seconds},
            },
            trace_id=trace_id,
        )

    # -- retries ------------------------------------------------------------
    @staticmethod
    def _is_retryable(error: dict[str, Any] | None) -> bool:
        if not error:
            return False
        if error.get("code") in RETRYABLE_ERROR_CODES:
            return True
        details = error.get("details")
        # A tool may declare a failure transient with ``details.retryable``.
        return isinstance(details, dict) and details.get("retryable") is True

    def _should_retry(self, task: Task, error: dict[str, Any] | None) -> bool:
        # ``attempt`` counts attempts already started; a task that never opened
        # one (legacy row) is never retried automatically.
        return 1 <= task.attempt < task.max_attempts and self._is_retryable(error)

    # -- failure / finalization ----------------------------------------------
    def _finish_failure(
        self,
        task: Task,
        executed: list[dict[str, Any]],
        *,
        code: str,
        message: str,
        reason: str,
        trace_id: str,
        error_details: dict[str, Any] | None = None,
    ) -> ExecutionReport:
        error: dict[str, Any] = {"code": code, "message": message}
        if error_details:
            error["details"] = error_details
        return self._finalize(
            task.id,
            TaskStatus.FAILED,
            executed=executed,
            reason=reason,
            result=None,
            error=error,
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

        A retryable failure with attempts remaining does not become terminal:
        the open attempt is closed, unfinished steps return to ``pending``
        (succeeded checkpoints are kept) and the task is parked as
        ``retry_scheduled`` until its backoff is due.
        """
        try:
            current = self._tasks.get(task_id)
            if current.status is TaskStatus.RUNNING:
                attempt_status = "timed_out" if target is TaskStatus.TIMED_OUT else target.value
                self._tasks.finish_attempt(
                    task_id,
                    status=attempt_status,
                    reason=reason,
                    error=error,
                    result=result,
                    trace_id=trace_id,
                )
                if target in (TaskStatus.FAILED, TaskStatus.TIMED_OUT) and self._should_retry(
                    current, error
                ):
                    if self._steps is not None:
                        self._steps.reset_for_retry(task_id, trace_id=trace_id)
                    done = self._tasks.schedule_retry(
                        task_id,
                        error=error or {"code": "unknown", "message": reason},
                        reason=f"{reason}; retry scheduled",
                        delay_seconds=self._tasks.retry_delay_seconds(current.attempt),
                        trace_id=trace_id,
                    )
                else:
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
        if done.status in (TaskStatus.FAILED, TaskStatus.TIMED_OUT):
            self._emit_degraded(done, error, trace_id)
        self._release_agent_after_task(done, trace_id=trace_id)
        return ExecutionReport(
            task=done,
            completed=done.status is TaskStatus.SUCCEEDED,
            tool_executions=executed,
        )

    # -- agent status ----------------------------------------------------------
    def _release_agent_after_task(self, task: Task, *, trace_id: str) -> None:
        if task.status not in _RELEASING_STATUSES:
            return
        self._release_busy_agent(
            task.agent_id, trace_id=trace_id, reason=f"task {task.id} {task.status.value}"
        )

    def _emit_degraded(self, task: Task, error: dict[str, Any] | None, trace_id: str) -> None:
        """``agent.degraded`` when a task of an active agent failed terminally."""
        agent = self._uow.agents.get(task.agent_id)
        if agent is None or agent.status not in (AgentStatus.READY, AgentStatus.BUSY):
            return
        emit_agent_degraded(
            self._events,
            agent_id=agent.id,
            task_id=task.id,
            error_code=(error or {}).get("code"),
            trace_id=trace_id,
            occurred_at=self._clock.now(),
        )

    def _release_busy_agent(self, agent_id: str, *, trace_id: str, reason: str) -> None:
        """Restore an agent from ``busy`` to ``ready`` — never overriding other states.

        An operator may have suspended the agent while the task ran; that
        state is left untouched.  A missing or non-busy agent is a no-op.
        """
        # The sibling-task check and the BUSY -> READY compare-and-set must share
        # one UoW transaction. Otherwise another task can finish/claim between
        # the count and status write, releasing an agent that is still executing.
        with self._uow.transaction():
            agent = self._uow.agents.get(agent_id)
            if agent is None or agent.status is not AgentStatus.BUSY:
                return
            if self._uow.tasks.count_running(agent_id):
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
        # Compare-and-set: a concurrent operator transition must win over the
        # runtime's stale read instead of being silently overwritten.
        if not self._uow.agents.update_status(updated, expected_status=agent.status):
            return
        emit_agent_status_changed(
            self._events,
            agent_id=updated.id,
            previous=agent.status,
            target=target,
            reason=reason,
            actor="runtime",
            trace_id=trace_id,
            occurred_at=now,
        )

    # -- approval parking --------------------------------------------------------
    def _park_for_approval(
        self,
        task: Task,
        agent: Agent,
        session: Session,
        tool: str,
        arguments: dict[str, Any],
        *,
        risk: str,
        trace_id: str,
        executed: list[dict[str, Any]],
    ) -> ExecutionReport:
        # Reuse an existing pending approval only when it is for this exact
        # tool AND this exact argument set; otherwise request a new one.
        pending = self._approvals.pending_for_task(task.id, tool_name=tool, arguments=arguments)
        if pending is None:
            pending = self._approvals.request(
                agent_id=agent.id,
                session_id=session.id,
                task_id=task.id,
                tool_name=tool,
                arguments=arguments,
                reason=f"tool {tool} requires operator approval (risk: {risk})",
                risk=risk,
                trace_id=trace_id,
            )
        try:
            waiting = self._tasks.transition(
                task.id,
                TaskStatus.WAITING_APPROVAL,
                reason=f"approval required for tool {tool}",
                actor="runtime",
                trace_id=trace_id,
            )
        except ConflictError:
            # The task was cancelled (or otherwise changed) concurrently while
            # the approval request was being recorded.  The concurrent state
            # wins: cancel the approval we just requested and report it.
            current = self._tasks.get(task.id)
            if current.status is TaskStatus.CANCELLED:
                self._approvals.cancel_unconsumed_for_task(task.id, actor="runtime")
            self._release_agent_after_task(current, trace_id=trace_id)
            return ExecutionReport(task=current, completed=False, tool_executions=executed)
        self._release_busy_agent(agent.id, trace_id=trace_id, reason="waiting for approval")
        return ExecutionReport(
            task=waiting,
            completed=False,
            tool_executions=executed,
            pending_approval_id=pending.id,
        )

    # -- denials -----------------------------------------------------------------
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


__all__ = [
    "APPROVAL_REQUEST_REASONS",
    "RETRYABLE_ERROR_CODES",
    "TERMINAL_TASK_STATUSES",
    "RuntimeSupport",
]
