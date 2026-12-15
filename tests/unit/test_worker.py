"""Background worker tests: dispatch order, due retries, recovery and races."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from typing import Any

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import ConflictError
from agent_core.models import AgentStatus, TaskStatus
from agent_core.runtime.base import ExecutionReport
from agent_core.runtime.worker import TaskWorker
from agent_core.tools.base import ToolContext, ToolError, ToolResult, ToolSpec


class RecordingTool:
    def __init__(self, name: str = "record", *, fail_first: int = 0) -> None:
        self.calls: list[str] = []
        self._lock = threading.Lock()
        self._fail_first = fail_first
        self.spec = ToolSpec(
            name=name,
            description="records calls",
            input_schema={
                "type": "object",
                "properties": {"label": {"type": "string"}},
                "additionalProperties": False,
            },
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        label = str(arguments["label"])
        with self._lock:
            self.calls.append(label)
            count = len(self.calls)
        if count <= self._fail_first:
            raise ToolError("upstream_unavailable", "temporary outage", retryable=True)
        return ToolResult.success({"label": label})


def _setup(container: Container, *, allowed: set[str]):
    agent = container.agents.register(
        RegisterAgentRequest(name="worker-agent", allowed_tools=frozenset(allowed))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
    return agent, session


def _task(container: Container, agent_id: str, session_id: str, label: str, **kwargs):
    task = container.tasks.create(
        agent_id=agent_id,
        session_id=session_id,
        title=label,
        input={"tool": "record", "arguments": {"label": label}},
        **kwargs,
    )
    container.tasks.enqueue(task.id)
    return task


def _worker(container: Container, **kwargs: Any) -> TaskWorker:
    return TaskWorker(
        queue=container.queue,
        tasks=container.tasks,
        runtime=container.runtime,
        clock=container.clock,
        logger=container.logger,
        poll_interval_seconds=kwargs.pop("poll_interval_seconds", 0.02),
        batch_size=kwargs.pop("batch_size", 10),
        recover_on_start=kwargs.pop("recover_on_start", False),
    )


class TestDispatch:
    def test_dispatches_in_priority_order(self, container: Container) -> None:
        tool = RecordingTool()
        container.registry.register(tool)
        agent, session = _setup(container, allowed={"record"})
        for label, priority in (
            ("low", "low"),
            ("normal", "normal"),
            ("urgent", "urgent"),
            ("high", "high"),
        ):
            _task(container, agent.id, session.id, label, priority=priority)
        report = _worker(container).run_once()
        assert report.executed == 4
        assert report.succeeded == 4
        assert tool.calls == ["urgent", "high", "normal", "low"]

    def test_batch_size_limits_one_cycle(self, container: Container) -> None:
        container.registry.register(RecordingTool())
        agent, session = _setup(container, allowed={"record"})
        for i in range(5):
            _task(container, agent.id, session.id, f"t{i}")
        worker = _worker(container, batch_size=2)
        assert worker.run_once().executed == 2
        assert worker.run_once().executed == 2
        assert worker.run_once().executed == 1
        assert worker.run_once().executed == 0

    def test_blocked_tasks_are_not_dispatched(self, container: Container) -> None:
        container.registry.register(RecordingTool())
        agent, session = _setup(container, allowed={"record"})
        first = _task(container, agent.id, session.id, "first")
        second = _task(container, agent.id, session.id, "second", depends_on=[first.id])
        container.tasks.cancel(first.id)
        report = _worker(container).run_once()
        assert report.executed == 0
        assert container.tasks.get(second.id).status is TaskStatus.QUEUED

    def test_parked_task_is_left_for_the_operator(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"mock.publish_report"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="publish",
            input={"tool": "mock.publish_report", "arguments": {"title": "T", "body": "B"}},
        )
        container.tasks.enqueue(task.id)
        worker = _worker(container)
        report = worker.run_once()
        assert report.waiting_approval == 1
        assert container.tasks.get(task.id).status is TaskStatus.WAITING_APPROVAL
        assert worker.run_once().executed == 0

    def test_task_claimed_by_another_executor_is_skipped(self, container: Container) -> None:
        from agent_core.tasks.queue import TaskQueue

        container.registry.register(RecordingTool())
        agent, session = _setup(container, allowed={"record"})
        task = _task(container, agent.id, session.id, "claimed")

        class RacingQueue(TaskQueue):
            """Another executor claims every task between listing and dispatch."""

            def runnable(self, *, limit: int = 100, now: Any = None) -> list[Any]:
                listed = super().runnable(limit=limit, now=now)
                for item in listed:
                    container.uow.tasks.claim(
                        item.id, started_at="2026-01-01T00:00:00Z", now="2026-01-01T00:00:00Z"
                    )
                return listed

        worker = TaskWorker(
            queue=RacingQueue(container.tasks, clock=container.clock),
            tasks=container.tasks,
            runtime=container.runtime,
            clock=container.clock,
            logger=container.logger,
        )
        report = worker.run_once()
        assert report.executed == 0
        assert report.skipped == 1
        assert container.tasks.get(task.id).status is TaskStatus.RUNNING

    def test_executor_error_is_counted_and_the_cycle_continues(self, container: Container) -> None:
        container.registry.register(RecordingTool())
        agent, session = _setup(container, allowed={"record"})
        _task(container, agent.id, session.id, "one")
        _task(container, agent.id, session.id, "two")

        class FlakyRuntime:
            def __init__(self, inner: Any) -> None:
                self._inner = inner
                self.seen: list[str] = []

            def execute(self, task_id: str, *, trace_id: str | None = None) -> ExecutionReport:
                self.seen.append(task_id)
                if len(self.seen) == 1:
                    raise ConflictError("cannot run right now")
                return self._inner.execute(task_id, trace_id=trace_id)

        runtime = FlakyRuntime(container.runtime)
        worker = TaskWorker(
            queue=container.queue,  # type: ignore[arg-type]
            tasks=container.tasks,
            runtime=runtime,
            clock=container.clock,
            logger=container.logger,
        )
        report = worker.run_once()
        assert report.errors == 1
        assert report.executed == 1
        assert len(runtime.seen) == 2

    def test_status_reports_the_last_cycle(self, container: Container) -> None:
        worker = _worker(container)
        status = worker.status()
        assert status["running"] is False
        assert status["cycles"] == 0
        assert status["last_report"] is None
        worker.run_once()
        status = worker.status()
        assert status["cycles"] == 1
        assert status["last_report"]["executed"] == 0


class TestRetries:
    def test_due_retry_is_released_and_executed_in_one_cycle(
        self, clock_container: Container, manual_clock
    ) -> None:
        tool = RecordingTool(fail_first=1)
        clock_container.registry.register(tool)
        agent, session = _setup(clock_container, allowed={"record"})
        task = _task(clock_container, agent.id, session.id, "flaky", max_attempts=2)
        first = clock_container.runtime.execute(task.id)
        assert first.task.status is TaskStatus.RETRY_SCHEDULED
        worker = _worker(clock_container)
        assert worker.run_once().released == 0  # backoff not elapsed
        manual_clock.advance(1.5)
        report = worker.run_once()
        assert report.released == 1
        assert report.executed == 1
        assert report.succeeded == 1
        assert clock_container.tasks.get(task.id).status is TaskStatus.SUCCEEDED
        assert clock_container.tasks.get(task.id).attempt == 2
        assert tool.calls == ["flaky", "flaky"]

    def test_retry_is_not_released_before_it_is_due(
        self, clock_container: Container, manual_clock
    ) -> None:
        clock_container.registry.register(RecordingTool(fail_first=5))
        agent, session = _setup(clock_container, allowed={"record"})
        task = _task(clock_container, agent.id, session.id, "flaky", max_attempts=5)
        clock_container.runtime.execute(task.id)
        report = _worker(clock_container).run_once()
        assert report.released == 0
        assert report.executed == 0
        assert clock_container.tasks.get(task.id).status is TaskStatus.RETRY_SCHEDULED


class TestRecovery:
    def _orphan(self, container: Container, **kwargs):
        from agent_core.tasks.plan import parse_task_input

        container.registry.register(RecordingTool())
        agent, session = _setup(container, allowed={"record"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="orphan",
            input={
                "steps": [
                    {"id": "one", "tool": "record", "arguments": {"label": "one"}},
                    {"id": "two", "tool": "record", "arguments": {"label": "two"}},
                ]
            },
            **kwargs,
        )
        container.tasks.enqueue(task.id)
        # an executor that dies mid-step: claimed, attempt open, step two running
        container.tasks.claim_for_execution(task.id)
        container.tasks.begin_attempt(task.id)
        container.uow.agents.update_status(
            container.agents.get(agent.id).__class__(
                **{
                    **{
                        f: getattr(container.agents.get(agent.id), f)
                        for f in (
                            "id",
                            "name",
                            "description",
                            "version",
                            "status",
                            "capabilities",
                            "allowed_tools",
                            "max_tool_calls_per_task",
                            "created_at",
                            "updated_at",
                            "metadata",
                        )
                    },
                    "status": AgentStatus.BUSY,
                }
            ),
            expected_status=AgentStatus.READY,
        )
        rows = container.steps.ensure_for_task(
            container.tasks.get(task.id), parse_task_input(task.input)
        )
        done = container.steps.start(rows[0], attempt=1)
        container.steps.succeed(done, output={"label": "one"}, execution_id=None)
        container.steps.start(container.steps.list(task.id)[1], attempt=1)
        return agent, task

    def test_orphan_is_recovered_and_retried(self, container: Container) -> None:
        agent, task = self._orphan(container, max_attempts=2)
        worker = _worker(container, recover_on_start=True)
        assert worker.recover() == 1
        recovered = container.tasks.get(task.id)
        assert recovered.status is TaskStatus.RETRY_SCHEDULED
        assert recovered.error is not None
        assert recovered.error["code"] == "interrupted"
        assert container.agents.get(agent.id).status is AgentStatus.READY
        assert [s.status.value for s in container.steps.list(task.id)] == ["succeeded", "pending"]
        assert [(a.attempt, a.status) for a in container.tasks.attempts(task.id)] == [
            (1, "interrupted")
        ]
        # the retry re-runs only the unfinished step
        container.tasks.retry(task.id)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.SUCCEEDED
        assert [e["tool_name"] for e in report.tool_executions] == ["record"]
        assert report.task.result == {
            "steps_executed": 2,
            "outputs": [{"label": "one"}, {"label": "two"}],
        }

    def test_orphan_fails_when_no_attempt_is_left(self, container: Container) -> None:
        _, task = self._orphan(container)
        _worker(container, recover_on_start=True).recover()
        failed = container.tasks.get(task.id)
        assert failed.status is TaskStatus.FAILED
        assert failed.error is not None
        assert failed.error["code"] == "interrupted"

    def test_waiting_approval_task_is_not_recovered(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"mock.publish_report"})
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="publish",
            input={"tool": "mock.publish_report", "arguments": {"title": "T", "body": "B"}},
        )
        container.tasks.enqueue(task.id)
        container.runtime.execute(task.id)
        assert _worker(container, recover_on_start=True).recover() == 0
        assert container.tasks.get(task.id).status is TaskStatus.WAITING_APPROVAL

    def test_loop_recovers_on_its_first_cycle(self, container: Container) -> None:
        _, task = self._orphan(container, max_attempts=2)
        worker = _worker(container, recover_on_start=True)
        worker.start()
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if container.tasks.get(task.id).status is not TaskStatus.RUNNING:
                    break
                time.sleep(0.02)
        finally:
            worker.stop()
        assert container.tasks.get(task.id).status is TaskStatus.RETRY_SCHEDULED


class TestLoopAndConcurrency:
    def test_loop_processes_work_and_stops(self, container: Container) -> None:
        container.registry.register(RecordingTool())
        agent, session = _setup(container, allowed={"record"})
        task = _task(container, agent.id, session.id, "loop")
        worker = _worker(container)
        worker.start()
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if container.tasks.get(task.id).status is TaskStatus.SUCCEEDED:
                    break
                time.sleep(0.02)
        finally:
            worker.stop()
        assert container.tasks.get(task.id).status is TaskStatus.SUCCEEDED
        assert worker.running is False
        assert worker.status()["cycles"] >= 1
        worker.start()  # restartable
        assert worker.running is True
        worker.stop()

    def test_two_workers_never_execute_a_task_twice(self, container: Container) -> None:
        tool = RecordingTool()
        container.registry.register(tool)
        agent, session = _setup(container, allowed={"record"})
        tasks = [_task(container, agent.id, session.id, f"t{i}") for i in range(8)]
        workers = [_worker(container), _worker(container)]
        barrier = threading.Barrier(len(workers))

        def run(worker: TaskWorker) -> None:
            barrier.wait()
            for _ in range(6):
                worker.run_once()

        threads = [threading.Thread(target=run, args=(w,)) for w in workers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        assert sorted(tool.calls) == sorted(f"t{i}" for i in range(8))
        assert all(container.tasks.get(t.id).status is TaskStatus.SUCCEEDED for t in tasks)
        # exactly one worker executed each task
        assert sum(w.status()["totals"]["executed"] for w in workers) == 8
        assert sum(w.status()["totals"]["succeeded"] for w in workers) == 8

    def test_worker_survives_an_unexpected_error(self, container: Container) -> None:
        class Exploding:
            def execute(self, task_id: str, *, trace_id: str | None = None) -> ExecutionReport:
                raise RuntimeError("boom")

        container.registry.register(RecordingTool())
        agent, session = _setup(container, allowed={"record"})
        _task(container, agent.id, session.id, "one")
        worker = TaskWorker(
            queue=container.queue,  # type: ignore[arg-type]
            tasks=container.tasks,
            runtime=Exploding(),
            clock=container.clock,
            logger=container.logger,
        )
        report = worker.run_once()
        assert report.errors == 1
        assert report.executed == 0
