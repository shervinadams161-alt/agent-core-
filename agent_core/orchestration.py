"""Task orchestration (Scopes A, J).

A bounded, thread-safe task scheduler with per-call timeouts, cooperative
cancellation, retries, failure isolation, and bounded task history. Python
cannot safely kill arbitrary running threads: a timed-out/cancelled callable
may continue in the background. A semaphore caps those detached calls at
``max_workers``; see the Phase 4 report for this limitation.
"""

from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable

from agent_core.config import AgentConfig
from agent_core.errors import CancellationError, TimeoutError as AgentTimeoutError, ValidationError
from agent_core.security import SecretRedactor, validate_identifier, validate_input, validate_timeout


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


_MAX_RETRIES = 100
_MAX_TASK_RESULT_CHARS = 100_000
_MAX_TASK_ERROR_CHARS = 4096

_TERMINAL = {
    TaskStatus.SUCCEEDED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
    TaskStatus.TIMED_OUT,
}


@dataclass
class Task:
    id: str
    fn: Callable[[], str]
    timeout: float = 30.0
    max_retries: int = 0
    result: str | None = None
    error: str | None = None
    attempts: int = 0
    _status: TaskStatus = field(default=TaskStatus.PENDING, repr=False)
    _cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _state_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def status(self) -> TaskStatus:
        with self._state_lock:
            return self._status

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def cancel(self) -> bool:
        """Request cancellation and publish the terminal state immediately.

        Running Python code cannot be forcibly stopped. Its result is discarded
        if it returns later. A pending executor entry is retained until a worker
        dequeues it, so it continues to consume one bounded queue slot meanwhile.
        """
        with self._state_lock:
            if self._status in _TERMINAL:
                return False
            self._cancel_event.set()
            self._status = TaskStatus.CANCELLED
            self.error = "cancelled"
            self._done_event.set()
            return True


class Orchestrator:
    def __init__(self, config: AgentConfig | None = None):
        if config is not None and not isinstance(config, AgentConfig):
            raise ValidationError("config must be an AgentConfig")
        self.config = config if config is not None else AgentConfig()
        self._lock = threading.Lock()
        self._tasks: dict[str, Task] = {}
        self._queued = 0
        self._executor = ThreadPoolExecutor(
            max_workers=self.config.max_workers,
            thread_name_prefix="agent-core",
        )
        # Timed-out Python callables cannot be killed safely. Keep at most
        # max_workers such helper threads alive at any one time.
        self._call_slots = threading.BoundedSemaphore(self.config.max_workers)
        self._shutdown = False

    def submit(
        self,
        fn: Callable[[], str],
        *,
        timeout: float | None = None,
        max_retries: int = 0,
        task_id: str | None = None,
    ) -> Task:
        if not callable(fn):
            raise ValidationError("fn must be callable")
        if (
            isinstance(max_retries, bool)
            or not isinstance(max_retries, int)
            or not (0 <= max_retries <= _MAX_RETRIES)
        ):
            raise ValidationError(f"max_retries must be an integer in [0, {_MAX_RETRIES}]")
        effective_timeout = validate_timeout(
            self.config.default_timeout if timeout is None else timeout,
            field="timeout",
        )
        tid = f"task-{uuid.uuid4().hex[:12]}" if task_id is None else task_id
        validate_identifier(tid, field="task_id")

        with self._lock:
            if self._shutdown:
                raise ValidationError("orchestrator is shut down")
            if tid in self._tasks:
                raise ValidationError(f"duplicate task id {tid!r}")
            if self._queued >= self.config.max_queue_size:
                raise ValidationError("task queue is full")
            self._prune_history_locked()
            if len(self._tasks) >= self.config.max_task_history:
                raise ValidationError("task history is full; no completed task can be evicted")
            task = Task(id=tid, fn=fn, timeout=effective_timeout, max_retries=max_retries)
            self._tasks[tid] = task
            self._queued += 1
            try:
                # Submit under the same lock used by shutdown so no task is
                # registered without being scheduled during a shutdown race.
                self._executor.submit(self._run_task, task)
            except RuntimeError as exc:
                self._queued -= 1
                self._tasks.pop(tid, None)
                raise ValidationError("orchestrator is shut down") from exc
            return task

    def submit_prompt(
        self,
        provider,
        prompt: str,
        *,
        timeout: float | None = None,
        max_retries: int = 0,
    ) -> Task:
        """Submit a provider completion as an offline-testable task."""
        validate_input(prompt, field="prompt", max_len=100_000)
        if not prompt.strip():
            raise ValidationError("prompt must not be empty")
        effective = validate_timeout(
            self.config.default_timeout if timeout is None else timeout,
            field="timeout",
        )
        if not callable(getattr(provider, "complete", None)):
            raise ValidationError("provider must implement complete(prompt, timeout=...)")
        return self.submit(
            lambda: provider.complete(prompt, timeout=effective).text,
            timeout=effective,
            max_retries=max_retries,
        )

    def _prune_history_locked(self) -> None:
        """Remove oldest terminal records while the configured history is full."""
        while len(self._tasks) >= self.config.max_task_history:
            removable = next(
                (tid for tid, task in self._tasks.items() if task.status in _TERMINAL),
                None,
            )
            if removable is None:
                return
            del self._tasks[removable]

    def _set_terminal(
        self,
        task: Task,
        status: TaskStatus,
        *,
        result: str | None = None,
        error: str | None = None,
    ) -> None:
        with task._state_lock:
            # Cancellation wins races against a late completion/failure.
            if task._cancel_event.is_set():
                task._status = TaskStatus.CANCELLED
                task.result = None
                task.error = "cancelled"
            else:
                task._status = status
                task.result = result
                if error is None:
                    task.error = None
                else:
                    safe_error = SecretRedactor.redact(error)
                    task.error = (
                        safe_error
                        if len(safe_error) <= _MAX_TASK_ERROR_CHARS
                        else safe_error[:_MAX_TASK_ERROR_CHARS] + "...[truncated]"
                    )
            task._done_event.set()

    def _run_task(self, task: Task) -> None:
        with self._lock:
            self._queued -= 1
        with task._state_lock:
            if task._status != TaskStatus.PENDING:
                return
            task._status = TaskStatus.RUNNING

        for attempt in range(task.max_retries + 1):
            if task.cancelled:
                self._set_terminal(task, TaskStatus.CANCELLED, error="cancelled")
                return
            with task._state_lock:
                if task._status == TaskStatus.CANCELLED:
                    return
                task.attempts += 1
            try:
                result = self._call_with_timeout(task)
                if not isinstance(result, str):
                    raise ValidationError("task callable must return a string")
                self._set_terminal(task, TaskStatus.SUCCEEDED, result=result)
                return
            except (AgentTimeoutError, FutureTimeoutError) as exc:
                if task.cancelled:
                    self._set_terminal(task, TaskStatus.CANCELLED, error="cancelled")
                    return
                if attempt < task.max_retries:
                    if task._cancel_event.wait(0.05 * (attempt + 1)):
                        self._set_terminal(task, TaskStatus.CANCELLED, error="cancelled")
                        return
                    continue
                self._set_terminal(task, TaskStatus.TIMED_OUT, error=str(exc))
                return
            except CancellationError:
                self._set_terminal(task, TaskStatus.CANCELLED, error="cancelled")
                return
            except BaseException as exc:  # isolate even BaseException from user callables
                if task.cancelled:
                    self._set_terminal(task, TaskStatus.CANCELLED, error="cancelled")
                    return
                if attempt < task.max_retries:
                    if task._cancel_event.wait(0.05 * (attempt + 1)):
                        self._set_terminal(task, TaskStatus.CANCELLED, error="cancelled")
                        return
                    continue
                self._set_terminal(
                    task,
                    TaskStatus.FAILED,
                    error=f"{type(exc).__name__}: {exc}",
                )
                return

    def _call_with_timeout(self, task: Task) -> str:
        if task.cancelled:
            raise CancellationError("task cancelled before execution")
        deadline = time.monotonic() + task.timeout

        # Acquire in short slices so a cancelled task need not wait for capacity.
        while True:
            if task.cancelled:
                raise CancellationError("task cancelled before execution")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AgentTimeoutError(f"task {task.id} timed out waiting for call capacity")
            if self._call_slots.acquire(timeout=min(0.05, remaining)):
                break

        future: Future = Future()
        call_done = threading.Event()

        def target() -> None:
            try:
                value = task.fn()
                if not isinstance(value, str):
                    raise ValidationError("task callable must return a string")
                validate_input(value, field="task result", max_len=_MAX_TASK_RESULT_CHARS)
                future.set_result(value)
            except BaseException as exc:
                future.set_exception(exc)
            finally:
                self._call_slots.release()
                call_done.set()

        worker = threading.Thread(
            target=target,
            name=f"agent-call-{task.id[:32]}",
            daemon=True,
        )
        try:
            worker.start()
        except BaseException:
            self._call_slots.release()
            raise

        while True:
            if task.cancelled:
                raise CancellationError("task cancelled while running")
            if call_done.is_set():
                # Calling result() only after completion distinguishes an
                # exception raised by user code from a wait timeout.
                return future.result()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AgentTimeoutError(f"task {task.id} exceeded timeout {task.timeout}s")
            call_done.wait(min(0.02, remaining))

    def get(self, task_id: str) -> Task:
        validate_identifier(task_id, field="task_id")
        with self._lock:
            task = self._tasks.get(task_id)
        if task is None:
            from agent_core.errors import NotFoundError

            raise NotFoundError(f"unknown task {task_id!r}")
        return task

    @staticmethod
    def _wait_for_task(task: Task, timeout: float | None = None) -> Task:
        if not task._done_event.wait(timeout):
            raise AgentTimeoutError(f"wait for task {task.id} timed out")
        return task

    def wait(self, task_id: str, *, timeout: float | None = None) -> Task:
        """Wait for a terminal state. Without a timeout, wait until completion."""
        task = self.get(task_id)
        if timeout is not None:
            timeout = validate_timeout(timeout, field="wait timeout")
        return self._wait_for_task(task, timeout)

    def wait_all(self, *, timeout: float | None = None) -> list[Task]:
        if timeout is not None:
            timeout = validate_timeout(timeout, field="wait timeout")
            deadline = time.monotonic() + timeout
        else:
            deadline = None
        with self._lock:
            tasks = list(self._tasks.values())
        results = []
        for task in tasks:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            results.append(self._wait_for_task(task, remaining))
        return results

    def cancel(self, task_id: str) -> bool:
        return self.get(task_id).cancel()

    def list_tasks(self) -> list[Task]:
        with self._lock:
            return list(self._tasks.values())

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
        self._executor.shutdown(wait=wait)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.shutdown()
        return False
