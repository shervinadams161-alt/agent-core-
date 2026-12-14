"""Persisted plan steps: the orchestration checkpoint of a tool-plan task.

Every tool-plan task owns one ``task_steps`` row per plan step.  The row is
the durable record of what happened to that step — which attempt ran it,
which approval authorised it, which execution it produced and what it
returned — so a resumed or retried task continues from persisted state and
never re-runs a step that already succeeded.

Step status machine::

    pending ──► running ──► succeeded
       │          │
       │          ├──────► failed
       │          └──────► awaiting_approval ──► running (resume) | failed
       └─────────────────► awaiting_approval

``cancelled`` is terminal and is applied to steps that never ran because the
task was cancelled.  Every write is a compare-and-set on the status the caller
read, so a concurrent cancel can never be overwritten by a stale completion.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from typing import Any

from ..clock import Clock, SystemClock
from ..errors import ConflictError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..ids import step_id as new_step_id
from ..models import StepStatus, Task, TaskStep
from ..persistence.repositories import UnitOfWork
from .plan import StepPlan

_OPEN_STEP_STATUSES = frozenset(
    {StepStatus.PENDING, StepStatus.RUNNING, StepStatus.AWAITING_APPROVAL}
)
_STARTABLE_STEP_STATUSES = frozenset({StepStatus.PENDING, StepStatus.AWAITING_APPROVAL})


class StepService:
    def __init__(
        self,
        uow: UnitOfWork,
        *,
        events: EventBus,
        clock: Clock | None = None,
    ) -> None:
        self._uow = uow
        self._events = events
        self._clock = clock or SystemClock()

    # -- creation -----------------------------------------------------------
    def ensure_for_task(
        self,
        task: Task,
        plan: Sequence[StepPlan],
        *,
        trace_id: str | None = None,
    ) -> list[TaskStep]:
        """Return the task's step rows, creating them from ``plan`` on first use.

        Tasks created before step checkpoints existed carry no rows.  For those
        the first ``task.tool_calls`` steps are backfilled as ``succeeded``
        from the recorded executions, which reproduces the legacy
        "resume at ``tool_calls``" behaviour exactly once.
        """
        existing = self._uow.steps.list(task.id)
        if existing:
            return existing
        now = self._clock.now()
        executions = [e for e in self._uow.executions.list(task_id=task.id) if e.ok]
        completed = max(0, min(task.tool_calls, len(plan)))
        rows: list[TaskStep] = []
        for position, step in enumerate(plan):
            status = StepStatus.PENDING
            output: dict[str, Any] | None = None
            execution_id: str | None = None
            started_at = None
            ended_at = None
            if position < completed:
                status = StepStatus.SUCCEEDED
                started_at = ended_at = task.started_at or now
                if position < len(executions):
                    output = executions[position].output
                    execution_id = executions[position].id
            rows.append(
                TaskStep(
                    id=new_step_id(),
                    task_id=task.id,
                    position=position,
                    step_id=step.id,
                    tool=step.tool,
                    arguments=dict(step.arguments),
                    depends_on=step.depends_on,
                    status=status,
                    updated_at=now,
                    started_at=started_at,
                    ended_at=ended_at,
                    output=output,
                    execution_id=execution_id,
                )
            )
        try:
            self._uow.steps.add_many(rows)
        except sqlite3.IntegrityError:
            # Another actor created the rows concurrently: theirs are authoritative.
            return self._uow.steps.list(task.id)
        self._events.emit(
            Event(
                event_type=EventType.TASK_STEPS_CREATED,
                aggregate_type="task",
                aggregate_id=task.id,
                payload={"count": len(rows), "backfilled": completed},
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return self._uow.steps.list(task.id)

    # -- queries ------------------------------------------------------------
    def list(self, task_id: str) -> list[TaskStep]:
        return self._uow.steps.list(task_id)

    def next_ready(self, task_id: str) -> TaskStep | None:
        """First step that may start now: pending or awaiting approval, with
        every dependency succeeded.

        A step left ``running`` is deliberately *not* ready: its tool may
        already have run (a crash between start and checkpoint, or a second
        executor). Recovery resets such steps to ``pending`` first, so they
        are never silently re-executed.
        """
        steps = self._uow.steps.list(task_id)
        by_id = {step.step_id: step for step in steps if step.step_id}
        for step in steps:
            if step.status not in _STARTABLE_STEP_STATUSES:
                continue
            ready = True
            for dependency in step.depends_on:
                upstream = by_id.get(dependency)
                if upstream is None or upstream.status is not StepStatus.SUCCEEDED:
                    ready = False
                    break
            if ready:
                return step
        return None

    def has_open_steps(self, task_id: str) -> bool:
        return any(step.status in _OPEN_STEP_STATUSES for step in self._uow.steps.list(task_id))

    def outputs(self, task_id: str) -> dict[str, dict[str, Any] | None]:
        """Checkpointed outputs of succeeded steps, keyed by step id."""
        return {
            step.step_id: step.output
            for step in self._uow.steps.list(task_id)
            if step.step_id and step.status is StepStatus.SUCCEEDED
        }

    # -- transitions ----------------------------------------------------------
    def _write(
        self,
        step: TaskStep,
        target: StepStatus,
        *,
        event_type: str,
        trace_id: str | None,
        **changes: Any,
    ) -> TaskStep:
        now = self._clock.now()
        updated = TaskStep(
            id=step.id,
            task_id=step.task_id,
            position=step.position,
            step_id=step.step_id,
            tool=step.tool,
            arguments=step.arguments,
            depends_on=step.depends_on,
            status=target,
            updated_at=now,
            attempt=changes.get("attempt", step.attempt),
            approval_id=changes.get("approval_id", step.approval_id),
            execution_id=changes.get("execution_id", step.execution_id),
            output=changes.get("output", step.output),
            error=changes.get("error", step.error),
            started_at=changes.get("started_at", step.started_at),
            ended_at=changes.get("ended_at", step.ended_at),
        )
        if not self._uow.steps.update(updated, expected_status=step.status):
            current = self._uow.steps.get(step.task_id, step.position)
            raise ConflictError(
                f"step {step.position} of task {step.task_id} changed concurrently "
                f"(expected {step.status.value}, found "
                f"{current.status.value if current else 'missing'})",
                details={
                    "task_id": step.task_id,
                    "position": step.position,
                    "expected_status": step.status.value,
                    "current_status": current.status.value if current else None,
                },
            )
        self._events.emit(
            Event(
                event_type=event_type,
                aggregate_type="task",
                aggregate_id=step.task_id,
                payload={
                    "position": step.position,
                    "step_id": step.step_id,
                    "tool": step.tool,
                    "status": target.value,
                    "attempt": updated.attempt,
                },
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return updated

    def start(self, step: TaskStep, *, attempt: int, trace_id: str | None = None) -> TaskStep:
        """Move a pending or awaiting-approval step to ``running``."""
        return self._write(
            step,
            StepStatus.RUNNING,
            event_type=EventType.TASK_STEP_STARTED,
            trace_id=trace_id,
            attempt=attempt,
            started_at=step.started_at or self._clock.now(),
        )

    def mark_awaiting_approval(
        self, step: TaskStep, *, approval_id: str, trace_id: str | None = None
    ) -> TaskStep:
        return self._write(
            step,
            StepStatus.AWAITING_APPROVAL,
            event_type=EventType.TASK_STEP_AWAITING_APPROVAL,
            trace_id=trace_id,
            approval_id=approval_id,
        )

    def succeed(
        self,
        step: TaskStep,
        *,
        output: dict[str, Any] | None,
        execution_id: str | None,
        approval_id: str | None = None,
        trace_id: str | None = None,
    ) -> TaskStep:
        return self._write(
            step,
            StepStatus.SUCCEEDED,
            event_type=EventType.TASK_STEP_SUCCEEDED,
            trace_id=trace_id,
            output=output,
            execution_id=execution_id,
            approval_id=approval_id if approval_id is not None else step.approval_id,
            ended_at=self._clock.now(),
        )

    def fail(
        self,
        step: TaskStep,
        *,
        error: dict[str, Any],
        execution_id: str | None = None,
        approval_id: str | None = None,
        trace_id: str | None = None,
    ) -> TaskStep:
        return self._write(
            step,
            StepStatus.FAILED,
            event_type=EventType.TASK_STEP_FAILED,
            trace_id=trace_id,
            error=error,
            execution_id=execution_id if execution_id is not None else step.execution_id,
            approval_id=approval_id if approval_id is not None else step.approval_id,
            ended_at=self._clock.now(),
        )

    def cancel_non_terminal(
        self, task_id: str, *, actor: str = "system", trace_id: str | None = None
    ) -> int:
        """Cancel steps that have not started (a running tool call is not interrupted)."""
        cancelled = 0
        for step in self._uow.steps.list(task_id):
            if step.status not in (StepStatus.PENDING, StepStatus.AWAITING_APPROVAL):
                continue
            try:
                self._write(
                    step,
                    StepStatus.CANCELLED,
                    event_type=EventType.TASK_STEP_CANCELLED,
                    trace_id=trace_id,
                )
            except ConflictError:
                continue
            cancelled += 1
        _ = actor
        return cancelled

    def reset_for_retry(
        self, task_id: str, *, include_running: bool = False, trace_id: str | None = None
    ) -> int:
        """Return failed / awaiting-approval steps to ``pending``.

        Succeeded steps are untouched: their checkpointed outputs are reused,
        so a retry re-runs only the work that did not complete.
        ``include_running`` additionally resets steps left ``running`` by an
        executor that was terminated mid-step (crash recovery).
        """
        resettable = {StepStatus.FAILED, StepStatus.AWAITING_APPROVAL}
        if include_running:
            resettable.add(StepStatus.RUNNING)
        reset = 0
        for step in self._uow.steps.list(task_id):
            if step.status not in resettable:
                continue
            try:
                self._write(
                    step,
                    StepStatus.PENDING,
                    event_type=EventType.TASK_STEP_RESET,
                    trace_id=trace_id,
                    error=None,
                    approval_id=None,
                    execution_id=None,
                    started_at=None if include_running else step.started_at,
                    ended_at=None,
                )
            except ConflictError:
                continue
            reset += 1
        return reset


__all__ = ["StepService"]
