"""End-to-end runtime tests: task lifecycle, execution, approvals, failure handling."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container, build_container
from agent_core.config import Settings
from agent_core.errors import (
    ApprovalExpiredError,
    ConflictError,
    DuplicateExecutionError,
    InvalidTransitionError,
    NotFoundError,
    ValidationError,
)
from agent_core.models import (
    AgentStatus,
    ApprovalStatus,
    SessionStatus,
    TaskStatus,
)
from agent_core.tools.base import ToolContext, ToolResult, ToolSpec


def _setup(container: Container, *, allowed: set[str] | None = None, max_calls: int = 10):
    agent = container.agents.register(
        RegisterAgentRequest(
            name="runtime-agent",
            capabilities=("echo",),
            allowed_tools=frozenset(allowed if allowed is not None else {"echo", "math.evaluate"}),
            max_tool_calls_per_task=max_calls,
        )
    )
    session = container.sessions.create(agent_id=agent.id, title="rt")
    session = container.sessions.activate(session.id)
    return agent, session


def _task(container: Container, agent_id: str, session_id: str, task_input: dict, title="t"):
    return container.tasks.create(
        agent_id=agent_id, session_id=session_id, title=title, input=task_input
    )


def test_agent_stays_busy_until_last_concurrent_task_finishes(tmp_path: Path) -> None:
    container = build_container(
        Settings(db_path=tmp_path / "parallel-agent.db", agent_max_concurrent_tasks=2), env={}
    )
    first_entered = threading.Event()
    second_entered = threading.Event()
    release_first = threading.Event()
    release_second = threading.Event()

    class BlockingTool:
        spec = ToolSpec(
            name="blocking_parallel",
            description="Blocks independently controlled task calls for concurrency tests.",
            input_schema={
                "type": "object",
                "properties": {"slot": {"type": "string"}},
                "required": ["slot"],
            },
        )

        def execute(self, arguments: Any, _context: ToolContext) -> ToolResult:
            slot = arguments["slot"]
            if slot == "first":
                first_entered.set()
                if not release_first.wait(timeout=5):
                    raise TimeoutError("test did not release first task")
            else:
                second_entered.set()
                if not release_second.wait(timeout=5):
                    raise TimeoutError("test did not release second task")
            return ToolResult.success({"slot": slot})

    try:
        container.registry.register(BlockingTool())
        agent = container.agents.register(
            RegisterAgentRequest(
                name="parallel-release-agent", allowed_tools=frozenset({"blocking_parallel"})
            )
        )
        session = container.sessions.create(agent_id=agent.id, title="parallel release")
        session = container.sessions.activate(session.id)
        first = _task(
            container,
            agent.id,
            session.id,
            {"tool": "blocking_parallel", "arguments": {"slot": "first"}},
            title="first parallel task",
        )
        second = _task(
            container,
            agent.id,
            session.id,
            {"tool": "blocking_parallel", "arguments": {"slot": "second"}},
            title="second parallel task",
        )
        container.tasks.enqueue(first.id)
        container.tasks.enqueue(second.id)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first_future = pool.submit(container.runtime.execute, first.id)
            second_future = pool.submit(container.runtime.execute, second.id)
            try:
                assert first_entered.wait(timeout=5)
                assert second_entered.wait(timeout=5)
                release_first.set()
                first_report = first_future.result(timeout=5)
                assert first_report.task.status is TaskStatus.SUCCEEDED
                assert container.agents.get(agent.id).status is AgentStatus.BUSY
            finally:
                release_first.set()
                release_second.set()
            second_report = second_future.result(timeout=5)

        assert second_report.task.status is TaskStatus.SUCCEEDED
        assert container.agents.get(agent.id).status is AgentStatus.READY
    finally:
        release_first.set()
        release_second.set()
        container.close()


class TestTaskLifecycle:
    def test_create_task_starts_created(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _task(
            container, agent.id, session.id, {"tool": "echo", "arguments": {"message": "hi"}}
        )
        assert task.id.startswith("tsk_")
        assert task.status is TaskStatus.CREATED
        transitions = container.tasks.transitions(task.id)
        assert len(transitions) == 1
        assert transitions[0].from_status is None
        assert transitions[0].to_status is TaskStatus.CREATED

    def test_create_requires_known_agent_and_session(self, container: Container) -> None:
        agent, session = _setup(container)
        with pytest.raises(NotFoundError):
            container.tasks.create(
                agent_id="agt_x",
                session_id=session.id,
                title="t",
                input={"tool": "echo", "arguments": {"message": "x"}},
            )
        with pytest.raises(NotFoundError):
            container.tasks.create(
                agent_id=agent.id,
                session_id="ses_x",
                title="t",
                input={"tool": "echo", "arguments": {"message": "x"}},
            )

    def test_session_must_belong_to_agent(self, container: Container) -> None:
        agent, session = _setup(container)
        other = container.agents.register(RegisterAgentRequest(name="other-agent"))
        with pytest.raises(ValidationError):
            container.tasks.create(
                agent_id=other.id,
                session_id=session.id,
                title="t",
                input={"tool": "echo", "arguments": {"message": "x"}},
            )

    def test_closed_session_rejects_new_tasks(self, container: Container) -> None:
        agent, session = _setup(container)
        container.sessions.close(session.id)
        with pytest.raises(ConflictError):
            _task(container, agent.id, session.id, {"tool": "echo", "arguments": {"message": "x"}})

    def test_enqueue_moves_created_to_queued(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _task(
            container, agent.id, session.id, {"tool": "echo", "arguments": {"message": "hi"}}
        )
        queued = container.tasks.enqueue(task.id)
        assert queued.status is TaskStatus.QUEUED

    def test_invalid_transition_rejected_and_history_preserved(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _task(
            container, agent.id, session.id, {"tool": "echo", "arguments": {"message": "hi"}}
        )
        with pytest.raises(InvalidTransitionError):
            container.tasks.transition(task.id, TaskStatus.SUCCEEDED)
        assert container.tasks.get(task.id).status is TaskStatus.CREATED
        assert len(container.tasks.transitions(task.id)) == 1

    def test_cancel_from_created(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _task(
            container, agent.id, session.id, {"tool": "echo", "arguments": {"message": "hi"}}
        )
        cancelled = container.tasks.cancel(task.id, reason="not needed")
        assert cancelled.status is TaskStatus.CANCELLED
        assert cancelled.ended_at is not None

    def test_cancel_terminal_task_rejected(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _task(
            container, agent.id, session.id, {"tool": "echo", "arguments": {"message": "hi"}}
        )
        container.tasks.cancel(task.id)
        with pytest.raises(ConflictError):
            container.tasks.cancel(task.id)


class TestTaskExecution:
    def test_full_slice_success(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _task(
            container,
            agent.id,
            session.id,
            {"tool": "echo", "arguments": {"message": "hello vertical slice"}},
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.completed is True
        assert report.task.status is TaskStatus.SUCCEEDED
        assert report.task.result is not None
        assert report.task.result["steps_executed"] == 1
        assert report.task.result["outputs"] == [{"message": "hello vertical slice"}]
        assert report.task.tool_calls == 1
        assert report.task.started_at is not None and report.task.ended_at is not None
        # agent transitions: ready -> busy -> ready
        assert container.agents.get(agent.id).status is AgentStatus.READY
        # history
        history = container.tasks.history(task.id)
        assert [t.to_status for t in history.transitions] == [
            TaskStatus.CREATED,
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.SUCCEEDED,
        ]
        assert len(history.tool_executions) == 1
        assert history.tool_executions[0]["tool_name"] == "echo"
        assert history.tool_executions[0]["ok"] is True
        # session remains active
        assert container.sessions.get(session.id).status is SessionStatus.ACTIVE

    def test_multi_step_plan(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _task(
            container,
            agent.id,
            session.id,
            {
                "steps": [
                    {"tool": "echo", "arguments": {"message": "one"}},
                    {"tool": "math.evaluate", "arguments": {"expression": "2 + 3"}},
                ]
            },
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.completed is True
        assert report.task.tool_calls == 2
        assert report.task.result is not None
        assert report.task.result["outputs"] == [{"message": "one"}, {"result": 5}]

    def test_second_execute_after_success_is_rejected(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _task(
            container, agent.id, session.id, {"tool": "echo", "arguments": {"message": "x"}}
        )
        container.tasks.enqueue(task.id)
        container.runtime.execute(task.id)
        with pytest.raises(DuplicateExecutionError):
            container.runtime.execute(task.id)

    def test_execute_twice_while_running_prevents_duplicate(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _task(
            container, agent.id, session.id, {"tool": "echo", "arguments": {"message": "x"}}
        )
        container.tasks.enqueue(task.id)
        # Simulate another worker already having claimed the task.
        assert (
            container.uow.tasks.claim(
                task.id, started_at="2026-01-01T00:00:00Z", now="2026-01-01T00:00:00Z"
            )
            is True
        )
        with pytest.raises(DuplicateExecutionError):
            container.runtime.execute(task.id)

    def test_concurrent_execute_only_one_wins(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _task(
            container, agent.id, session.id, {"tool": "echo", "arguments": {"message": "x"}}
        )
        container.tasks.enqueue(task.id)
        results: list[str] = []
        outcomes: list[str] = []
        lock = threading.Lock()

        def worker() -> None:
            try:
                report = container.runtime.execute(task.id)
                with lock:
                    results.append(report.task.status.value)
            except DuplicateExecutionError:
                with lock:
                    outcomes.append("duplicate")

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results == ["succeeded"]
        assert outcomes == ["duplicate"] * 3

    def test_execute_unregistered_tool_fails_task(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _task(container, agent.id, session.id, {"tool": "missing.tool", "arguments": {}})
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.completed is False
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "tool_not_found"

    def test_ungranted_tool_denied_and_recorded(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = _task(
            container,
            agent.id,
            session.id,
            {"tool": "math.evaluate", "arguments": {"expression": "1+1"}},
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "permission_denied"
        history = container.tasks.history(task.id)
        assert len(history.tool_executions) == 1
        assert history.tool_executions[0]["ok"] is False
        assert history.tool_executions[0]["error"]["code"] == "permission_denied"
        denied_events = container.events.list(aggregate_id=task.id, event_type="tool.denied")
        assert len(denied_events) == 1

    def test_tool_failure_fails_task_with_tool_error(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"math.evaluate"})
        task = _task(
            container,
            agent.id,
            session.id,
            {"tool": "math.evaluate", "arguments": {"expression": "1/0"}},
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "division_by_zero"

    def test_invalid_arguments_fail_task(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = _task(container, agent.id, session.id, {"tool": "echo", "arguments": {"wrong": 1}})
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "invalid_arguments"

    def test_tool_budget_enforced(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"}, max_calls=1)
        task = _task(
            container,
            agent.id,
            session.id,
            {
                "steps": [
                    {"tool": "echo", "arguments": {"message": "one"}},
                    {"tool": "echo", "arguments": {"message": "two"}},
                ]
            },
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "tool_budget_exceeded"
        assert report.task.tool_calls == 1

    def test_agent_paused_before_execution_blocks_tool(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _task(
            container, agent.id, session.id, {"tool": "echo", "arguments": {"message": "x"}}
        )
        container.tasks.enqueue(task.id)
        container.agents.transition(agent.id, AgentStatus.SUSPENDED, reason="pause")
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "agent_unavailable"
        # Suspended agent must stay suspended (no illegal transition attempt)
        assert container.agents.get(agent.id).status is AgentStatus.SUSPENDED


class TestApprovalFlow:
    def _sensitive_task(self, container: Container, clock_container=None):
        base = clock_container or container
        agent = base.agents.register(
            RegisterAgentRequest(
                name="approval-agent",
                allowed_tools=frozenset({"mock.publish_report", "echo"}),
            )
        )
        session = base.sessions.create(agent_id=agent.id, title="approval")
        session = base.sessions.activate(session.id)
        task = base.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="publish",
            input={
                "tool": "mock.publish_report",
                "arguments": {"title": "Report", "body": "Body text"},
            },
        )
        base.tasks.enqueue(task.id)
        return agent, session, task

    def test_sensitive_tool_parks_task_waiting_approval(self, container: Container) -> None:
        agent, _, task = self._sensitive_task(container)
        report = container.runtime.execute(task.id)
        assert report.completed is False
        assert report.pending_approval_id is not None
        assert report.task.status is TaskStatus.WAITING_APPROVAL
        approvals = container.approvals.list(task_id=task.id)
        assert len(approvals) == 1
        assert approvals[0].status is ApprovalStatus.PENDING
        assert approvals[0].tool_name == "mock.publish_report"
        # The tool did not run
        assert container.tasks.history(task.id).tool_executions == []
        # Agent released from busy while waiting
        assert container.agents.get(agent.id).status is AgentStatus.READY

    def test_resume_continues_after_parked_step_without_replaying(
        self, container: Container
    ) -> None:
        agent = container.agents.register(
            RegisterAgentRequest(
                name="resume-agent",
                allowed_tools=frozenset({"echo", "mock.publish_report"}),
            )
        )
        session = container.sessions.create(agent_id=agent.id)
        session = container.sessions.activate(session.id)
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="multi-step with sensitive middle",
            input={
                "steps": [
                    {"tool": "echo", "arguments": {"message": "first"}},
                    {
                        "tool": "mock.publish_report",
                        "arguments": {"title": "T", "body": "B"},
                    },
                    {"tool": "echo", "arguments": {"message": "last"}},
                ]
            },
        )
        container.tasks.enqueue(task.id)
        parked = container.runtime.execute(task.id)
        assert parked.task.status is TaskStatus.WAITING_APPROVAL
        assert parked.task.tool_calls == 1  # only the first echo ran
        approval_id = parked.pending_approval_id
        assert approval_id is not None
        container.approvals.decide(approval_id, approve=True, actor="operator")
        resumed = container.runtime.resume_after_approval(task.id)
        assert resumed.completed is True
        assert resumed.task.status is TaskStatus.SUCCEEDED
        assert resumed.task.tool_calls == 3
        executions = container.tasks.history(task.id).tool_executions
        assert [e["tool_name"] for e in executions] == [
            "echo",
            "mock.publish_report",
            "echo",
        ]
        assert [e["output"] for e in executions] == [
            {"message": "first"},
            executions[1]["output"],
            {"message": "last"},
        ]
        assert executions[1]["ok"] is True

    def test_approval_approved_then_resume_succeeds(self, container: Container) -> None:
        agent, _, task = self._sensitive_task(container)
        report = container.runtime.execute(task.id)
        approval_id = report.pending_approval_id
        assert approval_id is not None

        container.approvals.decide(approval_id, approve=True, actor="operator")
        approved = container.approvals.get(approval_id)
        assert approved.status is ApprovalStatus.APPROVED
        assert approved.decided_by == "operator"

        resumed = container.runtime.resume_after_approval(task.id)
        assert resumed.completed is True
        assert resumed.task.status is TaskStatus.SUCCEEDED
        assert resumed.task.result is not None
        output = resumed.task.result["outputs"][0]
        assert output["published"] is True
        assert output["channel"] == "mock-email"
        # The approval is single-use: consumed after success.
        assert container.approvals.get(approval_id).status is ApprovalStatus.CONSUMED
        # History: waiting_approval -> running -> succeeded and one tool execution with approval_id
        transitions = [t.to_status for t in container.tasks.history(task.id).transitions]
        assert transitions == [
            TaskStatus.CREATED,
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.WAITING_APPROVAL,
            TaskStatus.RUNNING,
            TaskStatus.SUCCEEDED,
        ]
        executions = container.tasks.history(task.id).tool_executions
        assert len(executions) == 1
        assert executions[0]["approval_id"] == approval_id

    def test_approval_rejected_then_resume_fails(self, container: Container) -> None:
        _, _, task = self._sensitive_task(container)
        report = container.runtime.execute(task.id)
        approval_id = report.pending_approval_id
        assert approval_id is not None
        container.approvals.decide(
            approval_id, approve=False, actor="operator", decision_reason="not allowed"
        )
        resumed = container.runtime.resume_after_approval(task.id)
        assert resumed.completed is False
        assert resumed.task.status is TaskStatus.FAILED
        assert resumed.task.error is not None
        assert resumed.task.error["code"] == "permission_denied"
        denied_events = container.events.list(aggregate_id=task.id, event_type="tool.denied")
        assert len(denied_events) == 1
        assert denied_events[0]["payload"]["reason"] == "approval_rejected"

    def test_execute_on_waiting_task_is_idempotent(self, container: Container) -> None:
        _, _, task = self._sensitive_task(container)
        first = container.runtime.execute(task.id)
        second = container.runtime.execute(task.id)
        assert second.pending_approval_id == first.pending_approval_id
        assert second.task.status is TaskStatus.WAITING_APPROVAL
        # no duplicate approval request
        assert len(container.approvals.list(task_id=task.id)) == 1

    def test_resume_when_still_pending_returns_pending(self, container: Container) -> None:
        _, _, task = self._sensitive_task(container)
        first = container.runtime.execute(task.id)
        again = container.runtime.resume_after_approval(task.id)
        assert again.completed is False
        assert again.pending_approval_id == first.pending_approval_id
        assert again.task.status is TaskStatus.WAITING_APPROVAL

    def test_approval_expires_and_denies(self, clock_container: Container, manual_clock) -> None:
        _, _, task = self._sensitive_task(clock_container)
        report = clock_container.runtime.execute(task.id)
        approval_id = report.pending_approval_id
        assert approval_id is not None
        manual_clock.advance(3600)
        expired = clock_container.approvals.get(approval_id)
        assert expired.status is ApprovalStatus.EXPIRED
        resumed = clock_container.runtime.resume_after_approval(task.id)
        assert resumed.task.status is TaskStatus.FAILED
        assert resumed.task.error is not None
        assert resumed.task.error["code"] == "permission_denied"

    def test_deciding_expired_approval_raises(
        self, clock_container: Container, manual_clock
    ) -> None:
        _, _, task = self._sensitive_task(clock_container)
        report = clock_container.runtime.execute(task.id)
        approval_id = report.pending_approval_id
        assert approval_id is not None
        manual_clock.advance(3600)
        with pytest.raises(ApprovalExpiredError):
            clock_container.approvals.decide(approval_id, approve=True, actor="operator")

    def test_cannot_decide_twice(self, container: Container) -> None:
        _, _, task = self._sensitive_task(container)
        report = container.runtime.execute(task.id)
        approval_id = report.pending_approval_id
        assert approval_id is not None
        container.approvals.decide(approval_id, approve=True, actor="operator")
        with pytest.raises(ConflictError):
            container.approvals.decide(approval_id, approve=False, actor="operator")

    def test_lookup_is_scoped_to_exact_arguments(self, container: Container) -> None:
        """An approval for one argument set is not returned for another argument set."""
        agent, session = _setup(container)  # allowed: echo, math.evaluate (non-sensitive)
        # register a fresh agent/session with the sensitive tool
        sens_agent = container.agents.register(
            RegisterAgentRequest(
                name="scoped-agent",
                allowed_tools=frozenset({"mock.publish_report", "echo"}),
            )
        )
        sens_session = container.sessions.create(agent_id=sens_agent.id)
        container.sessions.activate(sens_session.id)
        task = container.tasks.create(
            agent_id=sens_agent.id,
            session_id=sens_session.id,
            title="two different sensitive args",
            input={
                "steps": [
                    {
                        "tool": "mock.publish_report",
                        "arguments": {"title": "A", "body": "a"},
                    },
                    {
                        "tool": "mock.publish_report",
                        "arguments": {"title": "B", "body": "b"},
                    },
                ]
            },
        )
        container.tasks.enqueue(task.id)
        parked = container.runtime.execute(task.id)
        approval_id = parked.pending_approval_id
        assert approval_id is not None
        # Scoped lookup: matching arguments return the approval, others do not.
        assert (
            container.approvals.latest_for_task_tool(
                task.id, "mock.publish_report", arguments={"title": "A", "body": "a"}
            )
            is not None
        )
        assert (
            container.approvals.latest_for_task_tool(
                task.id, "mock.publish_report", arguments={"title": "B", "body": "b"}
            )
            is None
        )
        # A different tool name matches nothing.
        assert (
            container.approvals.latest_for_task_tool(
                task.id, "echo", arguments={"title": "A", "body": "a"}
            )
            is None
        )

    def test_expired_approval_denies_resume(self, clock_container: Container, manual_clock) -> None:
        _, _, task = self._sensitive_task(clock_container)
        first = clock_container.runtime.execute(task.id)
        first_id = first.pending_approval_id
        assert first_id is not None
        manual_clock.advance(3600)  # first approval expires
        assert clock_container.approvals.get(first_id).status is ApprovalStatus.EXPIRED
        # Resuming fails the task (a denied/expired approval is a hard denial).
        failed = clock_container.runtime.resume_after_approval(task.id)
        assert failed.task.status is TaskStatus.FAILED
        assert failed.task.error is not None
        assert failed.task.error["code"] == "permission_denied"
        assert clock_container.approvals.get(first_id).status is ApprovalStatus.EXPIRED

    def test_approved_approval_for_old_arguments_cannot_authorize_new_arguments(
        self, container: Container
    ) -> None:
        """Even an approved approval is only valid for the exact arguments requested."""
        agent = container.agents.register(
            RegisterAgentRequest(
                name="arg-binding-agent",
                allowed_tools=frozenset({"mock.publish_report"}),
            )
        )
        session = container.sessions.create(agent_id=agent.id)
        container.sessions.activate(session.id)
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="changed args",
            input={
                "steps": [
                    {"tool": "mock.publish_report", "arguments": {"title": "A", "body": "a"}},
                    {"tool": "mock.publish_report", "arguments": {"title": "B", "body": "b"}},
                ]
            },
        )
        container.tasks.enqueue(task.id)
        parked = container.runtime.execute(task.id)
        approval1 = parked.pending_approval_id
        assert approval1 is not None
        container.approvals.decide(approval1, approve=True, actor="operator")
        # Resuming executes step 1, then step 2 must NOT reuse approval1 even
        # though it is approved: it must request a new approval.
        parked2 = container.runtime.resume_after_approval(task.id)
        assert parked2.task.status is TaskStatus.WAITING_APPROVAL
        assert parked2.pending_approval_id is not None
        assert parked2.pending_approval_id != approval1
        assert container.approvals.get(approval1).status is ApprovalStatus.CONSUMED
        executions = container.tasks.history(task.id).tool_executions
        assert len(executions) == 1
        assert executions[0]["arguments"] == {"title": "A", "body": "a"}

    def test_cancel_while_waiting_cancels_pending_approvals(self, container: Container) -> None:
        _, _, task = self._sensitive_task(container)
        report = container.runtime.execute(task.id)
        approval_id = report.pending_approval_id
        assert approval_id is not None
        cancelled = container.runtime.cancel(task.id, reason="operator cancelled")
        assert cancelled.status is TaskStatus.CANCELLED
        assert container.approvals.get(approval_id).status is ApprovalStatus.CANCELLED


class TestUnexpectedRuntimeErrors:
    def test_exploding_tool_fails_task_without_wedging(self, container: Container) -> None:
        from collections.abc import Mapping

        class ExplodingTool:
            spec = ToolSpec(
                name="explode",
                description="raises",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            )

            def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
                raise RuntimeError("boom")

        container.registry.register(ExplodingTool())
        agent, session = _setup(container, allowed={"explode"})
        task = _task(container, agent.id, session.id, {"tool": "explode", "arguments": {}})
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "internal_tool_error"
        # Agent was released from BUSY back to READY (not wedged)
        assert container.agents.get(agent.id).status is AgentStatus.READY

    def test_plan_corrupted_after_creation_fails_cleanly(self, container: Container) -> None:
        import json

        agent, session = _setup(container)
        task = _task(
            container, agent.id, session.id, {"tool": "echo", "arguments": {"message": "x"}}
        )
        container.tasks.enqueue(task.id)
        # The repository treats input as immutable, so corrupt it the way a
        # migration bug or manual DB edit would: directly in storage.
        container.uow.db.execute(
            "UPDATE tasks SET input = ? WHERE id = ?",
            (json.dumps({"nonsense": True}), task.id),
        )
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "invalid_task_plan"
        assert container.agents.get(agent.id).status is AgentStatus.READY
