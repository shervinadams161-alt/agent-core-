"""Task creation and lifecycle transitions.

Every state change goes through :meth:`TaskService.transition`, which:

1. validates the transition against the task state machine,
2. persists the task,
3. appends an immutable ``task_transitions`` row,
4. emits an internal event.

Execution-time transitions (queue, claim) use atomic conditional updates so
two concurrent workers cannot both execute the same task.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..clock import Clock, SystemClock, format_iso
from ..errors import ConflictError, DuplicateExecutionError, NotFoundError, ValidationError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..ids import task_id as new_task_id
from ..lifecycle.machines import task_machine
from ..models import AgentStatus, SessionStatus, Task, TaskStatus, TaskTransition
from ..persistence.repositories import UnitOfWork
from .approvals import ApprovalService
from .plan import validate_task_input

TERMINAL_TASK_STATUSES = frozenset(
    {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.TIMED_OUT}
)
_TransitionList = list[TaskTransition]


@dataclass(frozen=True, slots=True)
class TaskHistory:
    task: Task
    transitions: list[TaskTransition] = field(default_factory=list)
    tool_executions: list[dict[str, Any]] = field(default_factory=list)
    approvals: list[dict[str, Any]] = field(default_factory=list)
    model_invocations: list[dict[str, Any]] = field(default_factory=list)
    proposals: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task.to_dict(),
            "transitions": [t.to_dict() for t in self.transitions],
            "tool_executions": self.tool_executions,
            "approvals": self.approvals,
            "model_invocations": self.model_invocations,
            "proposals": self.proposals,
        }


class TaskService:
    def __init__(
        self,
        uow: UnitOfWork,
        *,
        events: EventBus,
        approvals: ApprovalService,
        proposals: Any | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._uow = uow
        self._events = events
        self._approvals = approvals
        self._proposals = proposals
        self._clock = clock or SystemClock()

    # -- creation -----------------------------------------------------------
    def create(
        self,
        *,
        agent_id: str,
        session_id: str,
        title: str,
        input: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        trace_id: str | None = None,
    ) -> Task:
        agent = self._uow.agents.get(agent_id)
        if agent is None:
            raise NotFoundError(f"agent not found: {agent_id}", details={"agent_id": agent_id})
        session = self._uow.sessions.get(session_id)
        if session is None:
            raise NotFoundError(
                f"session not found: {session_id}", details={"session_id": session_id}
            )
        if session.agent_id != agent_id:
            raise ValidationError(
                "session does not belong to the given agent",
                details={"session_id": session_id, "agent_id": agent_id},
            )
        if agent.status in (AgentStatus.ARCHIVED, AgentStatus.SUSPENDED):
            raise ConflictError(
                f"agent {agent_id} is {agent.status.value}; cannot create tasks",
                details={"agent_status": agent.status.value},
            )
        if session.status in (SessionStatus.CLOSED, SessionStatus.FAILED):
            raise ConflictError(
                f"session {session_id} is {session.status.value}; cannot create tasks",
                details={"session_status": session.status.value},
            )
        if not title or len(title) > 200:
            raise ValidationError(
                "title is required and must be at most 200 chars", details={"field": "title"}
            )
        if input is not None and not isinstance(input, dict):
            raise ValidationError("input must be an object", details={"field": "input"})
        # Validate the plan/model-task contract at creation time so a malformed
        # task is never persisted (tool plans and model tasks alike).
        validate_task_input(input)
        now = self._clock.now()
        task = Task(
            id=new_task_id(),
            agent_id=agent_id,
            session_id=session_id,
            title=title,
            input=dict(input or {}),
            status=TaskStatus.CREATED,
            metadata=dict(metadata or {}),
            created_at=now,
            updated_at=now,
        )
        self._uow.tasks.add(task)
        self._uow.tasks.add_transition(
            TaskTransition(
                id=None,
                task_id=task.id,
                from_status=None,
                to_status=TaskStatus.CREATED,
                reason="created",
                actor="operator",
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        self._events.emit(
            Event(
                event_type=EventType.TASK_CREATED,
                aggregate_type="task",
                aggregate_id=task.id,
                payload={"agent_id": agent_id, "session_id": session_id, "title": title},
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return task

    # -- transitions --------------------------------------------------------
    def transition(
        self,
        task_id: str,
        target: TaskStatus,
        *,
        reason: str | None = None,
        actor: str = "system",
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        trace_id: str | None = None,
    ) -> Task:
        task = self.get(task_id)
        task_machine().require(task.status, target)
        now = self._clock.now()
        updated = task.with_status(target, at=now, reason=reason, result=result, error=error)
        # Atomic compare-and-set on the status we validated against.  If a
        # concurrent actor (for example a cancel) changed the task first, this
        # write must not clobber it: surface a structured conflict instead.
        if not self._uow.tasks.transition(updated, expected_status=task.status):
            current = self.get(task_id)
            raise ConflictError(
                f"task {task_id} changed concurrently "
                f"(expected {task.status.value}, found {current.status.value})",
                details={
                    "task_id": task_id,
                    "expected_status": task.status.value,
                    "current_status": current.status.value,
                },
            )
        self._uow.tasks.add_transition(
            TaskTransition(
                id=None,
                task_id=updated.id,
                from_status=task.status,
                to_status=target,
                reason=reason,
                actor=actor,
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        self._events.emit(
            Event(
                event_type=EventType.TASK_STATUS_CHANGED,
                aggregate_type="task",
                aggregate_id=updated.id,
                payload={
                    "from": task.status.value,
                    "to": target.value,
                    "reason": reason,
                    "actor": actor,
                },
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return updated

    def enqueue(self, task_id: str, *, trace_id: str | None = None) -> Task:
        return self.transition(
            task_id, TaskStatus.QUEUED, reason="enqueued", actor="operator", trace_id=trace_id
        )

    def claim_for_execution(self, task_id: str, *, trace_id: str | None = None) -> Task:
        """Atomically claim a QUEUED task for this worker. Prevents duplicate execution."""
        task = self.get(task_id)
        now = self._clock.now()
        won = self._uow.tasks.claim(
            task_id,
            started_at=now.isoformat().replace("+00:00", "Z"),
            now=now.isoformat().replace("+00:00", "Z"),
        )
        if not won:
            if task.status is TaskStatus.RUNNING:
                raise DuplicateExecutionError(
                    f"task {task_id} is already running", details={"task_id": task_id}
                )
            task_machine().require(task.status, TaskStatus.RUNNING)
            raise ConflictError(
                f"task {task_id} cannot be claimed from status {task.status.value}",
                details={"task_id": task_id, "status": task.status.value},
            )
        self._uow.tasks.add_transition(
            TaskTransition(
                id=None,
                task_id=task_id,
                from_status=TaskStatus.QUEUED,
                to_status=TaskStatus.RUNNING,
                reason="claimed for execution",
                actor="runtime",
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        self._events.emit(
            Event(
                event_type=EventType.TASK_STATUS_CHANGED,
                aggregate_type="task",
                aggregate_id=task_id,
                payload={
                    "from": "queued",
                    "to": "running",
                    "reason": "claimed for execution",
                    "actor": "runtime",
                },
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        claimed = self.get(task_id)
        return claimed

    def resume_from_approval(self, task_id: str, *, trace_id: str | None = None) -> Task:
        """Atomically claim a WAITING_APPROVAL task back to RUNNING."""
        self.get(task_id)
        now = self._clock.now()
        won = self._uow.tasks.reclaim_for_resume(
            task_id, now=now.isoformat().replace("+00:00", "Z")
        )
        if not won:
            raise DuplicateExecutionError(
                f"task {task_id} is no longer waiting for approval",
                details={"task_id": task_id, "status": self.get(task_id).status.value},
            )
        self._uow.tasks.add_transition(
            TaskTransition(
                id=None,
                task_id=task_id,
                from_status=TaskStatus.WAITING_APPROVAL,
                to_status=TaskStatus.RUNNING,
                reason="resumed after approval decision",
                actor="runtime",
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        self._events.emit(
            Event(
                event_type=EventType.TASK_STATUS_CHANGED,
                aggregate_type="task",
                aggregate_id=task_id,
                payload={
                    "from": "waiting_approval",
                    "to": "running",
                    "reason": "resumed after approval decision",
                    "actor": "runtime",
                },
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return self.get(task_id)

    def mark_tool_call(self, task_id: str, count: int = 1) -> Task:
        """Atomically increment the tool-call counter (never overwrites status)."""
        self._uow.tasks.increment_tool_calls(
            task_id, delta=count, now=format_iso(self._clock.now())
        )
        return self.get(task_id)

    def cancel(
        self,
        task_id: str,
        *,
        reason: str | None = None,
        actor: str = "operator",
        trace_id: str | None = None,
    ) -> Task:
        """Cancel a task from any non-terminal state.

        The transition is an atomic compare-and-set, so it races safely with
        the runtime finishing the task: whoever commits first wins and the
        other receives a structured conflict.  Pending approvals are cancelled
        only after the task itself is cancelled.
        """
        task = self.get(task_id)
        if task.status in TERMINAL_TASK_STATUSES:
            raise ConflictError(
                f"task {task_id} is already terminal ({task.status.value})",
                details={"task_id": task_id, "status": task.status.value},
            )
        updated = self.transition(
            task_id,
            TaskStatus.CANCELLED,
            reason=reason or "cancelled",
            actor=actor,
            trace_id=trace_id,
        )
        self._approvals.cancel_pending_for_task(task_id, actor=actor)
        if self._proposals is not None:
            self._proposals.cancel_pending_for_task(task_id, actor=actor, trace_id=trace_id)
        return updated

    # -- queries ------------------------------------------------------------
    def get(self, task_id: str) -> Task:
        task = self._uow.tasks.get(task_id)
        if task is None:
            raise NotFoundError(f"task not found: {task_id}", details={"task_id": task_id})
        return task

    def list(self, *, agent_id: str | None = None, session_id: str | None = None) -> list[Task]:
        return self._uow.tasks.list(agent_id=agent_id, session_id=session_id)

    def transitions(self, task_id: str) -> _TransitionList:
        self.get(task_id)
        return self._uow.tasks.list_transitions(task_id)

    def history(self, task_id: str) -> TaskHistory:
        task = self.get(task_id)
        transitions = self._uow.tasks.list_transitions(task_id)
        executions = [e.to_dict() for e in self._uow.executions.list(task_id=task_id)]
        approvals = [a.to_dict() for a in self._uow.approvals.list(task_id=task_id)]
        invocations = [i.to_dict() for i in self._uow.model_invocations.list(task_id=task_id)]
        proposals = [p.to_dict() for p in self._uow.proposals.list(task_id=task_id)]
        return TaskHistory(
            task=task,
            transitions=transitions,
            tool_executions=executions,
            approvals=approvals,
            model_invocations=invocations,
            proposals=proposals,
        )
