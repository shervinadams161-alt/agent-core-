"""Plan execution adapter over the existing bounded Orchestrator."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from agent_core.errors import ValidationError
from agent_core.reasoning._validators import validate_identifier, validate_input, validate_timeout
from agent_core.reasoning.bridge import (
    PlanOrchestrator,
    TaskHandle,
    TaskStatus,
    ThreadPoolPlanOrchestrator,
)
from agent_core.reasoning.config import ReasoningConfig
from agent_core.reasoning.graph import DependencyGraph
from agent_core.reasoning.models import ExecutionStatus, Plan, TaskOutcome, TaskRunStatus, TaskSpec


@dataclass(frozen=True)
class TaskContext:
    """Execution-only context; planning remains independent of runtime state."""

    dependency_results: Mapping[str, str]
    timeout: float
    cancellation_event: threading.Event

    def __post_init__(self) -> None:
        if not isinstance(self.dependency_results, Mapping):
            raise ValidationError("dependency_results must be a mapping")
        dependencies = {}
        for task_id, result in self.dependency_results.items():
            validate_identifier(task_id, field="dependency task id")
            validate_input(result, field="dependency result", max_len=100_000)
            dependencies[task_id] = result
        object.__setattr__(self, "dependency_results", MappingProxyType(dependencies))
        object.__setattr__(self, "timeout", validate_timeout(self.timeout, field="task timeout"))
        if not callable(getattr(self.cancellation_event, "is_set", None)) or not callable(
            getattr(self.cancellation_event, "wait", None)
        ):
            raise ValidationError("cancellation_event must support is_set() and wait()")


@runtime_checkable
class TaskHandler(Protocol):
    def __call__(self, task: TaskSpec, context: TaskContext) -> str:
        """Execute one task using only declared dependencies and bounded context."""
        ...


@dataclass(frozen=True)
class PlanExecutionResult:
    status: ExecutionStatus
    outcomes: Mapping[str, TaskOutcome] = field(default_factory=dict)
    outputs: Mapping[str, str] = field(default_factory=dict)
    error: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, ExecutionStatus):
            raise ValidationError("status must be ExecutionStatus")
        object.__setattr__(self, "outcomes", MappingProxyType(dict(self.outcomes)))
        object.__setattr__(self, "outputs", MappingProxyType(dict(self.outputs)))


class PlanExecutor:
    """Submit dependency-ready plan batches to the shared Orchestrator.

    The executor contains no model/provider code. Cancellation and deadlines
    are observed between short polling intervals; running Python callables
    remain subject to the Orchestrator's cooperative cancellation limits.
    """

    def __init__(
        self,
        orchestrator: PlanOrchestrator | None = None,
        config: ReasoningConfig | None = None,
        *,
        clock: Callable[[], float] = time.time,
        poll_interval: float = 0.001,
    ) -> None:
        self.orchestrator = (
            orchestrator if orchestrator is not None else ThreadPoolPlanOrchestrator()
        )
        if not isinstance(self.orchestrator, PlanOrchestrator):
            raise ValidationError("orchestrator must implement PlanOrchestrator")
        self.config = config if config is not None else ReasoningConfig()
        if not isinstance(self.config, ReasoningConfig):
            raise ValidationError("config must be a ReasoningConfig")
        if not callable(clock):
            raise ValidationError("clock must be callable")
        self._clock = clock
        self._poll_interval = validate_timeout(poll_interval, field="poll_interval", maximum=1.0)

    def execute(
        self,
        plan: Plan,
        handler: TaskHandler,
        *,
        cancellation_event: threading.Event | None = None,
    ) -> PlanExecutionResult:
        if not isinstance(plan, Plan):
            raise ValidationError("plan must be a Plan")
        if not callable(handler):
            raise ValidationError("handler must be callable")
        cancel = cancellation_event if cancellation_event is not None else threading.Event()
        outputs = dict(plan.completed_results)
        outcomes: dict[str, TaskOutcome] = {}
        by_id = {task.id: task for task in plan.tasks}
        max_parallel = min(self.config.max_parallel_tasks, self.orchestrator.config.max_workers)
        self._validate_batches(
            plan,
            by_id,
            outputs,
            max_parallel=max_parallel,
            max_tasks=self.config.max_tasks_per_plan,
        )
        if cancel.is_set():
            self._mark_unstarted(by_id, outcomes, TaskRunStatus.CANCELLED, "goal cancelled")
            return PlanExecutionResult(
                ExecutionStatus.CANCELLED, outcomes, outputs, "goal cancelled"
            )

        task_timeout = self.config.task_timeout or self.orchestrator.config.default_timeout
        attempt_retries = self.config.max_task_attempts - 1
        for batch in plan.batches:
            if cancel.is_set():
                self._mark_unstarted(by_id, outcomes, TaskRunStatus.CANCELLED, "goal cancelled")
                return PlanExecutionResult(
                    ExecutionStatus.CANCELLED, outcomes, outputs, "goal cancelled"
                )
            if self._deadline_expired(plan.deadline_at):
                self._mark_unstarted(
                    by_id, outcomes, TaskRunStatus.TIMED_OUT, "goal deadline expired"
                )
                return PlanExecutionResult(
                    ExecutionStatus.TIMED_OUT, outcomes, outputs, "goal deadline expired"
                )

            submitted: dict[str, tuple[TaskSpec, TaskHandle]] = {}
            for task_id in batch:
                spec = by_id[task_id]
                if not all(dependency in outputs for dependency in spec.dependencies):
                    outcomes[task_id] = TaskOutcome(
                        task=spec,
                        status=TaskRunStatus.SKIPPED,
                        error="dependency output is unavailable",
                    )
                    continue
                remaining = self._remaining(plan.deadline_at)
                if remaining is not None and remaining <= 0:
                    outcomes[task_id] = TaskOutcome(
                        task=spec,
                        status=TaskRunStatus.TIMED_OUT,
                        error="goal deadline expired before submission",
                    )
                    continue
                effective_timeout = (
                    task_timeout if remaining is None else min(task_timeout, remaining)
                )
                task_context = TaskContext(
                    dependency_results={
                        dependency: outputs[dependency] for dependency in spec.dependencies
                    },
                    timeout=effective_timeout,
                    cancellation_event=cancel,
                )
                try:

                    def run_handler(
                        task_spec: TaskSpec = spec,
                        context: TaskContext = task_context,
                    ) -> str:
                        return handler(task_spec, context)

                    scheduled = self.orchestrator.submit(
                        run_handler,
                        timeout=effective_timeout,
                        max_retries=attempt_retries,
                    )
                    submitted[task_id] = (spec, scheduled)
                except Exception as exc:
                    outcomes[task_id] = TaskOutcome(
                        task=spec,
                        status=TaskRunStatus.FAILED,
                        error=f"submission failed: {type(exc).__name__}",
                    )

            terminal_error = self._wait_batch(submitted, outcomes, outputs, plan, cancel)
            if terminal_error is not None:
                status, message = terminal_error
                if status == ExecutionStatus.CANCELLED:
                    self._mark_unstarted(by_id, outcomes, TaskRunStatus.CANCELLED, message)
                else:
                    self._mark_unstarted(
                        by_id, outcomes, TaskRunStatus.SKIPPED, "not scheduled after prior failure"
                    )
                return PlanExecutionResult(status, outcomes, outputs, message)
            if any(
                outcome.status
                in (
                    TaskRunStatus.FAILED,
                    TaskRunStatus.TIMED_OUT,
                    TaskRunStatus.CANCELLED,
                    TaskRunStatus.SKIPPED,
                )
                for outcome in outcomes.values()
            ):
                status = self._status_from_outcomes(outcomes)
                if status == ExecutionStatus.CANCELLED:
                    self._mark_unstarted(by_id, outcomes, TaskRunStatus.CANCELLED, "goal cancelled")
                else:
                    self._mark_unstarted(
                        by_id, outcomes, TaskRunStatus.SKIPPED, "not scheduled after prior failure"
                    )
                return PlanExecutionResult(status, outcomes, outputs, self._first_error(outcomes))

        return PlanExecutionResult(ExecutionStatus.SUCCEEDED, outcomes, outputs)

    def _wait_batch(
        self,
        submitted: dict[str, tuple[TaskSpec, TaskHandle]],
        outcomes: dict[str, TaskOutcome],
        outputs: dict[str, str],
        plan: Plan,
        cancel: threading.Event,
    ) -> tuple[ExecutionStatus, str] | None:
        pending = dict(submitted)
        while pending:
            if cancel.is_set():
                for _, scheduled in pending.values():
                    scheduled.cancel()
                self._collect_finished(pending, outcomes, outputs, cancelled=True)
                return ExecutionStatus.CANCELLED, "goal cancelled"
            if self._deadline_expired(plan.deadline_at):
                for _, scheduled in pending.values():
                    scheduled.cancel()
                self._collect_finished(pending, outcomes, outputs, timed_out=True)
                return ExecutionStatus.TIMED_OUT, "goal deadline expired"
            finished = self._collect_finished(pending, outcomes, outputs)
            if not finished:
                cancel.wait(self._poll_interval)
        return None

    @staticmethod
    def _collect_finished(
        pending: dict[str, tuple[TaskSpec, TaskHandle]],
        outcomes: dict[str, TaskOutcome],
        outputs: dict[str, str],
        *,
        cancelled: bool = False,
        timed_out: bool = False,
    ) -> bool:
        finished_ids = []
        for task_id, (spec, scheduled) in pending.items():
            status = scheduled.status
            if status == TaskStatus.SUCCEEDED:
                result = scheduled.result
                assert result is not None
                outcome = TaskOutcome(
                    spec, TaskRunStatus.SUCCEEDED, result=result, attempts=scheduled.attempts
                )
                outcomes[task_id] = outcome
                outputs[task_id] = result
                finished_ids.append(task_id)
            elif status == TaskStatus.FAILED:
                outcomes[task_id] = TaskOutcome(
                    spec, TaskRunStatus.FAILED, error=scheduled.error, attempts=scheduled.attempts
                )
                finished_ids.append(task_id)
            elif status == TaskStatus.TIMED_OUT:
                outcomes[task_id] = TaskOutcome(
                    spec,
                    TaskRunStatus.TIMED_OUT,
                    error=scheduled.error,
                    attempts=scheduled.attempts,
                )
                finished_ids.append(task_id)
            elif status == TaskStatus.CANCELLED or cancelled or timed_out:
                run_status = TaskRunStatus.TIMED_OUT if timed_out else TaskRunStatus.CANCELLED
                message = "goal deadline expired" if timed_out else "goal cancelled"
                outcomes[task_id] = TaskOutcome(
                    spec, run_status, error=message, attempts=scheduled.attempts
                )
                finished_ids.append(task_id)
        for task_id in finished_ids:
            pending.pop(task_id, None)
        return bool(finished_ids)

    @staticmethod
    def _validate_batches(
        plan: Plan,
        by_id: dict[str, TaskSpec],
        completed: Mapping[str, str],
        *,
        max_parallel: int,
        max_tasks: int,
    ) -> None:
        if len(by_id) > max_tasks:
            raise ValidationError("plan exceeds the configured task-count limit")
        flattened = [task_id for batch in plan.batches for task_id in batch]
        if len(flattened) != len(set(flattened)) or set(flattened) != set(by_id):
            raise ValidationError("plan batches must schedule every task exactly once")
        effective_parallel = min(max_parallel, plan.max_parallel_tasks)
        if any(len(batch) > effective_parallel for batch in plan.batches):
            raise ValidationError("plan batch exceeds the configured execution parallelism")
        for batch in plan.batches:
            used: dict[str, int] = {}
            for task_id in batch:
                for name, demand in by_id[task_id].resources.items():
                    used[name] = used.get(name, 0) + demand
                    if used[name] > plan.resource_capacities.get(name, 0):
                        raise ValidationError(
                            f"plan batch exceeds the declared {name} resource capacity"
                        )
        graph = DependencyGraph(plan.tasks, completed_ids=completed)
        if not graph.valid:
            raise ValidationError("plan has invalid task dependencies")
        done = set(completed)
        for batch in plan.batches:
            for task_id in batch:
                if not all(dependency in done for dependency in by_id[task_id].dependencies):
                    raise ValidationError(f"plan batch violates dependency order for {task_id!r}")
            done.update(batch)

    def _remaining(self, deadline_at: float | None) -> float | None:
        if deadline_at is None:
            return None
        return float(deadline_at) - float(self._clock())

    def _deadline_expired(self, deadline_at: float | None) -> bool:
        remaining = self._remaining(deadline_at)
        return remaining is not None and remaining <= 0

    @staticmethod
    def _mark_unstarted(
        by_id: Mapping[str, TaskSpec],
        outcomes: dict[str, TaskOutcome],
        status: TaskRunStatus,
        message: str,
    ) -> None:
        for task_id, spec in by_id.items():
            if task_id not in outcomes:
                outcomes[task_id] = TaskOutcome(spec, status, error=message)

    @staticmethod
    def _status_from_outcomes(
        outcomes: Mapping[str, TaskOutcome],
    ) -> ExecutionStatus:
        statuses = {outcome.status for outcome in outcomes.values()}
        if TaskRunStatus.CANCELLED in statuses:
            return ExecutionStatus.CANCELLED
        if TaskRunStatus.TIMED_OUT in statuses:
            return ExecutionStatus.TIMED_OUT
        return ExecutionStatus.FAILED

    @staticmethod
    def _first_error(outcomes: Mapping[str, TaskOutcome]) -> str:
        return next(
            (outcome.error for outcome in outcomes.values() if outcome.error),
            "task execution failed",
        )
