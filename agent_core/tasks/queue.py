"""Scheduling view over persisted tasks (the database *is* the queue).

Nothing is buffered in memory: a queued task is dispatchable by any executor
that can see the database, which is what makes the system restart-safe.  This
class only answers "what may run now, and in which order".

Dispatch order is ``priority`` (urgent, high, normal, low), then the effective
schedule time (``not_before`` or creation time), then age.  A queued task is
*runnable* when its schedule has arrived and every task it depends on has
succeeded; tasks waiting for a retry become runnable once their backoff is due.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..clock import Clock, SystemClock
from ..models import Task, TaskStatus
from .service import TaskService

MAX_QUEUE_LIMIT = 500


class TaskQueue:
    def __init__(self, tasks: TaskService, *, clock: Clock | None = None) -> None:
        self._tasks = tasks
        self._clock = clock or SystemClock()

    @staticmethod
    def _limit(limit: int) -> int:
        return max(1, min(MAX_QUEUE_LIMIT, int(limit)))

    def queued(self, *, limit: int = 100) -> list[Task]:
        """Queued tasks in dispatch order (including ones not yet runnable)."""
        return self._tasks.list_queued(limit=self._limit(limit))

    def due_retries(self, *, limit: int = 100, now: datetime | None = None) -> list[Task]:
        """``retry_scheduled`` tasks whose backoff has elapsed, earliest first."""
        moment = now or self._clock.now()
        candidates = self._tasks.list(status=TaskStatus.RETRY_SCHEDULED, limit=MAX_QUEUE_LIMIT)
        due = [
            task
            for task in candidates
            if task.next_attempt_at is None or task.next_attempt_at <= moment
        ]
        due.sort(key=lambda t: (t.next_attempt_at or t.updated_at, t.created_at, t.id))
        return due[: self._limit(limit)]

    def blocked_reason(self, task: Task, *, now: datetime | None = None) -> str | None:
        """Why a queued task cannot run yet, or ``None`` when it is runnable."""
        moment = now or self._clock.now()
        if task.status is not TaskStatus.QUEUED:
            return f"status_{task.status.value}"
        unmet = self._tasks.unmet_dependencies(task)
        if unmet:
            return "dependencies_unsatisfied"
        if task.not_before is not None and task.not_before > moment:
            return "scheduled_for_later"
        return None

    def runnable(self, *, limit: int = 100, now: datetime | None = None) -> list[Task]:
        """Queued tasks that may be claimed right now, in dispatch order."""
        moment = now or self._clock.now()
        runnable: list[Task] = []
        for task in self.queued(limit=MAX_QUEUE_LIMIT):
            if self.blocked_reason(task, now=moment) is None:
                runnable.append(task)
                if len(runnable) >= self._limit(limit):
                    break
        return runnable

    def blocked(self, *, limit: int = 100, now: datetime | None = None) -> list[dict[str, Any]]:
        """Queued tasks that are waiting, each with the reason it is blocked."""
        moment = now or self._clock.now()
        items: list[dict[str, Any]] = []
        for task in self.queued(limit=MAX_QUEUE_LIMIT):
            reason = self.blocked_reason(task, now=moment)
            if reason is None:
                continue
            items.append(
                {
                    "task_id": task.id,
                    "reason": reason,
                    "unmet_dependencies": self._tasks.unmet_dependencies(task),
                    "not_before": task.not_before.isoformat() if task.not_before else None,
                }
            )
            if len(items) >= self._limit(limit):
                break
        return items

    def stats(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Counts per status plus how many tasks are runnable / due for retry."""
        moment = now or self._clock.now()
        counts: dict[str, int] = {status.value: 0 for status in TaskStatus}
        for task in self._tasks.list():
            counts[task.status.value] = counts.get(task.status.value, 0) + 1
        return {
            "counts": counts,
            "runnable": len(self.runnable(limit=MAX_QUEUE_LIMIT, now=moment)),
            "blocked": len(self.blocked(limit=MAX_QUEUE_LIMIT, now=moment)),
            "due_retries": len(self.due_retries(limit=MAX_QUEUE_LIMIT, now=moment)),
        }


__all__ = ["MAX_QUEUE_LIMIT", "TaskQueue"]
