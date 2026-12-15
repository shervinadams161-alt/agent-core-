"""Cancellation consistency tests (Phase 1.1).

Documented behavior (see docs/LIFECYCLE.md "Cancellation"):

* Cancellation is cooperative and checked at every step boundary.
* A tool step already executing runs to completion and is recorded — it is
  not preempted.
* No subsequent step starts once cancellation is observed.
* The task stays ``cancelled`` (a racing runtime finish never overwrites it).
* The agent is restored from ``busy`` to ``ready`` (unless the operator
  suspended it, in which case that state is preserved).
* Execution history remains consistent: every executed step has a row, and no
  row exists for a step that never started.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import ConflictError
from agent_core.models import AgentStatus, TaskStatus
from agent_core.tools.base import ToolContext, ToolResult, ToolSpec


class _HookedTool:
    """Tool whose behavior is supplied by a callback; used to interleave cancels."""

    def __init__(self, name: str, callback: Any) -> None:
        self._callback = callback
        self.spec = ToolSpec(
            name=name,
            description="test tool",
            input_schema={
                "type": "object",
                "properties": {"label": {"type": "string"}},
                "additionalProperties": False,
            },
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        return self._callback(arguments, context)


def _setup(container: Container, tool_names: set[str]):
    agent = container.agents.register(
        RegisterAgentRequest(name="cancel-agent", allowed_tools=frozenset(tool_names))
    )
    session = container.sessions.create(agent_id=agent.id, title="cancel")
    session = container.sessions.activate(session.id)
    return agent, session


def _two_step_task(container: Container, agent_id: str, session_id: str):
    task = container.tasks.create(
        agent_id=agent_id,
        session_id=session_id,
        title="two steps",
        input={
            "steps": [
                {"tool": "hooked", "arguments": {"label": "first"}},
                {"tool": "hooked", "arguments": {"label": "second"}},
            ]
        },
    )
    container.tasks.enqueue(task.id)
    return task


class TestCancelDuringExecution:
    def test_cancel_inside_running_tool_stops_subsequent_steps(self, container: Container) -> None:
        calls: list[str] = []

        def callback(arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
            calls.append(str(arguments["label"]))
            if arguments["label"] == "first":
                # The operator cancels while step 1 is in flight (same process).
                container.tasks.cancel(context.task_id, reason="operator cancelled mid-run")
            return ToolResult.success({"label": arguments["label"]})

        container.registry.register(_HookedTool("hooked", callback))
        agent, session = _setup(container, {"hooked"})
        task = _two_step_task(container, agent.id, session.id)

        report = container.runtime.execute(task.id)

        # In-flight step completed and was recorded; the second never started.
        assert calls == ["first"]
        assert report.completed is False
        assert report.task.status is TaskStatus.CANCELLED
        history = container.tasks.history(task.id)
        assert [e["tool_name"] for e in history.tool_executions] == ["hooked"]
        assert [e["arguments"] for e in history.tool_executions] == [{"label": "first"}]
        assert history.tool_executions[0]["ok"] is True
        assert history.task.tool_calls == 1
        assert [t.to_status for t in history.transitions] == [
            TaskStatus.CREATED,
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.CANCELLED,
        ]
        # Agent restored from busy.
        assert container.agents.get(agent.id).status is AgentStatus.READY

    def test_cancel_on_last_step_never_overwrites_cancelled_with_succeeded(
        self, container: Container
    ) -> None:
        def callback(arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
            container.tasks.cancel(context.task_id, reason="cancel during final step")
            return ToolResult.success({"label": arguments["label"]})

        container.registry.register(_HookedTool("hooked", callback))
        agent, session = _setup(container, {"hooked"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="single step",
            input={"tool": "hooked", "arguments": {"label": "only"}},
        )
        container.tasks.enqueue(task.id)

        report = container.runtime.execute(task.id)

        assert report.completed is False
        assert report.task.status is TaskStatus.CANCELLED
        assert container.tasks.get(task.id).status is TaskStatus.CANCELLED
        # The step itself completed and is in the history.
        executions = container.tasks.history(task.id).tool_executions
        assert len(executions) == 1
        assert executions[0]["ok"] is True
        assert container.tasks.history(task.id).task.result is None
        assert container.agents.get(agent.id).status is AgentStatus.READY

    def test_cancel_from_another_thread_lets_inflight_tool_finish(
        self, container: Container
    ) -> None:
        """An already-running tool is NOT interrupted; it finishes and is recorded."""
        started = threading.Event()
        release = threading.Event()
        finished: list[bool] = []

        def callback(arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
            if arguments["label"] == "first":
                started.set()
                assert release.wait(timeout=5), "test did not release the tool"
                finished.append(True)
            return ToolResult.success({"label": arguments["label"]})

        container.registry.register(_HookedTool("hooked", callback))
        agent, session = _setup(container, {"hooked"})
        task = _two_step_task(container, agent.id, session.id)

        result: dict[str, Any] = {}

        def run() -> None:
            result["report"] = container.runtime.execute(task.id)

        runner = threading.Thread(target=run)
        runner.start()
        assert started.wait(timeout=5), "tool never started"

        # Cancel while the tool is blocked inside execute().
        cancelled = container.tasks.cancel(task.id, reason="cancel while running")
        assert cancelled.status is TaskStatus.CANCELLED
        assert container.tasks.get(task.id).status is TaskStatus.CANCELLED

        release.set()
        runner.join(timeout=5)

        report = result["report"]
        # The in-flight tool completed (not interrupted) and was recorded.
        assert finished == [True]
        assert report.completed is False
        assert report.task.status is TaskStatus.CANCELLED
        executions = container.tasks.history(task.id).tool_executions
        assert [e["arguments"] for e in executions] == [{"label": "first"}]
        assert executions[0]["ok"] is True
        # The cancelled task was not overwritten by the runtime finishing.
        assert container.tasks.get(task.id).status is TaskStatus.CANCELLED
        assert container.agents.get(agent.id).status is AgentStatus.READY

    def test_agent_suspended_during_run_is_not_resurrected_by_cancel(
        self, container: Container
    ) -> None:
        def callback(arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
            # Operator suspends the agent, then cancels the task, mid-step.
            container.agents.transition(context.agent_id, AgentStatus.SUSPENDED, reason="pause")
            container.tasks.cancel(context.task_id, reason="stop")
            return ToolResult.success({"label": arguments["label"]})

        container.registry.register(_HookedTool("hooked", callback))
        agent, session = _setup(container, {"hooked"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="suspended mid-run",
            input={"tool": "hooked", "arguments": {"label": "only"}},
        )
        container.tasks.enqueue(task.id)

        report = container.runtime.execute(task.id)

        assert report.task.status is TaskStatus.CANCELLED
        # Suspension is preserved: release only acts on a BUSY agent.
        assert container.agents.get(agent.id).status is AgentStatus.SUSPENDED


class TestCancelledTaskImmutability:
    def test_cancelled_task_cannot_be_executed_or_resumed(self, container: Container) -> None:
        from agent_core.errors import DuplicateExecutionError

        agent, session = _setup(container, {"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="cancelled",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        container.tasks.enqueue(task.id)
        container.tasks.cancel(task.id, reason="stop")

        for action in (
            lambda: container.runtime.execute(task.id),
            lambda: container.runtime.resume_after_approval(task.id),
        ):
            try:
                action()
            except DuplicateExecutionError:
                pass
            else:  # pragma: no cover - the assertion below is the point
                raise AssertionError("cancelled task must not execute")
        assert container.tasks.get(task.id).status is TaskStatus.CANCELLED

    def test_cancel_after_success_is_a_conflict(self, container: Container) -> None:
        agent, session = _setup(container, {"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="will succeed",
            input={"tool": "echo", "arguments": {"message": "done"}},
        )
        container.tasks.enqueue(task.id)
        container.runtime.execute(task.id)
        assert container.tasks.get(task.id).status is TaskStatus.SUCCEEDED
        try:
            container.tasks.cancel(task.id, reason="too late")
        except ConflictError:
            pass
        else:  # pragma: no cover
            raise AssertionError("cancel of a terminal task must conflict")
        assert container.tasks.get(task.id).status is TaskStatus.SUCCEEDED

    def test_task_transition_is_compare_and_set(self, container: Container) -> None:
        agent, session = _setup(container, {"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="cas",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        repo = container.uow.tasks
        # Stale expected status: repository refuses the write.
        assert (
            repo.transition(
                task.with_status(TaskStatus.CANCELLED, at=task.created_at),
                expected_status=TaskStatus.RUNNING,
            )
            is False
        )
        assert container.tasks.get(task.id).status is TaskStatus.CREATED
        # Correct expected status: applied.
        assert (
            repo.transition(
                task.with_status(TaskStatus.QUEUED, at=task.created_at),
                expected_status=TaskStatus.CREATED,
            )
            is True
        )
        assert container.tasks.get(task.id).status is TaskStatus.QUEUED

    def test_cancel_does_not_overwrite_already_terminal_task(self, container: Container) -> None:
        agent, session = _setup(container, {"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="race",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        container.tasks.enqueue(task.id)
        container.runtime.execute(task.id)
        # Another actor marks it cancelled at the storage level behind the service.
        container.uow.db.execute("UPDATE tasks SET status = 'cancelled' WHERE id = ?", (task.id,))
        # The service validates against the real current state: it is terminal.
        try:
            container.tasks.cancel(task.id)
        except ConflictError:
            pass
        else:  # pragma: no cover
            raise AssertionError("terminal task must not be cancelled")
        assert container.tasks.get(task.id).status is TaskStatus.CANCELLED
