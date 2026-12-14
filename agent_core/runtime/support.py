"""Shared runtime lifecycle helpers used by the tool-plan and model-task runners.

These helpers implement the Phase 1/1.1 invariants once, for both execution
paths:

* atomic finalization that tolerates a concurrent cancel (the cancel wins);
* agent restore from ``busy`` to ``ready`` (never overriding a suspension);
* approval parking that reuses a pending approval only for identical arguments;
* denial recording (``tool_executions`` row + ``tool.denied`` event).

Subclasses provide the collaborators (``_uow``, ``_tasks``, ``_approvals``,
``_events``, ``_clock``, ``_log``).
"""

from __future__ import annotations

from typing import Any

from ..clock import Clock
from ..errors import ConflictError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..ids import execution_id as new_execution_id
from ..lifecycle.machines import agent_machine
from ..models import Agent, AgentStatus, Session, Task, TaskStatus, ToolExecution
from ..observability.logging import JsonLogger
from ..persistence.repositories import UnitOfWork
from ..tasks.approvals import ApprovalService
from ..tasks.service import TaskService
from .base import ExecutionReport

TERMINAL_TASK_STATUSES = frozenset(
    {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.TIMED_OUT}
)
# Policy reasons that mean "a (fresh) operator approval may unblock this step".
# Rejected / expired / cancelled approvals are deliberately NOT here: they are
# hard denials for the current invocation.
APPROVAL_REQUEST_REASONS = frozenset(
    {"approval_required", "approval_consumed", "approval_arguments_mismatch"}
)


class RuntimeSupport:
    """Mixin with the shared task-lifecycle mechanics."""

    _uow: UnitOfWork
    _tasks: TaskService
    _approvals: ApprovalService
    _events: EventBus
    _clock: Clock
    _log: JsonLogger

    def _init_support(
        self,
        *,
        uow: UnitOfWork,
        tasks: TaskService,
        approvals: ApprovalService,
        events: EventBus,
        logger: JsonLogger,
        clock: Clock,
    ) -> None:
        self._uow = uow
        self._tasks = tasks
        self._approvals = approvals
        self._events = events
        self._log = logger
        self._clock = clock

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

    # -- agent status ----------------------------------------------------------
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

    # -- approval parking --------------------------------------------------------
    def _park_for_approval(
        self,
        task: Task,
        agent: Agent,
        session: Session,
        tool: str,
        arguments: dict[str, Any],
        *,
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
                reason=f"tool {tool} is marked sensitive and requires operator approval",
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
    "TERMINAL_TASK_STATUSES",
    "RuntimeSupport",
]
