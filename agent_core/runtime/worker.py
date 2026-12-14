"""In-process task worker: dispatches runnable tasks and releases due retries.

The worker is a thin loop around :class:`~agent_core.tasks.queue.TaskQueue` and
the existing runtime.  It owns no state of its own: every decision is taken
from persisted rows, and claiming stays an atomic compare-and-set, so a task
can never be executed twice even if two workers (or a worker and an API call)
race for it.

Each cycle:

1. closes sessions whose expiry deadline has passed (when a session service
   is wired);
2. releases ``retry_scheduled`` tasks whose backoff is due (``-> queued``);
3. executes queued tasks that are runnable (dependencies met, schedule
   arrived) in dispatch order.

Tasks that park for an approval are left alone: an operator decides, and the
task is resumed through the API.

Crash recovery
--------------
A process that dies mid-execution leaves its task ``running``.  With
``recover_on_start=True`` the worker treats every ``running`` task as an
orphan on its first cycle (see
:meth:`agent_core.tasks.service.TaskService.recover_interrupted_tasks`).
That is only correct when this worker is the **sole** executor for the
database — which is the case for ``python -m agent_core worker`` — and is off
by default for a worker embedded next to an API that also executes tasks.
Multi-process workers need a lease/heartbeat, which is not implemented yet.
"""

from __future__ import annotations

import threading
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Protocol

from ..clock import Clock, SystemClock, format_iso
from ..errors import AgentCoreError, DuplicateExecutionError
from ..models import TaskStatus
from ..observability.logging import JsonLogger, get_logger
from ..sessions.service import SessionService
from ..tasks.queue import TaskQueue
from ..tasks.service import TaskService
from .base import ExecutionReport


class _Executor(Protocol):
    def execute(self, task_id: str, *, trace_id: str | None = None) -> ExecutionReport: ...


@dataclass(slots=True)
class WorkerReport:
    """What one :meth:`TaskWorker.run_once` cycle did."""

    released: int = 0
    executed: int = 0
    succeeded: int = 0
    failed: int = 0
    timed_out: int = 0
    waiting_approval: int = 0
    retry_scheduled: int = 0
    skipped: int = 0
    errors: int = 0

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


class TaskWorker:
    def __init__(
        self,
        *,
        queue: TaskQueue,
        tasks: TaskService,
        runtime: _Executor,
        sessions: SessionService | None = None,
        clock: Clock | None = None,
        logger: JsonLogger | None = None,
        poll_interval_seconds: float = 1.0,
        batch_size: int = 10,
        recover_on_start: bool = False,
    ) -> None:
        self._queue = queue
        self._tasks = tasks
        self._runtime = runtime
        self._sessions = sessions
        self._clock = clock or SystemClock()
        self._log = logger or get_logger("agent_core.worker")
        self._poll_interval = max(0.01, float(poll_interval_seconds))
        self._batch_size = max(1, int(batch_size))
        self._recover_on_start = bool(recover_on_start)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._cycles = 0
        self._last_report: WorkerReport | None = None
        self._totals = WorkerReport()
        self._started_at: datetime | None = None
        self._recovered = False

    # -- lifecycle ----------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Start the background loop.  Idempotent while a loop is alive."""
        with self._state_lock:
            if self.running:
                return
            self._stop.clear()
            self._started_at = self._clock.now()
            self._thread = threading.Thread(
                target=self._loop, name="agent-core-worker", daemon=True
            )
            self._thread.start()

    def stop(self, *, timeout: float = 10.0) -> None:
        """Ask the loop to finish its current cycle and join it."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._state_lock:
            self._thread = None

    def _loop(self) -> None:
        if self._recover_on_start and not self._recovered:
            try:
                self.recover()
            except AgentCoreError as exc:
                self._log.error("worker.recovery_failed", error_code=exc.code)
            self._recovered = True
        while not self._stop.is_set():
            try:
                report = self.run_once()
            except Exception as exc:  # never let the loop die on one bad cycle
                self._log.error("worker.cycle_failed", error_type=type(exc).__name__)
                report = WorkerReport(errors=1)
            if report.executed == 0 and report.released == 0:
                self._stop.wait(self._poll_interval)

    # -- work ---------------------------------------------------------------
    def recover(self) -> int:
        """Recover tasks orphaned by a terminated executor; returns the count."""
        recovered = self._tasks.recover_interrupted_tasks()
        if recovered:
            self._log.warning(
                "worker.recovered_interrupted_tasks",
                count=len(recovered),
                task_ids=[task.id for task in recovered],
            )
        return len(recovered)

    def run_once(self, *, now: datetime | None = None) -> WorkerReport:
        """Run one dispatch cycle.  Safe to call directly (tests, ``--once``)."""
        moment = now or self._clock.now()
        report = WorkerReport()

        if self._sessions is not None:
            try:
                expired = self._sessions.expire_due(now=moment)
            except AgentCoreError as exc:
                self._log.warning("worker.session_expiry_failed", error_code=exc.code)
            else:
                if expired:
                    self._log.info(
                        "worker.sessions_expired",
                        count=len(expired),
                        session_ids=[session.id for session in expired],
                    )

        for task in self._queue.due_retries(limit=self._batch_size, now=moment):
            try:
                self._tasks.release_retry(task.id, actor="worker")
                report.released += 1
            except AgentCoreError as exc:
                report.skipped += 1
                self._log.debug("worker.retry_not_released", task_id=task.id, error_code=exc.code)

        for task in self._queue.runnable(limit=self._batch_size, now=moment):
            try:
                result = self._runtime.execute(task.id)
            except DuplicateExecutionError:
                report.skipped += 1
                continue
            except AgentCoreError as exc:
                report.errors += 1
                self._log.warning("worker.execute_failed", task_id=task.id, error_code=exc.code)
                continue
            except Exception as exc:
                report.errors += 1
                self._log.error(
                    "worker.execute_error", task_id=task.id, error_type=type(exc).__name__
                )
                continue
            report.executed += 1
            status = result.task.status
            if status is TaskStatus.SUCCEEDED:
                report.succeeded += 1
            elif status is TaskStatus.FAILED:
                report.failed += 1
            elif status is TaskStatus.TIMED_OUT:
                report.timed_out += 1
            elif status is TaskStatus.WAITING_APPROVAL:
                report.waiting_approval += 1
            elif status is TaskStatus.RETRY_SCHEDULED:
                report.retry_scheduled += 1
            self._log.info(
                "worker.task_dispatched",
                task_id=task.id,
                status=status.value,
                attempt=result.task.attempt,
            )

        with self._state_lock:
            self._cycles += 1
            self._last_report = report
            for field_name, value in report.to_dict().items():
                setattr(self._totals, field_name, getattr(self._totals, field_name) + value)
        return report

    # -- introspection ------------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self._state_lock:
            return {
                "running": self.running,
                "recover_on_start": self._recover_on_start,
                "poll_interval_seconds": self._poll_interval,
                "batch_size": self._batch_size,
                "cycles": self._cycles,
                "started_at": format_iso(self._started_at),
                "last_report": self._last_report.to_dict() if self._last_report else None,
                "totals": self._totals.to_dict(),
            }


__all__ = ["TaskWorker", "WorkerReport"]
