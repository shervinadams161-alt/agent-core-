"""Step checkpoint tests: persisted orchestration state for tool-plan tasks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import ConflictError
from agent_core.models import ApprovalStatus, StepStatus, TaskStatus
from agent_core.tasks.plan import parse_task_input
from agent_core.tools.base import ToolContext, ToolResult, ToolSpec


def _setup(container: Container, *, allowed: set[str]):
    agent = container.agents.register(
        RegisterAgentRequest(name="step-agent", allowed_tools=frozenset(allowed))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
    return agent, session


def _statuses(container: Container, task_id: str) -> list[str]:
    return [step.status.value for step in container.steps.list(task_id)]


class TestCheckpointPersistence:
    def test_steps_are_created_and_checkpointed(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="two",
            input={
                "steps": [
                    {"id": "one", "tool": "echo", "arguments": {"message": "1"}},
                    {"id": "two", "tool": "echo", "arguments": {"message": "2"}},
                ]
            },
        )
        assert container.steps.list(task.id) == []  # nothing before execution
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.SUCCEEDED
        steps = container.steps.list(task.id)
        assert [(s.position, s.step_id, s.tool, s.status) for s in steps] == [
            (0, "one", "echo", StepStatus.SUCCEEDED),
            (1, "two", "echo", StepStatus.SUCCEEDED),
        ]
        assert steps[0].output == {"message": "1"}
        assert steps[0].execution_id is not None
        assert steps[0].attempt == 1
        assert steps[0].started_at is not None and steps[0].ended_at is not None
        assert [s["status"] for s in report.steps] == ["succeeded", "succeeded"]
        assert report.attempt == 1

    def test_step_rows_are_created_once(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="one",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        container.tasks.enqueue(task.id)
        container.runtime.execute(task.id)
        before = [step.id for step in container.steps.list(task.id)]
        container.steps.ensure_for_task(container.tasks.get(task.id), parse_task_input(task.input))
        assert [step.id for step in container.steps.list(task.id)] == before

    def test_approval_is_recorded_on_the_step(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"mock.publish_report"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="publish",
            input={
                "tool": "mock.publish_report",
                "arguments": {"title": "T", "body": "B"},
            },
        )
        container.tasks.enqueue(task.id)
        parked = container.runtime.execute(task.id)
        approval_id = parked.pending_approval_id
        assert approval_id is not None
        assert _statuses(container, task.id) == ["awaiting_approval"]
        assert container.steps.list(task.id)[0].approval_id == approval_id
        container.approvals.decide(approval_id, approve=True, actor="operator")
        resumed = container.runtime.resume_after_approval(task.id)
        assert resumed.task.status is TaskStatus.SUCCEEDED
        step = container.steps.list(task.id)[0]
        assert step.status is StepStatus.SUCCEEDED
        assert step.approval_id == approval_id
        assert step.execution_id is not None

    def test_resume_does_not_replay_succeeded_steps(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo", "mock.publish_report"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="three",
            input={
                "steps": [
                    {"tool": "echo", "arguments": {"message": "first"}},
                    {"tool": "mock.publish_report", "arguments": {"title": "T", "body": "B"}},
                    {"tool": "echo", "arguments": {"message": "last"}},
                ]
            },
        )
        container.tasks.enqueue(task.id)
        parked = container.runtime.execute(task.id)
        assert _statuses(container, task.id) == ["succeeded", "awaiting_approval", "pending"]
        container.approvals.decide(parked.pending_approval_id or "", approve=True, actor="op")
        resumed = container.runtime.resume_after_approval(task.id)
        assert resumed.task.status is TaskStatus.SUCCEEDED
        # only the two remaining steps ran in this call
        assert [e["tool_name"] for e in resumed.tool_executions] == [
            "mock.publish_report",
            "echo",
        ]
        assert _statuses(container, task.id) == ["succeeded", "succeeded", "succeeded"]
        # the task result reports every step, not only this run
        assert resumed.task.result == {
            "steps_executed": 3,
            "outputs": [
                {"message": "first"},
                resumed.task.result["outputs"][1],  # type: ignore[index]
                {"message": "last"},
            ],
        }


class TestStepDependencies:
    def test_reference_is_resolved_before_the_approval_gate(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo", "mock.publish_report"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="draft then publish",
            input={
                "steps": [
                    {"id": "draft", "tool": "echo", "arguments": {"message": "draft body"}},
                    {
                        "id": "publish",
                        "tool": "mock.publish_report",
                        "depends_on": ["draft"],
                        "arguments": {"title": "T", "body": {"$from": "draft", "path": "message"}},
                    },
                ]
            },
        )
        container.tasks.enqueue(task.id)
        parked = container.runtime.execute(task.id)
        approval = container.approvals.get(parked.pending_approval_id or "")
        # the operator approves the *resolved* arguments, never the template
        assert approval.arguments == {"title": "T", "body": "draft body"}
        container.approvals.decide(approval.id, approve=True, actor="operator")
        resumed = container.runtime.resume_after_approval(task.id)
        assert resumed.task.status is TaskStatus.SUCCEEDED
        executions = container.tasks.history(task.id).tool_executions
        assert executions[1]["arguments"] == {"title": "T", "body": "draft body"}
        # the checkpoint keeps the unresolved template
        assert container.steps.list(task.id)[1].arguments["body"] == {
            "$from": "draft",
            "path": "message",
        }

    def test_dependent_step_does_not_run_when_its_dependency_fails(
        self, container: Container
    ) -> None:
        agent, session = _setup(container, allowed={"math.evaluate", "echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="dependency fails",
            input={
                "steps": [
                    {"id": "calc", "tool": "math.evaluate", "arguments": {"expression": "1/0"}},
                    {
                        "id": "use",
                        "tool": "echo",
                        "depends_on": ["calc"],
                        "arguments": {"message": {"$from": "calc", "path": "result"}},
                    },
                ]
            },
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "division_by_zero"
        assert _statuses(container, task.id) == ["failed", "pending"]
        assert len(container.tasks.history(task.id).tool_executions) == 1

    def test_unresolvable_reference_fails_the_task_explicitly(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="bad path",
            input={
                "steps": [
                    {"id": "src", "tool": "echo", "arguments": {"message": "x"}},
                    {
                        "id": "dst",
                        "tool": "echo",
                        "depends_on": ["src"],
                        "arguments": {"message": {"$from": "src", "path": "not_there"}},
                    },
                ]
            },
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "unresolved_reference"
        assert _statuses(container, task.id) == ["succeeded", "failed"]

    def test_next_ready_skips_steps_with_unmet_dependencies(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="chain",
            input={
                "steps": [
                    {"id": "a", "tool": "echo", "arguments": {"message": "a"}},
                    {"id": "b", "tool": "echo", "depends_on": ["a"], "arguments": {"message": "b"}},
                ]
            },
        )
        plan = parse_task_input(task.input)
        rows = container.steps.ensure_for_task(task, plan)
        assert container.steps.next_ready(task.id) == rows[0]
        started = container.steps.start(rows[0], attempt=1)
        failed = container.steps.fail(started, error={"code": "boom", "message": "boom"})
        # 'b' depends on 'a', which did not succeed: nothing is ready
        assert container.steps.next_ready(task.id) is None
        assert container.steps.has_open_steps(task.id) is True
        assert container.steps.outputs(task.id) == {}
        # a retry resets 'a'; the dependent becomes ready only once 'a' succeeds
        container.steps.reset_for_retry(task.id)
        again = container.steps.next_ready(task.id)
        assert again is not None and again.position == 0
        done = container.steps.succeed(again, output={"message": "a"}, execution_id=None)
        assert container.steps.next_ready(task.id) == rows[1]
        assert container.steps.outputs(task.id) == {"a": {"message": "a"}}
        assert failed.status is StepStatus.FAILED
        assert done.status is StepStatus.SUCCEEDED

    def test_next_ready_never_returns_a_running_step(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="stale",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        plan = parse_task_input(task.input)
        rows = container.steps.ensure_for_task(task, plan)
        started = container.steps.start(rows[0], attempt=1)
        assert started.status is StepStatus.RUNNING
        # the tool may already have run: it is not "ready" until recovery resets it
        assert container.steps.next_ready(task.id) is None
        assert container.steps.has_open_steps(task.id) is True
        container.steps.reset_for_retry(task.id, include_running=True)
        ready = container.steps.next_ready(task.id)
        assert ready is not None and ready.position == 0

    def test_executor_does_not_rerun_a_stale_running_step(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="stale",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        plan = parse_task_input(task.input)
        rows = container.steps.ensure_for_task(task, plan)
        container.steps.start(rows[0], attempt=1)
        container.tasks.enqueue(task.id)

        report = container.runtime.execute(task.id)

        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "incomplete_plan"
        assert report.tool_executions == []
        assert _statuses(container, task.id) == ["running"]


class TestCheckpointIntegrity:
    def test_step_write_is_compare_and_set(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="cas",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        container.tasks.enqueue(task.id)
        container.runtime.execute(task.id)
        step = container.steps.list(task.id)[0]
        stale = replace(step, status=StepStatus.FAILED, error={"code": "x"})
        assert container.uow.steps.update(stale, expected_status=StepStatus.PENDING) is False
        assert container.steps.list(task.id)[0].status is StepStatus.SUCCEEDED
        assert container.uow.steps.update(stale, expected_status=StepStatus.SUCCEEDED) is True
        assert container.steps.list(task.id)[0].status is StepStatus.FAILED

    def test_service_transition_conflict_is_structured(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="conflict",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        plan = parse_task_input(task.input)
        step = container.steps.ensure_for_task(task, plan)[0]
        container.steps.start(step, attempt=1)
        with pytest.raises(ConflictError) as exc:
            container.steps.start(step, attempt=1)  # stale: already running
        assert exc.value.details["current_status"] == "running"

    def test_cancel_marks_unstarted_steps_cancelled(self, container: Container) -> None:
        calls: list[str] = []

        class Hooked:
            spec = ToolSpec(
                name="hooked",
                description="cancels mid-run",
                input_schema={
                    "type": "object",
                    "properties": {"label": {"type": "string"}},
                    "additionalProperties": False,
                },
            )

            def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
                calls.append(str(arguments["label"]))
                if arguments["label"] == "first":
                    container.tasks.cancel(context.task_id, reason="stop")
                return ToolResult.success({"label": arguments["label"]})

        container.registry.register(Hooked())
        agent, session = _setup(container, allowed={"hooked"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="cancel",
            input={
                "steps": [
                    {"tool": "hooked", "arguments": {"label": "first"}},
                    {"tool": "hooked", "arguments": {"label": "second"}},
                ]
            },
        )
        container.tasks.enqueue(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.CANCELLED
        assert calls == ["first"]
        # the in-flight step finished and is checkpointed; the rest is cancelled
        assert _statuses(container, task.id) == ["succeeded", "cancelled"]

    def test_cancel_while_waiting_cancels_the_awaiting_step(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"mock.publish_report"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="publish",
            input={"tool": "mock.publish_report", "arguments": {"title": "T", "body": "B"}},
        )
        container.tasks.enqueue(task.id)
        parked = container.runtime.execute(task.id)
        container.tasks.cancel(task.id)
        assert _statuses(container, task.id) == ["cancelled"]
        assert container.approvals.get(parked.pending_approval_id or "").status is (
            ApprovalStatus.CANCELLED
        )


class TestLegacyBackfill:
    def test_task_without_step_rows_resumes_from_tool_calls(self, container: Container) -> None:
        """A task created before checkpoints existed keeps its progress."""
        agent, session = _setup(container, allowed={"echo", "mock.publish_report"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="legacy",
            input={
                "steps": [
                    {"tool": "echo", "arguments": {"message": "first"}},
                    {"tool": "mock.publish_report", "arguments": {"title": "T", "body": "B"}},
                    {"tool": "echo", "arguments": {"message": "last"}},
                ]
            },
        )
        container.tasks.enqueue(task.id)
        parked = container.runtime.execute(task.id)
        assert parked.task.tool_calls == 1
        # simulate the pre-Phase-3 state: no checkpoint rows at all
        container.uow.db.execute("DELETE FROM task_steps WHERE task_id = ?", (task.id,))
        container.approvals.decide(parked.pending_approval_id or "", approve=True, actor="op")
        resumed = container.runtime.resume_after_approval(task.id)
        assert resumed.task.status is TaskStatus.SUCCEEDED
        assert resumed.task.tool_calls == 3
        executions = container.tasks.history(task.id).tool_executions
        assert [e["tool_name"] for e in executions] == [
            "echo",
            "mock.publish_report",
            "echo",
        ]
        assert _statuses(container, task.id) == ["succeeded", "succeeded", "succeeded"]
