"""Task creation, scheduling metadata and lifecycle transitions.

Every state change goes through :meth:`TaskService.transition`, which:

1. validates the transition against the task state machine,
2. persists the task with a compare-and-set on the status it validated against,
3. appends an immutable ``task_transitions`` row,
4. emits an internal event.

Execution-time transitions (queue, claim) use atomic conditional updates so
two concurrent workers cannot both execute the same task.

Phase 3 adds the scheduling and reliability metadata a queue needs: priority,
task dependencies, a ``not_before`` schedule, a per-attempt timeout, a bounded
retry policy with attempt history, and recovery of executions interrupted by
a terminated process.

Coordination (Increment 5): a claim is refused while the task's agent already
runs ``agent_max_concurrent_tasks`` tasks, so an agent runs one task at a time
by default while different agents run independently.  The guard is part of the
same conditional UPDATE that prevents duplicate execution, and it applies to
resuming a parked task as well.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from ..agents.events import emit_agent_status_changed
from ..clock import Clock, SystemClock, format_iso
from ..errors import (
    AgentBusyError,
    ConflictError,
    DependenciesUnsatisfiedError,
    DuplicateExecutionError,
    NotFoundError,
    TaskNotRunnableError,
    ValidationError,
)
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..ids import task_id as new_task_id
from ..lifecycle.machines import TERMINAL_TASK_STATES as TERMINAL_TASK_STATUSES
from ..lifecycle.machines import task_machine
from ..models import (
    AgentStatus,
    SessionStatus,
    Task,
    TaskAttempt,
    TaskPriority,
    TaskStatus,
    TaskTransition,
)
from ..persistence.repositories import UnitOfWork
from ..sessions.service import SessionService
from .approvals import ApprovalService
from .plan import validate_task_input
from .proposals import ProposalService
from .steps import StepService

MAX_TASK_TIMEOUT_SECONDS = 86_400.0
MAX_TASK_ATTEMPTS = 10
MAX_TASK_DEPENDENCIES = 50
DEFAULT_RETRY_BASE_DELAY_SECONDS = 1.0
DEFAULT_RETRY_MAX_DELAY_SECONDS = 300.0
_TransitionList = list[TaskTransition]
_TaskList = list[Task]


@dataclass(frozen=True, slots=True)
class TaskHistory:
    task: Task
    transitions: list[TaskTransition] = field(default_factory=list)
    tool_executions: list[dict[str, Any]] = field(default_factory=list)
    approvals: list[dict[str, Any]] = field(default_factory=list)
    model_invocations: list[dict[str, Any]] = field(default_factory=list)
    proposals: list[dict[str, Any]] = field(default_factory=list)
    attempts: list[dict[str, Any]] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task.to_dict(),
            "transitions": [t.to_dict() for t in self.transitions],
            "tool_executions": self.tool_executions,
            "approvals": self.approvals,
            "model_invocations": self.model_invocations,
            "proposals": self.proposals,
            "attempts": self.attempts,
            "steps": self.steps,
        }


class TaskService:
    def __init__(
        self,
        uow: UnitOfWork,
        *,
        events: EventBus,
        approvals: ApprovalService,
        proposals: ProposalService | None = None,
        steps: StepService | None = None,
        sessions: SessionService | None = None,
        clock: Clock | None = None,
        retry_base_delay_seconds: float = DEFAULT_RETRY_BASE_DELAY_SECONDS,
        retry_max_delay_seconds: float = DEFAULT_RETRY_MAX_DELAY_SECONDS,
        agent_max_concurrent_tasks: int = 1,
    ) -> None:
        self._uow = uow
        self._events = events
        self._approvals = approvals
        self._proposals = proposals
        self._steps = steps
        self._sessions = sessions
        self._clock = clock or SystemClock()
        self._retry_base_delay = max(0.0, float(retry_base_delay_seconds))
        self._retry_max_delay = max(self._retry_base_delay, float(retry_max_delay_seconds))
        self._agent_max_concurrent = max(1, int(agent_max_concurrent_tasks))
        self._status_changed = threading.Condition()

    @property
    def agent_max_concurrent_tasks(self) -> int:
        """How many tasks one agent may run at the same time (>= 1)."""
        return self._agent_max_concurrent

    def wait_for_agent_capacity(
        self,
        agent_id: str,
        *,
        timeout_seconds: float = 0.25,
        cancellation_event: threading.Event | None = None,
    ) -> bool:
        """Wait briefly for a canonical task slot, then recheck persisted counts.

        Local task transitions notify the condition immediately. The bounded
        wait also rechecks SQLite for transitions made by another process.
        """
        timeout = max(0.0, float(timeout_seconds))
        with self._status_changed:
            if cancellation_event is not None and cancellation_event.is_set():
                return False
            if self._uow.tasks.count_running(agent_id) < self._agent_max_concurrent:
                return True
            if timeout:
                self._status_changed.wait(timeout)
            return (
                cancellation_event is None or not cancellation_event.is_set()
            ) and self._uow.tasks.count_running(agent_id) < self._agent_max_concurrent

    def wait_for_task_status_change(
        self,
        task_id: str,
        observed_status: TaskStatus,
        *,
        timeout_seconds: float = 0.25,
        cancellation_event: threading.Event | None = None,
    ) -> Task:
        """Wait for a task transition or cancellation, with a bounded DB recheck."""
        timeout = max(0.0, float(timeout_seconds))
        with self._status_changed:
            current = self.get(task_id)
            if (
                current.status is observed_status
                and (cancellation_event is None or not cancellation_event.is_set())
                and timeout
            ):
                self._status_changed.wait(timeout)
                current = self.get(task_id)
            return current

    # -- validation helpers -------------------------------------------------
    @staticmethod
    def _parse_priority(raw: Any) -> TaskPriority:
        if isinstance(raw, TaskPriority):
            return raw
        try:
            return TaskPriority(str(raw))
        except ValueError as exc:
            raise ValidationError(
                f"unknown task priority: {raw!r}",
                details={"field": "priority", "allowed": [p.value for p in TaskPriority]},
            ) from exc

    def _parse_depends_on(
        self, raw: Sequence[str] | None, *, task_id: str | None = None
    ) -> tuple[str, ...]:
        if raw is None:
            return ()
        if (
            isinstance(raw, str)
            or not isinstance(raw, Sequence)
            or not all(isinstance(item, str) and item for item in raw)
        ):
            raise ValidationError(
                "depends_on must be an array of task ids", details={"field": "depends_on"}
            )
        ordered: list[str] = []
        for dependency in raw:
            if dependency not in ordered:
                ordered.append(dependency)
        if len(ordered) > MAX_TASK_DEPENDENCIES:
            raise ValidationError(
                f"depends_on supports at most {MAX_TASK_DEPENDENCIES} tasks",
                details={"field": "depends_on", "max": MAX_TASK_DEPENDENCIES},
            )
        unknown = [dep for dep in ordered if self._uow.tasks.get(dep) is None]
        if unknown:
            raise ValidationError(
                f"depends_on references unknown task(s): {unknown}",
                details={"field": "depends_on", "unknown": unknown},
            )
        if task_id is not None and self.would_create_cycle(task_id, ordered):
            raise ValidationError(
                "depends_on would create a circular dependency",
                details={"field": "depends_on", "task_id": task_id},
            )
        return tuple(ordered)

    def would_create_cycle(self, task_id: str, depends_on: Sequence[str]) -> bool:
        """True when making ``task_id`` depend on ``depends_on`` closes a cycle.

        Dependencies are static and ids are generated by the runtime, so a
        cycle cannot be created through the API: nothing can depend on a task
        that does not exist yet, and unknown ids are rejected.  The check is
        the guard for embedders that supply their own ids or build a graph
        directly — a cycle would deadlock every task in it.
        """
        seen: set[str] = set()
        stack = list(depends_on)
        while stack:
            current = stack.pop()
            if current == task_id:
                return True
            if current in seen:
                continue
            seen.add(current)
            upstream = self._uow.tasks.get(current)
            if upstream is not None:
                stack.extend(upstream.depends_on)
        return False

    @staticmethod
    def _parse_timeout(raw: Any) -> float | None:
        if raw is None:
            return None
        if isinstance(raw, bool) or not isinstance(raw, int | float):
            raise ValidationError(
                "timeout_seconds must be a number", details={"field": "timeout_seconds"}
            )
        value = float(raw)
        if not 0 < value <= MAX_TASK_TIMEOUT_SECONDS:
            raise ValidationError(
                f"timeout_seconds must be in (0, {MAX_TASK_TIMEOUT_SECONDS:.0f}]",
                details={"field": "timeout_seconds"},
            )
        return value

    @staticmethod
    def _parse_max_attempts(raw: Any) -> int:
        if isinstance(raw, bool) or not isinstance(raw, int) or not (1 <= raw <= MAX_TASK_ATTEMPTS):
            raise ValidationError(
                f"max_attempts must be an integer between 1 and {MAX_TASK_ATTEMPTS}",
                details={"field": "max_attempts"},
            )
        return raw

    @staticmethod
    def _parse_not_before(raw: Any) -> datetime | None:
        if raw is None:
            return None
        if not isinstance(raw, datetime):
            raise ValidationError("not_before must be a timestamp", details={"field": "not_before"})
        return raw.replace(tzinfo=UTC) if raw.tzinfo is None else raw.astimezone(UTC)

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
        priority: TaskPriority | str = TaskPriority.NORMAL,
        depends_on: Sequence[str] | None = None,
        timeout_seconds: float | None = None,
        max_attempts: int = 1,
        not_before: datetime | None = None,
        task_id: str | None = None,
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
        now = self._clock.now()
        if session.is_expired(now=now):
            # Lazy expiry: close the session now so the refusal is visible in
            # its history, then refuse the task.
            if self._sessions is not None:
                self._sessions.expire_due(now=now)
            raise ConflictError(
                f"session {session_id} has expired; cannot create tasks",
                details={
                    "session_id": session_id,
                    "reason": "session_expired",
                    "expired_at": format_iso(session.expires_at),
                },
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
        if task_id is not None and (
            not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 128
        ):
            raise ValidationError("task_id must be a non-empty string of at most 128 chars")
        # Validate the plan/model-task contract at creation time so a malformed
        # task is never persisted (tool plans and model tasks alike).
        validate_task_input(input)
        parsed_priority = self._parse_priority(priority)
        new_id = task_id or new_task_id()
        parsed_depends_on = self._parse_depends_on(depends_on, task_id=new_id)
        parsed_timeout = self._parse_timeout(timeout_seconds)
        parsed_max_attempts = self._parse_max_attempts(max_attempts)
        parsed_not_before = self._parse_not_before(not_before)
        task = Task(
            id=new_id,
            agent_id=agent_id,
            session_id=session_id,
            title=title,
            input=dict(input or {}),
            status=TaskStatus.CREATED,
            metadata=dict(metadata or {}),
            created_at=now,
            updated_at=now,
            priority=parsed_priority,
            depends_on=parsed_depends_on,
            timeout_seconds=parsed_timeout,
            max_attempts=parsed_max_attempts,
            not_before=parsed_not_before,
        )
        with self._uow.transaction():
            existing = self._uow.tasks.get(task.id)
            if existing is not None:
                same_request = (
                    task_id is not None
                    and existing.agent_id == task.agent_id
                    and existing.session_id == task.session_id
                    and existing.title == task.title
                    and existing.input == task.input
                    and existing.metadata == task.metadata
                    and existing.priority == task.priority
                    and existing.depends_on == task.depends_on
                    and existing.timeout_seconds == task.timeout_seconds
                    and existing.max_attempts == task.max_attempts
                    and existing.not_before == task.not_before
                )
                if not same_request:
                    raise ConflictError(
                        f"task id {task.id} is already used for a different request",
                        details={"task_id": task.id},
                    )
                return existing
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
                payload={
                    "agent_id": agent_id,
                    "session_id": session_id,
                    "title": title,
                    "priority": parsed_priority.value,
                    "depends_on": list(parsed_depends_on),
                },
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        if self._sessions is not None:
            self._sessions.touch(session_id)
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
        clear_error: bool = False,
        next_attempt_at: datetime | None = None,
        expected_status: TaskStatus | None = None,
    ) -> Task:
        task = self.get(task_id)
        if expected_status is not None and task.status is not expected_status:
            raise ConflictError(
                f"task {task_id} changed concurrently "
                f"(expected {expected_status.value}, found {task.status.value})",
                details={
                    "task_id": task_id,
                    "expected_status": expected_status.value,
                    "current_status": task.status.value,
                },
            )
        task_machine().require(task.status, target)
        now = self._clock.now()
        updated = task.with_status(
            target,
            at=now,
            reason=reason,
            result=result,
            error=error,
            clear_error=clear_error,
            next_attempt_at=next_attempt_at,
        )
        # Atomic compare-and-set on the status we validated against.  If a
        # concurrent actor (for example a cancel) changed the task first, this
        # write must not clobber it: surface a structured conflict instead.
        # The state change and its history row commit together: a task is
        # never in a new status without the transition that explains it.
        with self._uow.transaction():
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
        with self._status_changed:
            self._status_changed.notify_all()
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

    # -- scheduling / dependencies -------------------------------------------
    def dependencies(self, task: Task) -> list[dict[str, Any]]:
        """Current state of every task this task depends on."""
        state: list[dict[str, Any]] = []
        for dependency in task.depends_on:
            upstream = self._uow.tasks.get(dependency)
            state.append(
                {
                    "task_id": dependency,
                    "status": upstream.status.value if upstream is not None else "missing",
                }
            )
        return state

    def unmet_dependencies(self, task: Task) -> list[dict[str, Any]]:
        return [d for d in self.dependencies(task) if d["status"] != TaskStatus.SUCCEEDED.value]

    def assert_runnable(self, task: Task, *, now: datetime | None = None) -> None:
        """Refuse execution when a dependency is unmet or the schedule is in the future."""
        unmet = self.unmet_dependencies(task)
        if unmet:
            raise DependenciesUnsatisfiedError(
                f"task {task.id} depends on task(s) that have not succeeded",
                details={"task_id": task.id, "unmet": unmet},
            )
        moment = now or self._clock.now()
        if task.not_before is not None and task.not_before > moment:
            raise TaskNotRunnableError(
                f"task {task.id} is scheduled for {format_iso(task.not_before)}",
                details={"task_id": task.id, "not_before": format_iso(task.not_before)},
            )

    def claim_for_execution(self, task_id: str, *, trace_id: str | None = None) -> Task:
        """Atomically claim a QUEUED task for this worker. Prevents duplicate execution.

        Raises :class:`DuplicateExecutionError` when the task is already
        running and :class:`AgentBusyError` when the agent already runs as many
        tasks as ``agent_max_concurrent_tasks`` allows.
        """
        task = self.get(task_id)
        self.assert_runnable(task)
        now = self._clock.now()
        won = self._uow.tasks.claim(
            task_id,
            started_at=now.isoformat().replace("+00:00", "Z"),
            now=now.isoformat().replace("+00:00", "Z"),
            max_running_per_agent=self._agent_max_concurrent,
        )
        if not won:
            current = self.get(task_id)
            if current.status is TaskStatus.RUNNING:
                raise DuplicateExecutionError(
                    f"task {task_id} is already running", details={"task_id": task_id}
                )
            if current.status is TaskStatus.QUEUED:
                raise AgentBusyError(
                    f"agent {current.agent_id} is already running "
                    f"{self._agent_max_concurrent} task(s)",
                    details={
                        "task_id": task_id,
                        "agent_id": current.agent_id,
                        "max_concurrent_tasks": self._agent_max_concurrent,
                    },
                )
            task_machine().require(current.status, TaskStatus.RUNNING)
            raise ConflictError(
                f"task {task_id} cannot be claimed from status {current.status.value}",
                details={"task_id": task_id, "status": current.status.value},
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
        with self._status_changed:
            self._status_changed.notify_all()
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
        """Atomically claim a WAITING_APPROVAL task back to RUNNING.

        Raises :class:`AgentBusyError` when the agent already runs as many tasks
        as ``agent_max_concurrent_tasks`` allows.
        """
        self.get(task_id)
        now = self._clock.now()
        won = self._uow.tasks.reclaim_for_resume(
            task_id,
            now=now.isoformat().replace("+00:00", "Z"),
            max_running_per_agent=self._agent_max_concurrent,
        )
        if not won:
            current = self.get(task_id)
            if current.status is TaskStatus.WAITING_APPROVAL:
                raise AgentBusyError(
                    f"agent {current.agent_id} is already running "
                    f"{self._agent_max_concurrent} task(s)",
                    details={
                        "task_id": task_id,
                        "agent_id": current.agent_id,
                        "max_concurrent_tasks": self._agent_max_concurrent,
                    },
                )
            raise DuplicateExecutionError(
                f"task {task_id} is no longer waiting for approval",
                details={"task_id": task_id, "status": current.status.value},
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
        with self._status_changed:
            self._status_changed.notify_all()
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

    # -- attempts / retries ----------------------------------------------------
    def retry_delay_seconds(self, attempt: int) -> float:
        """Exponential backoff for the retry that follows ``attempt``."""
        exponent = max(0, attempt - 1)
        return float(min(self._retry_max_delay, self._retry_base_delay * (2**exponent)))

    def begin_attempt(self, task_id: str, *, trace_id: str | None = None) -> TaskAttempt:
        """Open a new execution attempt (atomic counter increment + history row)."""
        task = self.get(task_id)
        now = self._clock.now()
        # The counter and its history row commit together: a rolled-back
        # attempt can never leave the task's attempt count ahead of its rows.
        with self._uow.transaction():
            number = self._uow.tasks.begin_attempt(task.id, now=format_iso(now))
            attempt = self._uow.attempts.add(
                TaskAttempt(task_id=task.id, attempt=number, status="running", started_at=now)
            )
        self._events.emit(
            Event(
                event_type=EventType.TASK_ATTEMPT_STARTED,
                aggregate_type="task",
                aggregate_id=task.id,
                payload={"attempt": number, "max_attempts": task.max_attempts},
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return attempt

    def finish_attempt(
        self,
        task_id: str,
        *,
        status: str,
        reason: str | None = None,
        error: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        trace_id: str | None = None,
    ) -> TaskAttempt | None:
        """Close the open attempt, if any.  Returns the closed attempt or ``None``."""
        latest = self._uow.attempts.latest(task_id)
        if latest is None or latest.status != "running":
            return None
        now = self._clock.now()
        won = self._uow.attempts.finish(
            task_id,
            latest.attempt,
            status=status,
            ended_at=format_iso(now),
            reason=reason,
            error=error,
            result=result,
        )
        if not won:
            return None
        self._events.emit(
            Event(
                event_type=EventType.TASK_ATTEMPT_FINISHED,
                aggregate_type="task",
                aggregate_id=task_id,
                payload={"attempt": latest.attempt, "status": status, "reason": reason},
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return self._uow.attempts.latest(task_id)

    def attempts(self, task_id: str) -> list[TaskAttempt]:
        self.get(task_id)
        return self._uow.attempts.list(task_id)

    def current_attempt(self, task_id: str) -> TaskAttempt | None:
        return self._uow.attempts.latest(task_id)

    def schedule_retry(
        self,
        task_id: str,
        *,
        error: dict[str, Any],
        reason: str,
        delay_seconds: float,
        trace_id: str | None = None,
    ) -> Task:
        """Park a RUNNING task for a later retry instead of failing it terminally."""
        task = self.get(task_id)
        if task.status is not TaskStatus.RUNNING:
            raise ConflictError(
                f"task {task_id} cannot schedule a retry from status {task.status.value}",
                details={"task_id": task_id, "status": task.status.value},
            )
        if task.attempt < 1 or task.attempt >= task.max_attempts:
            raise ConflictError(
                f"task {task_id} has no attempts remaining",
                details={"task_id": task_id, "attempt": task.attempt, "max": task.max_attempts},
            )
        now = self._clock.now()
        due = now + timedelta(seconds=max(0.0, delay_seconds))
        updated = self.transition(
            task_id,
            TaskStatus.RETRY_SCHEDULED,
            reason=reason,
            actor="runtime",
            error=error,
            next_attempt_at=due,
            trace_id=trace_id,
        )
        self._events.emit(
            Event(
                event_type=EventType.TASK_RETRY_SCHEDULED,
                aggregate_type="task",
                aggregate_id=task_id,
                payload={
                    "attempt": task.attempt,
                    "max_attempts": task.max_attempts,
                    "delay_seconds": max(0.0, delay_seconds),
                    "next_attempt_at": format_iso(due),
                    "error_code": error.get("code"),
                },
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return updated

    def release_retry(
        self,
        task_id: str,
        *,
        force: bool = False,
        actor: str = "system",
        trace_id: str | None = None,
    ) -> Task:
        """Move a RETRY_SCHEDULED task back to QUEUED once its backoff is due."""
        task = self.get(task_id)
        if task.status is not TaskStatus.RETRY_SCHEDULED:
            raise ConflictError(
                f"task {task_id} is not waiting for a retry (status={task.status.value})",
                details={"task_id": task_id, "status": task.status.value},
            )
        now = self._clock.now()
        if not force and task.next_attempt_at is not None and task.next_attempt_at > now:
            raise TaskNotRunnableError(
                f"task {task_id} is not due for retry until {format_iso(task.next_attempt_at)}",
                details={
                    "task_id": task_id,
                    "next_attempt_at": format_iso(task.next_attempt_at),
                },
            )
        return self.transition(
            task_id,
            TaskStatus.QUEUED,
            reason="retry released" if not force else "retry forced",
            actor=actor,
            trace_id=trace_id,
        )

    def retry(self, task_id: str, *, actor: str = "operator", trace_id: str | None = None) -> Task:
        """Operator action: retry a scheduled retry immediately."""
        return self.release_retry(task_id, force=True, actor=actor, trace_id=trace_id)

    def recover_interrupted_tasks(
        self,
        *,
        trace_id: str | None = None,
        task_ids: Sequence[str] | None = None,
    ) -> list[Task]:
        """Recover tasks left RUNNING by a terminated executor.

        Only safe to call when no other executor is running against the same
        database (single-process runtime): a RUNNING task is by definition an
        orphan.  The open attempt is closed as ``interrupted``, unfinished
        steps return to ``pending`` (succeeded checkpoints are kept) and the
        task is either scheduled for retry or failed, depending on its policy.

        ``task_ids`` scopes recovery to one aggregate (for example a plan).
        Without it the operation is the original process-wide recovery used
        at startup; with it, unrelated in-flight work is left alone.
        """
        recovered: list[Task] = []
        selected = set(task_ids) if task_ids is not None else None
        running = self._uow.tasks.list(status=TaskStatus.RUNNING)
        if selected is not None:
            running = [task for task in running if task.id in selected]
        for task in running:
            now = self._clock.now()
            error = {
                "code": "interrupted",
                "message": "execution was interrupted before completion",
            }
            self.finish_attempt(
                task.id, status="interrupted", reason="recovered after interruption", error=error
            )
            if self._steps is not None:
                self._steps.reset_for_retry(task.id, include_running=True, trace_id=trace_id)
            if 1 <= task.attempt < task.max_attempts:
                updated = self.transition(
                    task.id,
                    TaskStatus.RETRY_SCHEDULED,
                    reason="interrupted execution recovered; retry scheduled",
                    actor="system",
                    error=error,
                    next_attempt_at=now + timedelta(seconds=self.retry_delay_seconds(task.attempt)),
                    trace_id=trace_id,
                )
            else:
                updated = self.transition(
                    task.id,
                    TaskStatus.FAILED,
                    reason="interrupted execution recovered",
                    actor="system",
                    error=error,
                    trace_id=trace_id,
                )
            agent = self._uow.agents.get(task.agent_id)
            if agent is not None and agent.status is AgentStatus.BUSY:
                self._uow.agents.update_status(
                    agent.with_status(AgentStatus.READY, at=now, reason="task interrupted"),
                    expected_status=AgentStatus.BUSY,
                )
            self._events.emit(
                Event(
                    event_type=EventType.TASK_RECOVERED,
                    aggregate_type="task",
                    aggregate_id=task.id,
                    payload={"status": updated.status.value, "attempt": task.attempt},
                    trace_id=trace_id,
                    occurred_at=now,
                )
            )
            recovered.append(updated)
        if selected is None:
            self.recover_orphaned_agents(trace_id=trace_id)
        return recovered

    def recover_orphaned_agents(self, *, trace_id: str | None = None) -> list[str]:
        """Release agents left ``busy`` with no running task; returns their ids.

        A process that dies between finishing a task and releasing its agent
        leaves the agent ``busy`` with nothing running, and nothing will ever
        release it.  Like task recovery this assumes no other executor is
        running against the database; the write is a compare-and-set from
        ``busy``, so a concurrently released agent is left alone.
        """
        running = self._uow.tasks.running_counts()
        released: list[str] = []
        for agent in self._uow.agents.list():
            if agent.status is not AgentStatus.BUSY or running.get(agent.id, 0):
                continue
            now = self._clock.now()
            reason = "no running task after recovery"
            updated = agent.with_status(AgentStatus.READY, at=now, reason=reason)
            if not self._uow.agents.update_status(updated, expected_status=AgentStatus.BUSY):
                continue
            emit_agent_status_changed(
                self._events,
                agent_id=agent.id,
                previous=AgentStatus.BUSY,
                target=AgentStatus.READY,
                reason=reason,
                actor="system",
                trace_id=trace_id,
                occurred_at=now,
            )
            released.append(agent.id)
        return released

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
        other receives a structured conflict.  Pending approvals, proposals
        and not-yet-started steps are cancelled only after the task itself is
        cancelled.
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
        self._after_cancel(task_id, actor=actor, reason=reason, trace_id=trace_id)
        return updated

    def cancel_if_unstarted(
        self,
        task_id: str,
        *,
        reason: str | None = None,
        actor: str = "system",
        trace_id: str | None = None,
    ) -> Task:
        """Cancel a task only while it is not owned by a runtime execution.

        The expected-status compare-and-set closes the race with a worker claim:
        if the task becomes RUNNING first, this leaves it alone so a workflow
        timeout cannot turn a late successful execution into a cancelled task.
        """
        cancellable_statuses = {
            TaskStatus.CREATED,
            TaskStatus.QUEUED,
            TaskStatus.WAITING_APPROVAL,
            TaskStatus.RETRY_SCHEDULED,
        }
        while True:
            task = self.get(task_id)
            if task.status not in cancellable_statuses:
                return task
            try:
                updated = self.transition(
                    task_id,
                    TaskStatus.CANCELLED,
                    reason=reason or "cancelled",
                    actor=actor,
                    trace_id=trace_id,
                    expected_status=task.status,
                )
            except ConflictError:
                continue
            self._after_cancel(task_id, actor=actor, reason=reason, trace_id=trace_id)
            return updated

    def _after_cancel(
        self,
        task_id: str,
        *,
        actor: str,
        reason: str | None,
        trace_id: str | None,
    ) -> None:
        self._approvals.cancel_unconsumed_for_task(task_id, actor=actor)
        if self._proposals is not None:
            self._proposals.cancel_pending_for_task(task_id, actor=actor, trace_id=trace_id)
        if self._steps is not None:
            self._steps.cancel_non_terminal(task_id, actor=actor, trace_id=trace_id)
        self.finish_attempt(
            task_id, status="cancelled", reason=reason or "cancelled", trace_id=trace_id
        )

    # -- queries ------------------------------------------------------------
    def get(self, task_id: str) -> Task:
        task = self._uow.tasks.get(task_id)
        if task is None:
            raise NotFoundError(f"task not found: {task_id}", details={"task_id": task_id})
        return task

    def list(
        self,
        *,
        agent_id: str | None = None,
        session_id: str | None = None,
        status: TaskStatus | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Task]:
        """Tasks in creation order (oldest first), paged when asked."""
        return self._uow.tasks.list(
            agent_id=agent_id, session_id=session_id, status=status, limit=limit, offset=offset
        )

    def running_count(self, agent_id: str) -> int:
        """Tasks of ``agent_id`` currently in ``running``."""
        return self._uow.tasks.count_running(agent_id)

    def status_counts(self, agent_id: str | None = None) -> dict[str, int]:
        """``status -> number of tasks``, for one agent or for all of them."""
        return self._uow.tasks.status_counts(agent_id)

    def count_queued(self) -> int:
        """Number of tasks in ``queued``."""
        return self._uow.tasks.count_queued()

    def running_counts(self) -> dict[str, int]:
        """``agent_id -> number of running tasks`` for every agent with one."""
        return self._uow.tasks.running_counts()

    def list_queued(self, *, limit: int = 100) -> _TaskList:
        """Queued tasks in dispatch order (priority, schedule, age)."""
        return self._uow.tasks.list_queued(limit=max(1, int(limit)))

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
        attempts = [a.to_dict() for a in self._uow.attempts.list(task_id)]
        steps = [s.to_dict() for s in self._uow.steps.list(task_id)]
        return TaskHistory(
            task=task,
            transitions=transitions,
            tool_executions=executions,
            approvals=approvals,
            model_invocations=invocations,
            proposals=proposals,
            attempts=attempts,
            steps=steps,
        )


__all__ = [
    "MAX_TASK_ATTEMPTS",
    "MAX_TASK_TIMEOUT_SECONDS",
    "TERMINAL_TASK_STATUSES",
    "TaskHistory",
    "TaskService",
]
