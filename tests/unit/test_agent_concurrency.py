"""Multi-agent coordination: per-agent serialization, guards and recovery.

One agent runs one task at a time by default (``agent_max_concurrent_tasks``);
different agents run independently.  The guarantee is enforced inside the
atomic claim, so it holds across threads and processes sharing the database.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Mapping
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.router import Request
from agent_core.api.server import create_server
from agent_core.bootstrap import Container, build_container
from agent_core.config import Settings
from agent_core.errors import AgentBusyError, DuplicateExecutionError, ValidationError
from agent_core.models import AgentStatus, TaskStatus
from agent_core.tools.base import ToolContext, ToolResult, ToolSpec

AUTH = {"authorization": "Bearer test-token"}


class BarrierTool:
    """Records calls; the first ``parties`` calls block until all have arrived.

    The gate opens only if ``parties`` executions really overlap in time, so a
    test that expects parallel execution fails (after ``timeout``) when the
    runtime serializes them.  Later calls pass straight through.
    """

    def __init__(self, parties: int, timeout: float = 5.0) -> None:
        self.parties = parties
        self.timeout = timeout
        self.arrived = 0
        self.opened = threading.Event()
        self.calls: list[str] = []
        self._lock = threading.Lock()
        self.spec = ToolSpec(
            name="record",
            description="records calls",
            input_schema={
                "type": "object",
                "properties": {"label": {"type": "string"}},
                "additionalProperties": False,
            },
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        with self._lock:
            self.calls.append(str(arguments["label"]))
            wait = self.arrived < self.parties
            if wait:
                self.arrived += 1
                if self.arrived == self.parties:
                    self.opened.set()
        if wait and not self.opened.wait(timeout=self.timeout):
            raise RuntimeError(f"only {self.arrived} of {self.parties} calls overlapped")
        return ToolResult.success({"label": arguments["label"]})


class OverlapTool:
    """Records calls and flags any two calls that overlap in time."""

    def __init__(self, hold_seconds: float = 0.05) -> None:
        self.hold_seconds = hold_seconds
        self.calls: list[str] = []
        self.overlapped = False
        self._active = 0
        self._lock = threading.Lock()
        self.spec = ToolSpec(
            name="record",
            description="records calls",
            input_schema={
                "type": "object",
                "properties": {"label": {"type": "string"}},
                "additionalProperties": False,
            },
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        with self._lock:
            self._active += 1
            self.overlapped = self.overlapped or self._active > 1
        time.sleep(self.hold_seconds)
        with self._lock:
            self._active -= 1
            self.calls.append(str(arguments["label"]))
        return ToolResult.success({"label": arguments["label"]})


def _agent(container: Container, name: str, *, tools: frozenset[str] = frozenset({"echo"})):
    return container.agents.register(RegisterAgentRequest(name=name, allowed_tools=tools))


_RECORD = frozenset({"echo", "record"})


def _task(container: Container, agent_id: str, label: str = "x", *, tool: str = "echo", **kwargs):
    session = container.sessions.activate(container.sessions.create(agent_id=agent_id).id)
    task = container.tasks.create(
        agent_id=agent_id,
        session_id=session.id,
        title=label,
        input={
            "tool": tool,
            "arguments": {"message": label} if tool == "echo" else {"label": label},
        },
        **kwargs,
    )
    container.tasks.enqueue(task.id)
    return task


@pytest.fixture()
def parallel(settings: Settings):
    """Two agents may each run two tasks; the worker uses four threads."""
    container = build_container(
        settings.with_overrides(agent_max_concurrent_tasks=2, worker_concurrency=4), env={}
    )
    try:
        yield container
    finally:
        container.close()


class TestClaimGuard:
    def test_default_is_one_task_per_agent(self, container: Container) -> None:
        assert container.tasks.agent_max_concurrent_tasks == 1
        agent = _agent(container, "solo")
        first = _task(container, agent.id, "first")
        second = _task(container, agent.id, "second")
        container.tasks.claim_for_execution(first.id)
        with pytest.raises(AgentBusyError) as excinfo:
            container.tasks.claim_for_execution(second.id)
        assert excinfo.value.code == "agent_busy"
        assert excinfo.value.details == {
            "task_id": second.id,
            "agent_id": agent.id,
            "max_concurrent_tasks": 1,
        }
        # the refused claim left the task queued and untouched
        assert container.tasks.get(second.id).status is TaskStatus.QUEUED
        assert container.tasks.get(second.id).started_at is None

    def test_different_agents_are_independent(self, container: Container) -> None:
        one = _agent(container, "one")
        two = _agent(container, "two")
        first = _task(container, one.id, "first")
        second = _task(container, two.id, "second")
        assert container.tasks.claim_for_execution(first.id).status is TaskStatus.RUNNING
        assert container.tasks.claim_for_execution(second.id).status is TaskStatus.RUNNING

    def test_the_limit_is_configurable(self, parallel: Container) -> None:
        assert parallel.tasks.agent_max_concurrent_tasks == 2
        agent = _agent(parallel, "two-at-once")
        tasks = [_task(parallel, agent.id, f"t{i}") for i in range(3)]
        parallel.tasks.claim_for_execution(tasks[0].id)
        parallel.tasks.claim_for_execution(tasks[1].id)
        with pytest.raises(AgentBusyError):
            parallel.tasks.claim_for_execution(tasks[2].id)
        assert parallel.tasks.running_count(agent.id) == 2

    def test_a_finished_task_frees_the_slot(self, container: Container) -> None:
        agent = _agent(container, "serial")
        first = _task(container, agent.id, "first")
        second = _task(container, agent.id, "second")
        container.runtime.execute(first.id)
        assert container.runtime.execute(second.id).task.status is TaskStatus.SUCCEEDED

    def test_an_already_running_task_is_still_a_duplicate(self, container: Container) -> None:
        agent = _agent(container, "dup")
        task = _task(container, agent.id)
        container.tasks.claim_for_execution(task.id)
        with pytest.raises(DuplicateExecutionError):
            container.tasks.claim_for_execution(task.id)

    def test_only_one_of_two_racing_claims_wins(self, container: Container) -> None:
        agent = _agent(container, "racing")
        first = _task(container, agent.id, "first")
        second = _task(container, agent.id, "second")
        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        lock = threading.Lock()

        def claim(task_id: str) -> None:
            barrier.wait()
            try:
                container.tasks.claim_for_execution(task_id)
                outcome = "won"
            except AgentBusyError:
                outcome = "busy"
            with lock:
                outcomes.append(outcome)

        threads = [
            threading.Thread(target=claim, args=(first.id,)),
            threading.Thread(target=claim, args=(second.id,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert sorted(outcomes) == ["busy", "won"]
        assert container.tasks.running_count(agent.id) == 1

    def test_the_repository_guard_is_optional(self, container: Container) -> None:
        agent = _agent(container, "unguarded")
        first = _task(container, agent.id, "first")
        second = _task(container, agent.id, "second")
        now = "2026-01-01T00:00:00Z"
        assert container.uow.tasks.claim(first.id, started_at=now, now=now) is True
        # no guard -> the repository itself allows a second running task
        assert container.uow.tasks.claim(second.id, started_at=now, now=now) is True


class TestCounts:
    def test_running_and_status_counts(self, container: Container) -> None:
        one = _agent(container, "one")
        two = _agent(container, "two")
        first = _task(container, one.id, "first")
        _task(container, one.id, "queued")
        second = _task(container, two.id, "second")
        container.tasks.claim_for_execution(first.id)
        container.tasks.claim_for_execution(second.id)
        assert container.tasks.running_count(one.id) == 1
        assert container.tasks.running_count(two.id) == 1
        assert container.tasks.running_counts() == {one.id: 1, two.id: 1}
        assert container.tasks.status_counts(one.id) == {"running": 1, "queued": 1}
        assert container.tasks.status_counts() == {"running": 2, "queued": 1}
        assert container.tasks.count_queued() == 1


class TestResumeGuard:
    def test_resuming_while_the_agent_runs_another_task_is_refused(
        self, container: Container
    ) -> None:
        agent = _agent(container, "resumer")
        running = _task(container, agent.id, "running")
        container.tasks.claim_for_execution(running.id)
        waiting = _task(container, agent.id, "waiting")
        container.tasks.transition(waiting.id, TaskStatus.WAITING_APPROVAL, reason="review")
        with pytest.raises(AgentBusyError):
            container.tasks.resume_from_approval(waiting.id)
        assert container.tasks.get(waiting.id).status is TaskStatus.WAITING_APPROVAL

    def test_resuming_works_when_the_agent_is_free(self, container: Container) -> None:
        agent = _agent(container, "resumer")
        waiting = _task(container, agent.id, "waiting")
        container.tasks.transition(waiting.id, TaskStatus.WAITING_APPROVAL, reason="review")
        assert container.tasks.resume_from_approval(waiting.id).status is TaskStatus.RUNNING

    def test_a_task_that_left_waiting_is_still_a_duplicate(self, container: Container) -> None:
        agent = _agent(container, "resumer")
        task = _task(container, agent.id)
        with pytest.raises(DuplicateExecutionError):
            container.tasks.resume_from_approval(task.id)


class TestQueue:
    def test_tasks_of_a_busy_agent_are_blocked_with_a_reason(self, container: Container) -> None:
        agent = _agent(container, "queued")
        first = _task(container, agent.id, "first")
        second = _task(container, agent.id, "second")
        container.tasks.claim_for_execution(first.id)
        assert container.queue.runnable() == []
        blocked = container.queue.blocked()
        assert [item["task_id"] for item in blocked] == [second.id]
        assert blocked[0]["reason"] == "agent_busy"
        assert container.queue.blocked_reason(container.tasks.get(second.id)) == "agent_busy"

    def test_another_agent_stays_runnable(self, container: Container) -> None:
        one = _agent(container, "one")
        two = _agent(container, "two")
        first = _task(container, one.id, "first")
        second = _task(container, two.id, "second")
        container.tasks.claim_for_execution(first.id)
        assert [t.id for t in container.queue.runnable()] == [second.id]

    def test_reasons_are_ordered_by_severity(self, container: Container) -> None:
        agent = _agent(container, "reasons")
        running = _task(container, agent.id, "running")
        container.tasks.claim_for_execution(running.id)
        dependent = _task(container, agent.id, "dependent", depends_on=[running.id])
        assert container.queue.blocked_reason(container.tasks.get(dependent.id)) == (
            "dependencies_unsatisfied"
        )
        assert container.queue.blocked_reason(container.tasks.get(running.id)) == "status_running"

    def test_view_pages_and_reports_consistency(self, container: Container) -> None:
        agent = _agent(container, "view")
        tasks = [_task(container, agent.id, f"t{i}") for i in range(3)]
        view = container.queue.view(limit=2)
        assert [item["id"] for item in view["runnable"]] == [tasks[0].id, tasks[1].id]
        assert view["has_more"] == {"runnable": True, "blocked": False, "due_retries": False}
        assert view["truncated"] is False and view["scan_limit"] == 500
        assert view["stats"]["runnable"] == 3
        rest = container.queue.view(limit=2, offset=2)
        assert [item["id"] for item in rest["runnable"]] == [tasks[2].id]
        assert rest["has_more"]["runnable"] is False

    def test_stats_count_every_status(self, container: Container) -> None:
        agent = _agent(container, "stats")
        done = _task(container, agent.id, "done")
        container.runtime.execute(done.id)
        _task(container, agent.id, "queued")
        stats = container.queue.stats()
        assert stats["counts"]["succeeded"] == 1
        assert stats["counts"]["queued"] == 1
        assert stats["runnable"] == 1
        assert stats["agent_max_concurrent_tasks"] == 1


class TestWorker:
    def test_two_tasks_of_one_agent_run_one_after_the_other(self, container: Container) -> None:
        tool = OverlapTool()
        container.registry.register(tool)
        agent = _agent(container, "serial", tools=_RECORD)
        tasks = [_task(container, agent.id, f"t{i}", tool="record") for i in range(2)]
        report = container.worker.run_once()
        # both run in one cycle, never at the same time
        assert report.executed == 2 and report.succeeded == 2
        assert tool.calls == ["t0", "t1"]
        assert tool.overlapped is False
        assert all(container.tasks.get(t.id).status is TaskStatus.SUCCEEDED for t in tasks)

    def test_a_sequential_worker_never_overlaps_two_agents(self, container: Container) -> None:
        tool = OverlapTool()
        container.registry.register(tool)
        agents = [_agent(container, f"seq-{i}", tools=_RECORD) for i in range(2)]
        for agent in agents:
            _task(container, agent.id, agent.name, tool="record")
        assert container.worker.run_once().succeeded == 2
        assert tool.overlapped is False

    def test_different_agents_run_in_parallel_when_concurrency_allows(
        self, settings: Settings
    ) -> None:
        container = build_container(settings.with_overrides(worker_concurrency=4), env={})
        try:
            tool = BarrierTool(3)
            container.registry.register(tool)
            agents = [_agent(container, f"agent-{i}", tools=_RECORD) for i in range(3)]
            tasks = [_task(container, agent.id, agent.name, tool="record") for agent in agents]
            report = container.worker.run_once()
            # the barrier only releases if three executions really overlapped
            assert report.succeeded == 3
            assert sorted(tool.calls) == sorted(agent.name for agent in agents)
            assert all(container.tasks.get(t.id).status is TaskStatus.SUCCEEDED for t in tasks)
            assert container.worker.status()["concurrency"] == 4
        finally:
            container.close()

    def test_a_busy_agent_is_skipped_not_an_error(self, settings: Settings) -> None:
        container = build_container(settings.with_overrides(worker_concurrency=4), env={})
        try:
            container.registry.register(BarrierTool(2))
            one = _agent(container, "one", tools=_RECORD)
            two = _agent(container, "two", tools=_RECORD)
            first = _task(container, one.id, "one-a", tool="record")
            second = _task(container, one.id, "one-b", tool="record")
            third = _task(container, two.id, "two-a", tool="record")
            report = container.worker.run_once()
            # two agents ran in parallel; the second task of agent one was
            # refused by the claim guard and is a skip, not an error
            assert report.succeeded == 2
            assert report.skipped == 1
            assert report.errors == 0
            assert sorted(container.tasks.get(t.id).status.value for t in (first, second)) == [
                "queued",
                "succeeded",
            ]
            assert container.tasks.get(third.id).status is TaskStatus.SUCCEEDED
            container.worker.run_once()
            assert all(
                container.tasks.get(t.id).status is TaskStatus.SUCCEEDED
                for t in (first, second, third)
            )
        finally:
            container.close()

    def test_worker_metrics_count_cycles_and_outcomes(self, container: Container) -> None:
        agent = _agent(container, "metered")
        _task(container, agent.id, "done")
        container.worker.run_once()
        counters = {
            (c["name"], tuple(sorted(c["labels"].items()))): c["value"]
            for c in container.metrics.snapshot()["counters"]
        }
        assert counters[("agent_core_worker_cycles_total", ())] == 1.0
        assert (
            counters[("agent_core_worker_cycle_outcomes_total", (("outcome", "succeeded"),))] == 1.0
        )


class TestApi:
    def test_executing_a_second_task_of_a_busy_agent_is_a_conflict(
        self, container: Container
    ) -> None:
        server = create_server(container)
        try:
            agent = _agent(container, "api")
            first = _task(container, agent.id, "first")
            second = _task(container, agent.id, "second")
            container.tasks.claim_for_execution(first.id)
            response = server.handle(
                Request(
                    method="POST",
                    path=f"/v1/tasks/{second.id}/execute",
                    headers={k.lower(): v for k, v in AUTH.items()},
                )
            )
            assert response.status == 409
            assert response.body["error"]["code"] == "agent_busy"
            assert response.body["error"]["details"]["max_concurrent_tasks"] == 1
        finally:
            server.close()

    def test_execute_body_is_a_report(self, container: Container) -> None:
        server = create_server(container)
        try:
            agent = _agent(container, "api")
            task = _task(container, agent.id, "only")
            response = server.handle(
                Request(
                    method="POST",
                    path=f"/v1/tasks/{task.id}/execute",
                    headers={k.lower(): v for k, v in AUTH.items()},
                )
            )
            assert response.status == 200
            assert response.body["task"]["status"] == "succeeded"
        finally:
            server.close()


class TestOrphanedAgents:
    def test_a_busy_agent_without_a_running_task_is_released(self, container: Container) -> None:
        agent = _agent(container, "orphan")
        container.agents.transition(agent.id, AgentStatus.BUSY, reason="crashed mid-task")
        released = container.tasks.recover_orphaned_agents()
        assert released == [agent.id]
        assert container.agents.get(agent.id).status is AgentStatus.READY
        types = [event["type"] for event in container.events.list(aggregate_id=agent.id, limit=100)]
        assert types[-2:] == ["agent.status_changed", "agent.ready"]

    def test_an_agent_with_a_running_task_is_left_alone(self, container: Container) -> None:
        agent = _agent(container, "working")
        task = _task(container, agent.id)
        container.tasks.claim_for_execution(task.id)
        container.agents.transition(agent.id, AgentStatus.BUSY, reason="executing")
        assert container.tasks.recover_orphaned_agents() == []
        assert container.agents.get(agent.id).status is AgentStatus.BUSY

    def test_agents_in_other_states_are_untouched(self, container: Container) -> None:
        for name, status in (
            ("ready", AgentStatus.READY),
            ("suspended", AgentStatus.SUSPENDED),
        ):
            agent = _agent(container, name)
            if status is not AgentStatus.READY:
                container.agents.transition(agent.id, status, reason="test")
            assert container.tasks.recover_orphaned_agents() == []
            assert container.agents.get(agent.id).status is status

    def test_task_recovery_releases_orphaned_agents_too(self, container: Container) -> None:
        agent = _agent(container, "crashed")
        task = _task(container, agent.id)
        container.tasks.claim_for_execution(task.id)
        container.agents.transition(agent.id, AgentStatus.BUSY, reason="executing")
        recovered = container.tasks.recover_interrupted_tasks()
        assert [t.id for t in recovered] == [task.id]
        assert container.agents.get(agent.id).status is AgentStatus.READY


class TestStatusOwnership:
    def test_a_config_write_never_clobbers_a_concurrent_status_change(
        self, container: Container
    ) -> None:
        agent = _agent(container, "racing-config")
        stale = container.agents.get(agent.id)  # read while still ready
        container.agents.transition(agent.id, AgentStatus.SUSPENDED, reason="operator")
        container.uow.agents.update_config(stale)  # a late write with the stale status
        assert container.agents.get(agent.id).status is AgentStatus.SUSPENDED

    def test_the_status_write_is_still_a_compare_and_set(self, container: Container) -> None:
        agent = _agent(container, "cas")
        stale = container.agents.get(agent.id)
        container.agents.transition(agent.id, AgentStatus.SUSPENDED, reason="operator")
        moved = stale.with_status(AgentStatus.BUSY, at=container.clock.now(), reason="stale")
        assert container.uow.agents.update_status(moved, expected_status=AgentStatus.READY) is False
        assert container.agents.get(agent.id).status is AgentStatus.SUSPENDED

    def test_permission_and_model_updates_use_the_config_write(self, container: Container) -> None:
        agent = _agent(container, "config")
        container.agents.update_permissions(
            agent.id, allowed_tools=frozenset({"time.now"}), max_tool_calls_per_task=4
        )
        container.agents.update_model_config(agent.id, system_prompt="be brief")
        stored = container.agents.get(agent.id)
        assert stored.allowed_tools == frozenset({"time.now"})
        assert stored.max_tool_calls_per_task == 4
        assert stored.system_prompt == "be brief"
        assert stored.status is AgentStatus.READY


class TestDependencyCycles:
    def test_a_cycle_is_detected(self, container: Container) -> None:
        agent = _agent(container, "graph")
        first = _task(container, agent.id, "first")
        second = _task(container, agent.id, "second", depends_on=[first.id])
        third = _task(container, agent.id, "third", depends_on=[second.id])
        assert container.tasks.would_create_cycle(first.id, [second.id]) is True
        assert container.tasks.would_create_cycle(first.id, [third.id]) is True
        assert container.tasks.would_create_cycle(first.id, [first.id]) is True
        assert container.tasks.would_create_cycle(third.id, [first.id]) is False
        assert container.tasks.would_create_cycle("tsk_unknown", [third.id]) is False

    def test_a_diamond_is_not_a_cycle(self, container: Container) -> None:
        agent = _agent(container, "diamond")
        root = _task(container, agent.id, "root")
        left = _task(container, agent.id, "left", depends_on=[root.id])
        right = _task(container, agent.id, "right", depends_on=[root.id])
        bottom = _task(container, agent.id, "bottom", depends_on=[left.id, right.id])
        # joining two branches is fine; making the root depend on the join is not
        assert container.tasks.would_create_cycle(bottom.id, [left.id, right.id]) is False
        assert container.tasks.would_create_cycle(root.id, [bottom.id]) is True
        assert container.tasks.would_create_cycle(left.id, [bottom.id]) is True

    def test_creation_rejects_a_cycle_when_ids_are_supplied(self, container: Container) -> None:
        agent = _agent(container, "supplied")
        session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
        upstream = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="upstream",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        with pytest.raises(ValidationError) as excinfo:
            container.tasks._parse_depends_on([upstream.id], task_id=upstream.id)
        assert excinfo.value.details["field"] == "depends_on"
        assert json.dumps(excinfo.value.details).endswith("}")
