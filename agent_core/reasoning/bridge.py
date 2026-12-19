"""Orchestration bridge connecting the Reasoning Engine to canonical TaskService & Runtime."""

from __future__ import annotations

import concurrent.futures
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ..errors import PermissionDeniedError, PlanningError, ToolNotFoundError
from ..events.bus import EventBus
from ..models import TaskStatus as CanonicalTaskStatus
from ..tasks.service import TaskService
from .graph import DependencyGraph
from .models import Goal, Plan, TaskSpec

if TYPE_CHECKING:
    from ..agents.service import AgentService
    from ..runtime.executor import SequentialRuntime
    from ..tools.registry import ToolRegistry
    from .goals import GoalManager


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class OrchestratorConfig:
    max_workers: int = 4
    default_timeout: float = 30.0


@dataclass
class TaskHandle:
    task_id: str
    _future: concurrent.futures.Future[str]
    _cancel_event: threading.Event
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _status: TaskStatus = TaskStatus.RUNNING
    _result: str | None = None
    _error: str | None = None
    attempts: int = 1

    @property
    def status(self) -> TaskStatus:
        self._refresh()
        with self._lock:
            return self._status

    @property
    def result(self) -> str | None:
        self._refresh()
        with self._lock:
            return self._result

    @property
    def error(self) -> str | None:
        self._refresh()
        with self._lock:
            return self._error

    def cancel(self) -> None:
        self._cancel_event.set()
        self._future.cancel()
        with self._lock:
            if self._status in (TaskStatus.PENDING, TaskStatus.RUNNING):
                self._status = TaskStatus.CANCELLED

    def _refresh(self) -> None:
        if not self._future.done():
            return
        with self._lock:
            if self._status in (
                TaskStatus.SUCCEEDED,
                TaskStatus.FAILED,
                TaskStatus.TIMED_OUT,
                TaskStatus.CANCELLED,
            ):
                return
            if self._future.cancelled() or self._cancel_event.is_set():
                self._status = TaskStatus.CANCELLED
                return
            exc = self._future.exception()
            if exc is None:
                self._result = str(self._future.result())
                self._status = TaskStatus.SUCCEEDED
            elif isinstance(exc, TimeoutError):
                self._error = str(exc) or "task timed out"
                self._status = TaskStatus.TIMED_OUT
            else:
                self._error = str(exc) or type(exc).__name__
                self._status = TaskStatus.FAILED


@runtime_checkable
class PlanOrchestrator(Protocol):
    config: OrchestratorConfig

    def submit(
        self,
        fn: Callable[[], str],
        *,
        name: str = "",
        timeout: float | None = None,
        max_retries: int = 0,
        cancellation_event: threading.Event | None = None,
    ) -> TaskHandle: ...


class ThreadPoolPlanOrchestrator:
    """Bounded parallel orchestrator for executing validated reasoning plans."""

    def __init__(self, config: OrchestratorConfig | None = None) -> None:
        self.config = config if config is not None else OrchestratorConfig()
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, self.config.max_workers),
            thread_name_prefix="reasoning-exec",
        )

    def submit(
        self,
        fn: Callable[[], str],
        *,
        name: str = "",
        timeout: float | None = None,
        max_retries: int = 0,
        cancellation_event: threading.Event | None = None,
    ) -> TaskHandle:
        cancel = cancellation_event if cancellation_event is not None else threading.Event()
        effective_timeout = timeout if timeout is not None else self.config.default_timeout

        handle_box: list[TaskHandle] = []

        def _invoke_with_timeout() -> str:
            if effective_timeout <= 0:
                return str(fn())
            outcome: list[tuple[bool, Any]] = []

            def _target() -> None:
                try:
                    outcome.append((True, fn()))
                except Exception as exc:
                    outcome.append((False, exc))

            runner = threading.Thread(target=_target, daemon=True)
            runner.start()
            runner.join(timeout=effective_timeout)
            if runner.is_alive():
                raise TimeoutError(f"task {name or 'step'} exceeded {effective_timeout}s")
            if not outcome:
                raise RuntimeError(f"task {name or 'step'} exited without a result")
            ok, value = outcome[0]
            if not ok:
                raise value
            return str(value)

        def _run() -> str:
            last_exc: Exception | None = None
            total_attempts = max(0, max_retries) + 1
            for attempt in range(1, total_attempts + 1):
                if cancel.is_set():
                    raise RuntimeError("cancelled before start")
                if handle_box:
                    with handle_box[0]._lock:
                        handle_box[0].attempts = attempt
                try:
                    return _invoke_with_timeout()
                except Exception as exc:
                    last_exc = exc
            assert last_exc is not None
            raise last_exc

        fut = self._pool.submit(_run)
        handle = TaskHandle(
            task_id=f"rt_{uuid.uuid4().hex[:12]}",
            _future=fut,
            _cancel_event=cancel,
        )
        handle_box.append(handle)
        return handle

    def close(self) -> None:
        self._pool.shutdown(wait=False)


class ReasoningOrchestrationBridge:
    """Compiles and executes validated Reasoning Plans through canonical TaskService & Runtime."""

    def __init__(
        self,
        task_service: TaskService,
        events: EventBus | None = None,
        *,
        tool_registry: ToolRegistry | None = None,
        agent_service: AgentService | None = None,
    ) -> None:
        self._tasks = task_service
        self._events = events
        self._tools = tool_registry
        self._agents = agent_service

    def _resolve_tool(
        self,
        spec: TaskSpec,
        *,
        agent_id: str | None = None,
        tool_mapping: Mapping[str, str] | None = None,
    ) -> str:
        mapping = tool_mapping or {}
        tool_name = mapping.get(spec.id) or mapping.get(spec.action) or spec.action
        if not tool_name or not isinstance(tool_name, str) or not tool_name.strip():
            raise PlanningError(f"Planned task {spec.id!r} has no executable tool or action")

        if self._tools is not None:
            try:
                registered = self._tools.get(tool_name)
            except ToolNotFoundError as exc:
                raise PlanningError(
                    f"Planned task {spec.id!r} references unregistered tool {tool_name!r}"
                ) from exc
            if registered is None:
                raise PlanningError(
                    f"Planned task {spec.id!r} references unregistered tool {tool_name!r}"
                )
            if not self._tools.is_enabled(tool_name):
                raise PlanningError(
                    f"Planned task {spec.id!r} references disabled tool {tool_name!r}"
                )

        if agent_id is not None and self._agents is not None:
            agent = self._agents.get(agent_id)
            if tool_name not in agent.allowed_tools:
                raise PermissionDeniedError(
                    f"Agent {agent_id!r} is not authorized to execute planned tool {tool_name!r}",
                    details={"agent_id": agent_id, "tool": tool_name, "step_id": spec.id},
                )
        return tool_name

    def compile_plan_to_task_input(
        self,
        goal: Goal,
        plan: Plan,
        *,
        agent_id: str | None = None,
        tool_mapping: Mapping[str, str] | None = None,
        arguments_by_step: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Convert a reasoning Plan into a dependency-ordered canonical TaskService input dict."""
        if not plan.tasks:
            raise PlanningError("Cannot compile an empty plan to task input")

        by_id = {t.id: t for t in plan.tasks}
        ordered_task_ids = DependencyGraph(plan.tasks).topological_order()
        step_args_map = arguments_by_step or {}
        steps: list[dict[str, Any]] = []
        for task_id in ordered_task_ids:
            spec = by_id[task_id]
            resolved_tool = self._resolve_tool(
                spec,
                agent_id=agent_id,
                tool_mapping=tool_mapping,
            )
            raw_args = step_args_map.get(spec.id)
            args = dict(raw_args) if raw_args is not None else {}
            if self._tools is not None:
                tool_spec = self._tools.spec(resolved_tool)
                props = (
                    tool_spec.input_schema.get("properties", {})
                    if isinstance(tool_spec.input_schema, dict)
                    else {}
                )
                if isinstance(props, dict):
                    for prop_name, prop_schema in props.items():
                        if (
                            prop_name not in args
                            and isinstance(prop_schema, dict)
                            and "default" in prop_schema
                        ):
                            args[prop_name] = prop_schema["default"]
                try:
                    self._tools.validate(resolved_tool, args)
                except Exception as exc:
                    raise PlanningError(
                        f"Invalid arguments for planned step {spec.id!r} "
                        f"(tool {resolved_tool!r}): {exc}"
                    ) from exc
            step_payload: dict[str, Any] = {
                "id": spec.id,
                "tool": resolved_tool,
                "arguments": args,
            }
            if spec.dependencies:
                step_payload["depends_on"] = list(spec.dependencies)
            steps.append(step_payload)
        return {"steps": steps}

    def materialize_task(
        self,
        *,
        agent_id: str,
        session_id: str,
        goal: Goal,
        plan: Plan,
        tool_mapping: Mapping[str, str] | None = None,
        arguments_by_step: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> Any:
        """Persist a canonical Task backed by a validated, capability-checked Reasoning Plan."""
        payload = self.compile_plan_to_task_input(
            goal,
            plan,
            agent_id=agent_id,
            tool_mapping=tool_mapping,
            arguments_by_step=arguments_by_step,
        )
        task = self._tasks.create(
            agent_id=agent_id,
            session_id=session_id,
            title=goal.description[:80],
            input=payload,
            metadata={
                "goal_id": goal.id,
                "plan_id": plan.id,
                "strategy_id": plan.strategy_id,
                "plan_revision": plan.revision,
            },
        )
        # TaskService.create() already emits EventType.TASK_CREATED atomically.
        return task

    def execute_plan_via_runtime(
        self,
        *,
        goal_manager: GoalManager,
        runtime: SequentialRuntime,
        agent_id: str,
        session_id: str,
        goal: Goal,
        plan: Plan,
        tool_mapping: Mapping[str, str] | None = None,
        arguments_by_step: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> Any:
        """Materialize, enqueue, and execute a plan via SequentialRuntime, updating Goal state."""
        task = self.materialize_task(
            agent_id=agent_id,
            session_id=session_id,
            goal=goal,
            plan=plan,
            tool_mapping=tool_mapping,
            arguments_by_step=arguments_by_step,
        )
        self._tasks.enqueue(task.id)
        report = runtime.execute(task.id)
        executed = report.task

        if executed.status == CanonicalTaskStatus.SUCCEEDED:
            from .evaluation import SelfEvaluator

            res_str = str(executed.result or "succeeded")
            goal_manager.complete(
                goal.id, result=res_str, evaluation=SelfEvaluator().evaluate(res_str, goal.criteria)
            )
        elif executed.status == CanonicalTaskStatus.CANCELLED:
            goal_manager.cancel(goal.id)
        elif executed.status in (CanonicalTaskStatus.FAILED, CanonicalTaskStatus.TIMED_OUT):
            err_msg = (
                executed.error.get("message")
                if isinstance(executed.error, dict)
                else executed.error
            )
            goal_manager.fail(goal.id, str(err_msg or executed.status.value))
        return report
