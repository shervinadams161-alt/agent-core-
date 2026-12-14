"""Scheduling view over persisted tasks (the database *is* the queue).

Nothing is buffered in memory: a queued task is dispatchable by any executor
that can see the database, which is what makes the system restart-safe.  This
class only answers "what may run now, and in which order".

Dispatch order is ``priority`` (urgent, high, normal, low), then the effective
schedule time (``not_before`` or creation time), then age.  A queued task is
*runnable* when its schedule has arrived, every task it depends on has
succeeded, and its agent is not already running as many tasks as its
concurrency limit allows.  Tasks waiting for a retry become runnable once
their backoff is due.

The per-agent check here is a scheduling hint; the binding guarantee is the
guard inside the atomic claim (``TaskRepository.claim``), so two executors
racing for two tasks of one agent still cannot both win.

Scanning is bounded: every method inspects at most :data:`MAX_QUEUE_LIMIT`
queued (or retry-scheduled) tasks in dispatch order, so the cost of a cycle
does not grow without limit with the backlog.  :meth:`TaskQueue.view` reports
whether that bound hid anything (``truncated``).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..clock import Clock, SystemClock
from ..models import Task, TaskStatus
from .service import TaskService

MAX_QUEUE_LIMIT = 500


class TaskQueue:
    def __init__(
        self,
        tasks: TaskService,
        *,
        clock: Clock | None = None,
        agent_max_concurrent_tasks: int | None = None,
    ) -> None:
        self._tasks = tasks
        self._clock = clock or SystemClock()
        self._limit_per_agent = max(
            1, int(agent_max_concurrent_tasks or tasks.agent_max_concurrent_tasks)
        )

    @property
    def agent_max_concurrent_tasks(self) -> int:
        return self._limit_per_agent

    @staticmethod
    def _limit(limit: int) -> int:
        return max(1, min(MAX_QUEUE_LIMIT, int(limit)))

    @staticmethod
    def _offset(offset: int) -> int:
        return max(0, int(offset))

    def queued(self, *, limit: int = 100) -> list[Task]:
        """Queued tasks in dispatch order (including ones not yet runnable)."""
        return self._tasks.list_queued(limit=self._limit(limit))

    def due_retries(
        self, *, limit: int = 100, offset: int = 0, now: datetime | None = None
    ) -> list[Task]:
        """``retry_scheduled`` tasks whose backoff has elapsed, earliest first."""
        moment = now or self._clock.now()
        start = self._offset(offset)
        return self._due_retries(moment)[start : start + self._limit(limit)]

    def blocked_reason(
        self,
        task: Task,
        *,
        now: datetime | None = None,
        running_counts: dict[str, int] | None = None,
    ) -> str | None:
        """Why a queued task cannot run yet, or ``None`` when it is runnable."""
        moment = now or self._clock.now()
        if task.status is not TaskStatus.QUEUED:
            return f"status_{task.status.value}"
        unmet = self._tasks.unmet_dependencies(task)
        if unmet:
            return "dependencies_unsatisfied"
        if task.not_before is not None and task.not_before > moment:
            return "scheduled_for_later"
        counts = running_counts if running_counts is not None else self._tasks.running_counts()
        if counts.get(task.agent_id, 0) >= self._limit_per_agent:
            return "agent_busy"
        return None

    def runnable(
        self, *, limit: int = 100, offset: int = 0, now: datetime | None = None
    ) -> list[Task]:
        """Queued tasks that may be claimed right now, in dispatch order."""
        moment = now or self._clock.now()
        counts = self._tasks.running_counts()
        runnable: list[Task] = []
        skipped = 0
        wanted = self._limit(limit)
        for task in self.queued(limit=MAX_QUEUE_LIMIT):
            if self.blocked_reason(task, now=moment, running_counts=counts) is not None:
                continue
            if skipped < self._offset(offset):
                skipped += 1
                continue
            runnable.append(task)
            if len(runnable) >= wanted:
                break
        return runnable

    def blocked(
        self, *, limit: int = 100, offset: int = 0, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Queued tasks that are waiting, each with the reason it is blocked."""
        moment = now or self._clock.now()
        counts = self._tasks.running_counts()
        items: list[dict[str, Any]] = []
        skipped = 0
        wanted = self._limit(limit)
        for task in self.queued(limit=MAX_QUEUE_LIMIT):
            reason = self.blocked_reason(task, now=moment, running_counts=counts)
            if reason is None:
                continue
            if skipped < self._offset(offset):
                skipped += 1
                continue
            items.append(
                {
                    "task_id": task.id,
                    "reason": reason,
                    "unmet_dependencies": self._tasks.unmet_dependencies(task),
                    "not_before": task.not_before.isoformat() if task.not_before else None,
                }
            )
            if len(items) >= wanted:
                break
        return items

    def _classify(self, moment: datetime) -> tuple[list[Task], list[dict[str, Any]], list[Task]]:
        """Split the scanned queued tasks into runnable and blocked, plus due retries."""
        counts = self._tasks.running_counts()
        runnable: list[Task] = []
        blocked: list[dict[str, Any]] = []
        for task in self.queued(limit=MAX_QUEUE_LIMIT):
            reason = self.blocked_reason(task, now=moment, running_counts=counts)
            if reason is None:
                runnable.append(task)
            else:
                blocked.append(
                    {
                        "task_id": task.id,
                        "reason": reason,
                        "unmet_dependencies": self._tasks.unmet_dependencies(task),
                        "not_before": task.not_before.isoformat() if task.not_before else None,
                    }
                )
        due = self._due_retries(moment)
        return runnable, blocked, due

    def _due_retries(self, moment: datetime) -> list[Task]:
        candidates = self._tasks.list(status=TaskStatus.RETRY_SCHEDULED, limit=MAX_QUEUE_LIMIT)
        due = [
            task
            for task in candidates
            if task.next_attempt_at is None or task.next_attempt_at <= moment
        ]
        due.sort(key=lambda t: (t.next_attempt_at or t.updated_at, t.created_at, t.id))
        return due

    def _stats(
        self,
        moment: datetime,
        runnable: int,
        blocked: int,
        due: int,
    ) -> dict[str, Any]:
        counts: dict[str, int] = {status.value: 0 for status in TaskStatus}
        for status, count in self._tasks.status_counts().items():
            counts[status] = counts.get(status, 0) + int(count)
        return {
            "counts": counts,
            "runnable": runnable,
            "blocked": blocked,
            "due_retries": due,
            "agent_max_concurrent_tasks": self._limit_per_agent,
        }

    def stats(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Counts per status plus how many tasks are runnable / due for retry."""
        moment = now or self._clock.now()
        runnable, blocked, due = self._classify(moment)
        return self._stats(moment, len(runnable), len(blocked), len(due))

    def view(self, *, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        """One consistent page of the queue: runnable, blocked and due retries.

        All three lists describe the same instant and are paged with the same
        ``limit`` / ``offset``.  ``has_more`` is per list.  The scan is bounded
        by :data:`MAX_QUEUE_LIMIT`: when more queued tasks exist than are
        scanned, ``truncated`` is true and offsets past the scanned window are
        empty — the view is a scheduling aid, not a complete task listing
        (``GET /v1/tasks?status=queued`` is).
        """
        moment = self._clock.now()
        wanted = self._limit(limit)
        start = self._offset(offset)
        runnable, blocked, due = self._classify(moment)

        def window(items: list[Any]) -> tuple[list[Any], bool]:
            sliced = items[start : start + wanted + 1]
            return sliced[:wanted], len(sliced) > wanted

        runnable_page, runnable_more = window(runnable)
        blocked_page, blocked_more = window(blocked)
        due_page, due_more = window(due)
        return {
            "stats": self._stats(moment, len(runnable), len(blocked), len(due)),
            "runnable": [task.to_dict() for task in runnable_page],
            "blocked": blocked_page,
            "due_retries": [task.to_dict() for task in due_page],
            "limit": wanted,
            "offset": start,
            "has_more": {
                "runnable": runnable_more,
                "blocked": blocked_more,
                "due_retries": due_more,
            },
            "scan_limit": MAX_QUEUE_LIMIT,
            "truncated": self._tasks.count_queued() > MAX_QUEUE_LIMIT,
        }


__all__ = ["MAX_QUEUE_LIMIT", "TaskQueue"]
