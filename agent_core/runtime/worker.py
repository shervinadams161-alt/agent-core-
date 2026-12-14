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

Concurrency
-----------
``concurrency`` is how many tasks of one cycle execute at the same time (1 =
strictly sequential).  Parallel execution is safe because every claim is an
atomic compare-and-set, and because an agent never runs more tasks than
``agent_max_concurrent_tasks``: a task whose agent is already busy is skipped,
not retried in a tight loop.  With the default of one task per agent, raising
``concurrency`` only parallelises *different* agents.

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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Protocol

from ..clock import Clock, SystemClock, format_iso
from ..errors import AgentBusyError, AgentCoreError, DuplicateExecutionError
from ..models import Task, TaskStatus
from ..observability.logging import JsonLogger, get_logger
from ..observability.metrics import MetricsRegistry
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


@dataclass(frozen=True, slots=True)
class _Dispatch:
    """Outcome of dispatching one task (applied to the report in one thread)."""

    outcome: str  # a WorkerReport counter name
    executed: bool = False  # the runtime ran the task (counts towards ``executed``)
    status: str | None = None
    attempt: int | None = None
    error_code: str | None = None
    error_type: str | None = None
    level: str = "info"
    event: str = "worker.task_dispatched"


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
        concurrency: int = 1,
        metrics: MetricsRegistry | None = None,
    ) -> None:
        self._queue = queue
        self._tasks = tasks
        self._runtime = runtime
        self._sessions = sessions
        self._clock = clock or SystemClock()
        self._log = logger or get_logger("agent_core.worker")
        self._poll_interval = max(0.01, float(poll_interval_seconds))
        self._batch_size = max(1, int(batch_size))
        self._concurrency = max(1, int(concurrency))
        self._metrics = metrics
        self._recover_on_start = bool(recover_on_start)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._cycles = 0
        self._last_report: WorkerReport | None = None
        self._totals = WorkerReport()
        self._started_at: datetime | None = None
        self._recovered = False
        self._pool: ThreadPoolExecutor | None = None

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
        """Ask the loop to finish its current cycle and join it.

        Tasks already dispatched finish first: a running task is never
        abandoned half-way by a stop request.
        """
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._state_lock:
            self._thread = None
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=True)

    @property
    def concurrency(self) -> int:
        return self._concurrency

    def _executor(self) -> ThreadPoolExecutor:
        with self._state_lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(
                    max_workers=self._concurrency, thread_name_prefix="agent-core-task"
                )
            return self._pool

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

        runnable = self._queue.runnable(limit=self._batch_size, now=moment)
        if self._concurrency > 1 and len(runnable) > 1:
            dispatches = list(self._executor().map(self._dispatch, runnable))
        else:
            dispatches = [self._dispatch(task) for task in runnable]
        for task, dispatch in zip(runnable, dispatches, strict=True):
            setattr(report, dispatch.outcome, getattr(report, dispatch.outcome) + 1)
            if dispatch.executed:
                report.executed += 1
            fields: dict[str, Any] = {"task_id": task.id}
            if dispatch.status is not None:
                fields["status"] = dispatch.status
            if dispatch.attempt is not None:
                fields["attempt"] = dispatch.attempt
            if dispatch.error_code is not None:
                fields["error_code"] = dispatch.error_code
            if dispatch.error_type is not None:
                fields["error_type"] = dispatch.error_type
            if dispatch.level == "error":
                self._log.error(dispatch.event, **fields)
            elif dispatch.level == "warning":
                self._log.warning(dispatch.event, **fields)
            elif dispatch.level == "debug":
                self._log.debug(dispatch.event, **fields)
            else:
                self._log.info(dispatch.event, **fields)

        with self._state_lock:
            self._cycles += 1
            self._last_report = report
            for field_name, value in report.to_dict().items():
                setattr(self._totals, field_name, getattr(self._totals, field_name) + value)
        if self._metrics is not None:
            self._metrics.increment("agent_core_worker_cycles_total")
            for outcome, value in report.to_dict().items():
                if value:
                    self._metrics.increment(
                        "agent_core_worker_cycle_outcomes_total", value, outcome=outcome
                    )
        return report

    def _dispatch(self, task: Task) -> _Dispatch:
        """Execute one task; never raises (every failure becomes an outcome)."""
        try:
            result = self._runtime.execute(task.id)
        except (DuplicateExecutionError, AgentBusyError) as exc:
            # Lost the race for the task, or its agent is already busy: another
            # executor owns it (or will pick it up on a later cycle).
            return _Dispatch(
                outcome="skipped",
                error_code=exc.code,
                level="debug",
                event="worker.task_skipped",
            )
        except AgentCoreError as exc:
            return _Dispatch(
                outcome="errors",
                error_code=exc.code,
                level="warning",
                event="worker.execute_failed",
            )
        except Exception as exc:
            return _Dispatch(
                outcome="errors",
                error_type=type(exc).__name__,
                level="error",
                event="worker.execute_error",
            )
        status = result.task.status
        outcome = {
            TaskStatus.SUCCEEDED: "succeeded",
            TaskStatus.FAILED: "failed",
            TaskStatus.TIMED_OUT: "timed_out",
            TaskStatus.WAITING_APPROVAL: "waiting_approval",
            TaskStatus.RETRY_SCHEDULED: "retry_scheduled",
        }.get(status, "executed")
        return _Dispatch(
            outcome=outcome, executed=True, status=status.value, attempt=result.task.attempt
        )

    # -- introspection ------------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self._state_lock:
            return {
                "running": self.running,
                "recover_on_start": self._recover_on_start,
                "poll_interval_seconds": self._poll_interval,
                "batch_size": self._batch_size,
                "concurrency": self._concurrency,
                "agent_max_concurrent_tasks": self._queue.agent_max_concurrent_tasks,
                "cycles": self._cycles,
                "started_at": format_iso(self._started_at),
                "last_report": self._last_report.to_dict() if self._last_report else None,
                "totals": self._totals.to_dict(),
            }


__all__ = ["TaskWorker", "WorkerReport"]
