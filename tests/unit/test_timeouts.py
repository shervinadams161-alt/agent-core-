"""Timeout tests: tool-level bounds, task deadlines and containment semantics."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Mapping
from typing import Any

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.models import TaskStatus
from agent_core.providers.mock import MockProvider
from agent_core.providers.registry import ProviderRegistry
from agent_core.providers.router import ModelRouter
from agent_core.tools.base import ToolContext, ToolError, ToolResult, ToolSpec
from agent_core.tools.registry import ToolRegistry


class SlowTool:
    """Sleeps, records the thread it ran on and signals when it finally returns."""

    def __init__(self, name: str = "slow", *, timeout_seconds: float | None = None) -> None:
        self.finished = threading.Event()
        self.thread_names: list[str] = []
        self.spec = ToolSpec(
            name=name,
            description="sleeps",
            input_schema={
                "type": "object",
                "properties": {"seconds": {"type": "number"}},
                "additionalProperties": False,
            },
            timeout_seconds=timeout_seconds,
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        self.thread_names.append(threading.current_thread().name)
        try:
            time.sleep(float(arguments.get("seconds", 0.0)))
            return ToolResult.success({"slept": arguments.get("seconds", 0.0)})
        finally:
            self.finished.set()


def _setup(container: Container, *, allowed: set[str]):
    agent = container.agents.register(
        RegisterAgentRequest(name="timeout-agent", allowed_tools=frozenset(allowed))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
    return agent, session


class TestRegistryTimeout:
    def test_bounded_call_returns_tool_timeout(self) -> None:
        registry = ToolRegistry()
        tool = SlowTool()
        registry.register(tool)
        result, duration = registry.execute(
            "slow",
            {"seconds": 1.5},
            ToolContext(task_id="t", agent_id="a", session_id="s"),
            timeout_seconds=0.05,
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error["code"] == "tool_timeout"
        assert result.error["details"]["timeout_seconds"] == 0.05
        assert duration < 2000
        # containment, not preemption: the late call still finishes on its own
        assert tool.finished.wait(timeout=5) is True

    def test_fast_call_is_unaffected(self) -> None:
        registry = ToolRegistry()
        registry.register(SlowTool())
        result, _ = registry.execute(
            "slow",
            {"seconds": 0},
            ToolContext(task_id="t", agent_id="a", session_id="s"),
            timeout_seconds=5,
        )
        assert result.ok is True

    def test_unbounded_call_runs_on_the_calling_thread(self) -> None:
        registry = ToolRegistry()
        tool = SlowTool()
        registry.register(tool)
        registry.execute(
            "slow", {"seconds": 0}, ToolContext(task_id="t", agent_id="a", session_id="s")
        )
        assert tool.thread_names == [threading.current_thread().name]

    def test_bounded_call_runs_on_a_dedicated_daemon_thread(self) -> None:
        registry = ToolRegistry()
        tool = SlowTool()
        registry.register(tool)
        registry.execute(
            "slow",
            {"seconds": 0},
            ToolContext(task_id="t", agent_id="a", session_id="s"),
            timeout_seconds=5,
        )
        assert tool.thread_names == ["tool:slow"]

    def test_effective_timeout_precedence(self) -> None:
        registry = ToolRegistry(default_timeout_seconds=2.0)
        registry.register(SlowTool("plain"))
        registry.register(SlowTool("declared", timeout_seconds=0.5))
        assert registry.effective_timeout("plain") == 2.0
        assert registry.effective_timeout("declared") == 0.5
        bare = ToolRegistry()
        bare.register(SlowTool("plain"))
        assert bare.effective_timeout("plain") is None

    def test_registry_default_applies_without_explicit_timeout(self) -> None:
        registry = ToolRegistry(default_timeout_seconds=0.05)
        registry.register(SlowTool())
        result, _ = registry.execute(
            "slow", {"seconds": 1.5}, ToolContext(task_id="t", agent_id="a", session_id="s")
        )
        assert result.ok is False and result.error is not None
        assert result.error["code"] == "tool_timeout"

    def test_arguments_are_validated_before_the_clock_starts(self) -> None:
        registry = ToolRegistry()
        registry.register(SlowTool())
        result, duration = registry.execute(
            "slow",
            {"seconds": "not-a-number"},
            ToolContext(task_id="t", agent_id="a", session_id="s"),
            timeout_seconds=0.01,
        )
        assert result.ok is False and result.error is not None
        assert result.error["code"] == "invalid_arguments"
        assert duration == 0.0

    def test_errors_inside_a_bounded_call_are_normalized(self) -> None:
        class Failing:
            def __init__(self, name: str, exc: Exception) -> None:
                self._exc = exc
                self.spec = ToolSpec(
                    name=name,
                    description="fails",
                    input_schema={
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                )

            def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
                raise self._exc

        registry = ToolRegistry()
        registry.register(Failing("tool_error", ToolError("nope", "tool said no", detail=1)))
        registry.register(Failing("explodes", RuntimeError("boom")))
        ctx = ToolContext(task_id="t", agent_id="a", session_id="s")
        result, _ = registry.execute("tool_error", {}, ctx, timeout_seconds=5)
        assert result.ok is False and result.error is not None
        assert result.error == {"code": "nope", "message": "tool said no", "details": {"detail": 1}}
        result, _ = registry.execute("explodes", {}, ctx, timeout_seconds=5)
        assert result.ok is False and result.error is not None
        assert result.error["code"] == "internal_tool_error"
        assert result.error["details"]["error_type"] == "RuntimeError"
        assert "boom" not in str(result.error)


class TestToolSpecTimeout:
    def test_tool_timeout_fails_the_task(self, container: Container) -> None:
        tool = SlowTool(timeout_seconds=0.05)
        container.registry.register(tool)
        agent, session = _setup(container, allowed={"slow"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="slow tool",
            input={"tool": "slow", "arguments": {"seconds": 1.5}},
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "tool_timeout"
        assert container.steps.list(task.id)[0].status.value == "failed"
        assert tool.finished.wait(timeout=5) is True
        # the late completion changed nothing
        assert len(container.tasks.history(task.id).tool_executions) == 1

    def test_tool_timeout_is_retryable(self, container: Container) -> None:
        container.registry.register(SlowTool(timeout_seconds=0.05))
        agent, session = _setup(container, allowed={"slow"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="slow tool",
            input={"tool": "slow", "arguments": {"seconds": 1.5}},
            max_attempts=2,
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.RETRY_SCHEDULED


class TestTaskTimeout:
    def test_task_deadline_times_the_task_out(self, container: Container) -> None:
        tool = SlowTool()
        container.registry.register(tool)
        agent, session = _setup(container, allowed={"slow"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="deadline",
            input={"tool": "slow", "arguments": {"seconds": 1.5}},
            timeout_seconds=0.1,
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.completed is False
        assert report.task.status is TaskStatus.TIMED_OUT
        assert report.task.error is not None
        assert report.task.error["code"] == "task_timeout"
        assert report.task.error["details"]["timeout_seconds"] == 0.1
        assert [(a.attempt, a.status) for a in container.tasks.attempts(task.id)] == [
            (1, "timed_out")
        ]
        assert [t.to_status.value for t in container.tasks.transitions(task.id)][-1] == "timed_out"
        assert container.steps.list(task.id)[0].error["code"] == "tool_timeout"  # type: ignore[index]
        assert tool.finished.wait(timeout=5) is True
        assert container.tasks.get(task.id).status is TaskStatus.TIMED_OUT

    def test_deadline_between_steps_stops_before_the_next_step(
        self, clock_container: Container, manual_clock
    ) -> None:
        class Advancing:
            spec = ToolSpec(
                name="advancing",
                description="advances the clock",
                input_schema={
                    "type": "object",
                    "properties": {"label": {"type": "string"}},
                    "additionalProperties": False,
                },
            )

            def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
                manual_clock.advance(10)
                return ToolResult.success({"label": arguments["label"]})

        clock_container.registry.register(Advancing())
        agent, session = _setup(clock_container, allowed={"advancing"})
        task = clock_container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="two steps",
            input={
                "steps": [
                    {"tool": "advancing", "arguments": {"label": "first"}},
                    {"tool": "advancing", "arguments": {"label": "second"}},
                ]
            },
            timeout_seconds=5,
        )
        clock_container.tasks.enqueue(task.id)
        report = clock_container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.TIMED_OUT
        assert len(clock_container.tasks.history(task.id).tool_executions) == 1
        assert [s.status.value for s in clock_container.steps.list(task.id)] == [
            "succeeded",
            "pending",
        ]

    def test_timeout_is_retryable(self, container: Container) -> None:
        container.registry.register(SlowTool())
        agent, session = _setup(container, allowed={"slow"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="deadline",
            input={"tool": "slow", "arguments": {"seconds": 1.5}},
            timeout_seconds=0.1,
            max_attempts=2,
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.RETRY_SCHEDULED
        assert report.next_attempt_at is not None
        assert [(a.attempt, a.status) for a in container.tasks.attempts(task.id)] == [
            (1, "timed_out")
        ]

    def test_approval_wait_does_not_consume_the_timeout(
        self, clock_container: Container, manual_clock
    ) -> None:
        agent, session = _setup(clock_container, allowed={"mock.publish_report"})
        task = clock_container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="publish",
            input={"tool": "mock.publish_report", "arguments": {"title": "T", "body": "B"}},
            timeout_seconds=5,
        )
        clock_container.tasks.enqueue(task.id)
        parked = clock_container.runtime.execute(task.id)
        manual_clock.advance(600)  # the operator takes ten minutes to decide
        clock_container.approvals.decide(parked.pending_approval_id or "", approve=True, actor="op")
        resumed = clock_container.runtime.resume_after_approval(task.id)
        assert resumed.task.status is TaskStatus.SUCCEEDED

    def test_model_task_times_out_before_executing_proposals(self, container: Container) -> None:
        class SlowProvider(MockProvider):
            def generate(self, request: Any) -> Any:
                time.sleep(0.3)
                return super().generate(request)

        provider = SlowProvider()
        registry = ProviderRegistry()
        from agent_core.providers.config import ProviderConfig

        registry.register(
            provider, ProviderConfig(name="mock", kind="mock", default_model="mock-fast")
        )
        container.router = ModelRouter(
            registry, default_provider="mock", default_model="mock-fast", sleep=lambda _: None
        )
        assert container.model_runner is not None
        container.model_runner._router = container.router

        agent, session = _setup(container, allowed={"echo"})
        payload = json.dumps([{"tool": "echo", "arguments": {"message": "x"}}])
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="model",
            input={"prompt": f"TOOL_CALLS: {payload}"},
            timeout_seconds=0.1,
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.TIMED_OUT
        assert report.task.error is not None
        assert report.task.error["code"] == "task_timeout"
        # the proposal was recorded but never executed
        assert container.tasks.history(task.id).tool_executions == []
        assert len(container.proposals.list_for_task(task.id)) == 1  # type: ignore[union-attr]
