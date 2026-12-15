"""Retry tests: attempts, retryable failures, backoff and retry_scheduled."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import (
    ConflictError,
    DuplicateExecutionError,
    ProviderUnavailableError,
    TaskNotRunnableError,
)
from agent_core.models import AgentStatus, ApprovalStatus, TaskStatus
from agent_core.providers.mock import MockProvider
from agent_core.providers.registry import ProviderRegistry
from agent_core.providers.router import ModelRouter
from agent_core.tools.base import ToolContext, ToolError, ToolResult, ToolSpec


class FlakyTool:
    """Fails ``failures`` times with a tool-declared transient error."""

    def __init__(self, name: str = "flaky", *, failures: int = 1, sensitive: bool = False) -> None:
        self.calls = 0
        self._failures = failures
        self.spec = ToolSpec(
            name=name,
            description="transient failures",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            sensitive=sensitive,
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        self.calls += 1
        if self.calls <= self._failures:
            raise ToolError("upstream_unavailable", "temporary outage", retryable=True)
        return ToolResult.success({"calls": self.calls})


def _setup(container: Container, *, allowed: set[str]):
    agent = container.agents.register(
        RegisterAgentRequest(name="retry-agent", allowed_tools=frozenset(allowed))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
    return agent, session


def _flaky_task(container: Container, agent_id: str, session_id: str, **kwargs):
    task = container.tasks.create(
        agent_id=agent_id,
        session_id=session_id,
        title="flaky",
        input={
            "steps": [
                {"id": "one", "tool": "echo", "arguments": {"message": "first"}},
                {"id": "two", "tool": "flaky", "arguments": {}},
            ]
        },
        **kwargs,
    )
    container.tasks.enqueue(task.id)
    return task


class TestAttemptHistory:
    def test_successful_task_records_one_attempt(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="ok",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.SUCCEEDED
        assert report.task.attempt == 1
        assert report.attempt == 1
        attempts = container.tasks.attempts(task.id)
        assert [(a.attempt, a.status) for a in attempts] == [(1, "succeeded")]
        assert attempts[0].ended_at is not None
        assert attempts[0].result == {"steps_executed": 1, "outputs": [{"message": "x"}]}
        types = {e["type"] for e in container.events.list(aggregate_id=task.id)}
        assert {"task.attempt_started", "task.attempt_finished"} <= types

    def test_cancelled_attempt_is_closed_as_cancelled(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="cancel",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        container.tasks.enqueue(task.id)
        container.tasks.claim_for_execution(task.id)
        container.tasks.begin_attempt(task.id)
        container.tasks.cancel(task.id)
        assert [(a.attempt, a.status) for a in container.tasks.attempts(task.id)] == [
            (1, "cancelled")
        ]

    def test_attempt_counter_and_row_commit_together(self, container: Container) -> None:
        from agent_core.models import TaskAttempt

        agent, session = _setup(container, allowed={"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="dup",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        container.tasks.enqueue(task.id)
        # An existing row for attempt 1 makes the insert fail.
        container.uow.attempts.add(
            TaskAttempt(
                task_id=task.id,
                attempt=1,
                status="interrupted",
                started_at=container.clock.now(),
            )
        )
        with pytest.raises(ConflictError):
            container.tasks.begin_attempt(task.id)
        # the rolled-back attempt left the counter untouched
        assert container.tasks.get(task.id).attempt == 0
        assert len(container.tasks.attempts(task.id)) == 1


class TestRetryPolicy:
    def test_non_retryable_failure_is_never_retried(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="denied",
            input={"tool": "math.evaluate", "arguments": {"expression": "1+1"}},
            max_attempts=5,
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "permission_denied"
        assert len(container.tasks.attempts(task.id)) == 1

    def test_deterministic_tool_failure_is_not_retried(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"math.evaluate"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="div0",
            input={"tool": "math.evaluate", "arguments": {"expression": "1/0"}},
            max_attempts=3,
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "division_by_zero"

    def test_retryable_failure_parks_the_task(
        self, clock_container: Container, manual_clock
    ) -> None:
        tool = FlakyTool(failures=1)
        clock_container.registry.register(tool)
        agent, session = _setup(clock_container, allowed={"echo", "flaky"})
        task = _flaky_task(clock_container, agent.id, session.id, max_attempts=3)
        report = clock_container.runtime.execute(task.id)
        assert report.completed is False
        assert report.task.status is TaskStatus.RETRY_SCHEDULED
        assert report.task.error is not None
        assert report.task.error["code"] == "upstream_unavailable"
        assert report.next_attempt_at == "2026-01-01T00:00:01Z"
        due = report.task.next_attempt_at
        assert due is not None
        assert (due - manual_clock.now()).total_seconds() == pytest.approx(1.0)
        # attempt closed as failed, agent released, unfinished step reset
        assert [(a.attempt, a.status) for a in clock_container.tasks.attempts(task.id)] == [
            (1, "failed")
        ]
        assert clock_container.agents.get(agent.id).status is AgentStatus.READY
        assert [s.status.value for s in clock_container.steps.list(task.id)] == [
            "succeeded",
            "pending",
        ]
        events = clock_container.events.list(
            aggregate_id=task.id, event_type="task.retry_scheduled"
        )
        assert len(events) == 1
        assert events[0]["payload"]["attempt"] == 1
        assert events[0]["payload"]["max_attempts"] == 3

    def test_retry_is_not_due_before_the_backoff(
        self, clock_container: Container, manual_clock
    ) -> None:
        clock_container.registry.register(FlakyTool(failures=1))
        agent, session = _setup(clock_container, allowed={"echo", "flaky"})
        task = _flaky_task(clock_container, agent.id, session.id, max_attempts=3)
        clock_container.runtime.execute(task.id)
        assert clock_container.queue.due_retries() == []
        with pytest.raises(TaskNotRunnableError):
            clock_container.tasks.release_retry(task.id)
        assert clock_container.tasks.get(task.id).status is TaskStatus.RETRY_SCHEDULED
        manual_clock.advance(1.1)
        assert [t.id for t in clock_container.queue.due_retries()] == [task.id]
        released = clock_container.tasks.release_retry(task.id)
        assert released.status is TaskStatus.QUEUED

    def test_operator_retry_forces_immediate_release(self, container: Container) -> None:
        tool = FlakyTool(failures=1)
        container.registry.register(tool)
        agent, session = _setup(container, allowed={"echo", "flaky"})
        task = _flaky_task(container, agent.id, session.id, max_attempts=3)
        container.runtime.execute(task.id)
        queued = container.tasks.retry(task.id)
        assert queued.status is TaskStatus.QUEUED
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.SUCCEEDED
        assert report.task.attempt == 2
        assert report.task.result == {
            "steps_executed": 2,
            "outputs": [{"message": "first"}, {"calls": 2}],
        }
        # only the failed step ran again
        assert tool.calls == 2
        executions = container.tasks.history(task.id).tool_executions
        assert [e["tool_name"] for e in executions] == ["echo", "flaky", "flaky"]
        assert [(a.attempt, a.status) for a in container.tasks.attempts(task.id)] == [
            (1, "failed"),
            (2, "succeeded"),
        ]

    def test_attempts_are_exhausted(self, clock_container: Container) -> None:
        tool = FlakyTool(failures=99)
        clock_container.registry.register(tool)
        agent, session = _setup(clock_container, allowed={"echo", "flaky"})
        task = _flaky_task(clock_container, agent.id, session.id, max_attempts=2)
        first = clock_container.runtime.execute(task.id)
        assert first.task.status is TaskStatus.RETRY_SCHEDULED
        clock_container.tasks.retry(task.id)
        second = clock_container.runtime.execute(task.id)
        assert second.task.status is TaskStatus.FAILED
        assert second.task.error is not None
        assert second.task.error["code"] == "upstream_unavailable"
        assert [(a.attempt, a.status) for a in clock_container.tasks.attempts(task.id)] == [
            (1, "failed"),
            (2, "failed"),
        ]
        # the tool ran once per attempt; the first step ran once in total
        assert tool.calls == 2
        with pytest.raises(DuplicateExecutionError):
            clock_container.runtime.execute(task.id)

    def test_backoff_is_exponential_and_capped(self, container: Container) -> None:
        delays = [container.tasks.retry_delay_seconds(n) for n in (1, 2, 3, 4, 30)]
        assert delays == [1.0, 2.0, 4.0, 8.0, 300.0]

    def test_unexpected_tool_error_is_retryable(self, clock_container: Container) -> None:
        class Exploding:
            spec = ToolSpec(
                name="explode",
                description="raises",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            )

            def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
                raise RuntimeError("boom")

        clock_container.registry.register(Exploding())
        agent, session = _setup(clock_container, allowed={"explode"})
        task = clock_container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="explode",
            input={"tool": "explode", "arguments": {}},
            max_attempts=2,
        )
        clock_container.tasks.enqueue(task.id)
        report = clock_container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.RETRY_SCHEDULED
        assert report.task.error is not None
        assert report.task.error["code"] == "internal_tool_error"
        # exception details are never persisted
        assert "boom" not in str(report.task.error)

    def test_retry_of_a_terminal_task_conflicts(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="ok",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        container.tasks.enqueue(task.id)
        container.runtime.execute(task.id)
        with pytest.raises(ConflictError):
            container.tasks.retry(task.id)

    def test_task_without_attempt_is_not_retried(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="never ran",
            input={"tool": "echo", "arguments": {"message": "x"}},
            max_attempts=5,
        )
        with pytest.raises(ConflictError):
            container.tasks.schedule_retry(
                task.id, error={"code": "x", "message": "y"}, reason="r", delay_seconds=0
            )


class TestRetryAndApprovals:
    def test_failed_invocation_spends_the_approval(self, clock_container: Container) -> None:
        tool = FlakyTool(name="flaky.sensitive", failures=1, sensitive=True)
        clock_container.registry.register(tool)
        agent, session = _setup(clock_container, allowed={"flaky.sensitive"})
        task = clock_container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="sensitive flaky",
            input={"tool": "flaky.sensitive", "arguments": {}},
            max_attempts=2,
        )
        clock_container.tasks.enqueue(task.id)
        parked = clock_container.runtime.execute(task.id)
        first = parked.pending_approval_id
        assert first is not None
        clock_container.approvals.decide(first, approve=True, actor="operator")
        failed = clock_container.runtime.resume_after_approval(task.id)
        assert failed.task.status is TaskStatus.RETRY_SCHEDULED
        # the invocation happened, so the single-use approval is spent
        assert clock_container.approvals.get(first).status is ApprovalStatus.CONSUMED
        # a retry must ask again: it can never reuse the spent approval
        clock_container.tasks.retry(task.id)
        parked_again = clock_container.runtime.execute(task.id)
        assert parked_again.task.status is TaskStatus.WAITING_APPROVAL
        second = parked_again.pending_approval_id
        assert second is not None and second != first
        clock_container.approvals.decide(second, approve=True, actor="operator")
        done = clock_container.runtime.resume_after_approval(task.id)
        assert done.task.status is TaskStatus.SUCCEEDED
        assert clock_container.approvals.get(second).status is ApprovalStatus.CONSUMED


class TestModelTaskRetry:
    def test_provider_outage_is_retried_as_a_new_attempt(self, clock_container: Container) -> None:
        agent, session = _setup(clock_container, allowed=set())
        provider = MockProvider(
            script=[ProviderUnavailableError("down", provider="mock") for _ in range(3)]
        )
        registry = ProviderRegistry()
        from agent_core.providers.config import ProviderConfig

        registry.register(
            provider, ProviderConfig(name="mock", kind="mock", default_model="mock-fast")
        )
        clock_container.router = ModelRouter(
            registry, default_provider="mock", default_model="mock-fast", sleep=lambda _: None
        )
        assert clock_container.model_runner is not None
        clock_container.model_runner._router = clock_container.router

        task = clock_container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="model",
            input={"prompt": "Hello"},
            max_attempts=2,
        )
        clock_container.tasks.enqueue(task.id)
        first = clock_container.runtime.execute(task.id)
        assert first.task.status is TaskStatus.RETRY_SCHEDULED
        assert first.task.error is not None
        assert first.task.error["code"] == "provider_unavailable"

        clock_container.tasks.retry(task.id)
        second = clock_container.runtime.execute(task.id)
        assert second.task.status is TaskStatus.SUCCEEDED
        assert second.task.attempt == 2
        # the prompt was appended to the transcript exactly once
        messages = clock_container.conversation.history(session.id)  # type: ignore[union-attr]
        assert [m.role for m in messages] == ["user", "assistant"]
        assert [(a.attempt, a.status) for a in clock_container.tasks.attempts(task.id)] == [
            (1, "failed"),
            (2, "succeeded"),
        ]
