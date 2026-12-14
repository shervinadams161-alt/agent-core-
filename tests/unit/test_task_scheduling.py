"""Task scheduling tests: priority, task dependencies, ``not_before`` and the queue."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import (
    DependenciesUnsatisfiedError,
    TaskNotRunnableError,
    ValidationError,
)
from agent_core.models import TaskPriority, TaskStatus


def _setup(container: Container, *, allowed: set[str] | None = None):
    agent = container.agents.register(
        RegisterAgentRequest(
            name="sched-agent",
            allowed_tools=frozenset(allowed if allowed is not None else {"echo"}),
        )
    )
    session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
    return agent, session


def _task(container: Container, agent_id: str, session_id: str, title: str, **kwargs):
    return container.tasks.create(
        agent_id=agent_id,
        session_id=session_id,
        title=title,
        input={"tool": "echo", "arguments": {"message": title}},
        **kwargs,
    )


class TestPriority:
    def test_default_priority_is_normal(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _task(container, agent.id, session.id, "t")
        assert task.priority is TaskPriority.NORMAL
        assert task.to_dict()["priority"] == "normal"

    def test_priority_is_persisted(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _task(container, agent.id, session.id, "t", priority="urgent")
        assert container.tasks.get(task.id).priority is TaskPriority.URGENT

    def test_unknown_priority_rejected(self, container: Container) -> None:
        agent, session = _setup(container)
        with pytest.raises(ValidationError) as exc:
            _task(container, agent.id, session.id, "t", priority="whenever")
        assert exc.value.details["field"] == "priority"

    def test_queue_orders_by_priority_then_age(self, container: Container) -> None:
        agent, session = _setup(container)
        for title, priority in (
            ("low", "low"),
            ("normal-1", "normal"),
            ("urgent", "urgent"),
            ("high", "high"),
            ("normal-2", "normal"),
        ):
            task = _task(container, agent.id, session.id, title, priority=priority)
            container.tasks.enqueue(task.id)
        assert [t.title for t in container.queue.runnable()] == [
            "urgent",
            "high",
            "normal-1",
            "normal-2",
            "low",
        ]


class TestTaskDependencies:
    def test_depends_on_is_persisted_and_deduplicated(self, container: Container) -> None:
        agent, session = _setup(container)
        first = _task(container, agent.id, session.id, "first")
        second = _task(container, agent.id, session.id, "second", depends_on=[first.id, first.id])
        assert second.depends_on == (first.id,)
        assert container.tasks.get(second.id).depends_on == (first.id,)
        assert container.tasks.get(second.id).to_dict()["depends_on"] == [first.id]

    def test_unknown_dependency_rejected(self, container: Container) -> None:
        agent, session = _setup(container)
        with pytest.raises(ValidationError) as exc:
            _task(container, agent.id, session.id, "t", depends_on=["tsk_missing"])
        assert exc.value.details["unknown"] == ["tsk_missing"]

    def test_depends_on_must_be_a_list_of_ids(self, container: Container) -> None:
        agent, session = _setup(container)
        with pytest.raises(ValidationError):
            _task(container, agent.id, session.id, "t", depends_on="tsk_x")
        with pytest.raises(ValidationError):
            _task(container, agent.id, session.id, "t", depends_on=[1])

    def test_execution_is_refused_until_dependencies_succeed(self, container: Container) -> None:
        agent, session = _setup(container)
        first = _task(container, agent.id, session.id, "first")
        second = _task(container, agent.id, session.id, "second", depends_on=[first.id])
        container.tasks.enqueue(second.id)
        with pytest.raises(DependenciesUnsatisfiedError) as exc:
            container.runtime.execute(second.id)
        assert exc.value.details["unmet"] == [{"task_id": first.id, "status": "created"}]
        # The refused claim left the task queued and untouched.
        assert container.tasks.get(second.id).status is TaskStatus.QUEUED
        assert container.tasks.get(second.id).attempt == 0

    def test_failed_dependency_blocks_forever(self, container: Container) -> None:
        agent, session = _setup(container, allowed=set())
        first = _task(container, agent.id, session.id, "first")  # will be denied
        second = _task(container, agent.id, session.id, "second", depends_on=[first.id])
        container.tasks.enqueue(first.id)
        container.tasks.enqueue(second.id)
        container.runtime.execute(first.id)
        assert container.tasks.get(first.id).status is TaskStatus.FAILED
        assert container.queue.blocked()[0]["reason"] == "dependencies_unsatisfied"
        with pytest.raises(DependenciesUnsatisfiedError):
            container.runtime.execute(second.id)

    def test_succeeded_dependency_unblocks(self, container: Container) -> None:
        agent, session = _setup(container)
        first = _task(container, agent.id, session.id, "first")
        second = _task(container, agent.id, session.id, "second", depends_on=[first.id])
        container.tasks.enqueue(first.id)
        container.tasks.enqueue(second.id)
        assert container.queue.runnable() == [container.tasks.get(first.id)]
        container.runtime.execute(first.id)
        assert [t.id for t in container.queue.runnable()] == [second.id]
        report = container.runtime.execute(second.id)
        assert report.task.status is TaskStatus.SUCCEEDED

    def test_dependency_chain_across_agents(self, container: Container) -> None:
        producer, producer_session = _setup(container)
        consumer = container.agents.register(
            RegisterAgentRequest(name="consumer-agent", allowed_tools=frozenset({"echo"}))
        )
        consumer_session = container.sessions.activate(
            container.sessions.create(agent_id=consumer.id).id
        )
        first = _task(container, producer.id, producer_session.id, "produce")
        second = _task(
            container, consumer.id, consumer_session.id, "consume", depends_on=[first.id]
        )
        container.tasks.enqueue(first.id)
        container.tasks.enqueue(second.id)
        assert [t.id for t in container.queue.runnable()] == [first.id]
        assert container.worker is not None
        assert container.worker.run_once().executed == 1
        assert [t.id for t in container.queue.runnable()] == [second.id]
        assert container.worker.run_once().executed == 1
        assert container.tasks.get(first.id).status is TaskStatus.SUCCEEDED
        assert container.tasks.get(second.id).status is TaskStatus.SUCCEEDED

    def test_cancelled_dependency_blocks(self, container: Container) -> None:
        agent, session = _setup(container)
        first = _task(container, agent.id, session.id, "first")
        second = _task(container, agent.id, session.id, "second", depends_on=[first.id])
        container.tasks.cancel(first.id)
        container.tasks.enqueue(second.id)
        assert container.tasks.unmet_dependencies(container.tasks.get(second.id)) == [
            {"task_id": first.id, "status": "cancelled"}
        ]


class TestNotBefore:
    def test_future_schedule_refuses_execution(self, container: Container) -> None:
        agent, session = _setup(container)
        due = container.clock.now() + timedelta(hours=1)
        task = _task(container, agent.id, session.id, "later", not_before=due)
        container.tasks.enqueue(task.id)
        with pytest.raises(TaskNotRunnableError) as exc:
            container.runtime.execute(task.id)
        assert exc.value.details["not_before"] == due.isoformat().replace("+00:00", "Z")
        assert container.queue.blocked()[0]["reason"] == "scheduled_for_later"
        assert container.queue.runnable() == []

    def test_past_schedule_runs(self, container: Container) -> None:
        agent, session = _setup(container)
        due = container.clock.now() - timedelta(minutes=1)
        task = _task(container, agent.id, session.id, "past", not_before=due)
        container.tasks.enqueue(task.id)
        assert container.runtime.execute(task.id).task.status is TaskStatus.SUCCEEDED

    def test_naive_datetime_is_treated_as_utc(self, container: Container) -> None:
        agent, session = _setup(container)
        naive = datetime(2020, 1, 1, 12, 0, 0)
        task = _task(container, agent.id, session.id, "naive", not_before=naive)
        assert task.not_before is not None and task.not_before.tzinfo is not None
        container.tasks.enqueue(task.id)
        assert container.runtime.execute(task.id).task.status is TaskStatus.SUCCEEDED

    def test_not_before_must_be_a_timestamp(self, container: Container) -> None:
        agent, session = _setup(container)
        with pytest.raises(ValidationError):
            _task(container, agent.id, session.id, "t", not_before="2026-01-01T00:00:00Z")


class TestSchedulingValidation:
    def test_timeout_bounds(self, container: Container) -> None:
        agent, session = _setup(container)
        for bad in (0, -1, 86401, True, "5"):
            with pytest.raises(ValidationError):
                _task(container, agent.id, session.id, "t", timeout_seconds=bad)
        assert (
            _task(container, agent.id, session.id, "ok", timeout_seconds=5).timeout_seconds == 5.0
        )

    def test_max_attempts_bounds(self, container: Container) -> None:
        agent, session = _setup(container)
        for bad in (0, 11, True, 1.5, "2"):
            with pytest.raises(ValidationError):
                _task(container, agent.id, session.id, "t", max_attempts=bad)
        assert _task(container, agent.id, session.id, "ok", max_attempts=3).max_attempts == 3

    def test_dependency_count_is_bounded(self, container: Container) -> None:
        agent, session = _setup(container)
        deps = [_task(container, agent.id, session.id, f"d{i}").id for i in range(51)]
        with pytest.raises(ValidationError, match="at most"):
            _task(container, agent.id, session.id, "t", depends_on=deps)


class TestListing:
    def test_filters_by_status_and_limit(self, container: Container) -> None:
        agent, session = _setup(container)
        created = [_task(container, agent.id, session.id, f"t{i}") for i in range(3)]
        container.tasks.enqueue(created[0].id)
        queued = container.tasks.list(status=TaskStatus.QUEUED)
        assert [t.id for t in queued] == [created[0].id]
        assert len(container.tasks.list(limit=2)) == 2
        assert container.tasks.list(agent_id="agt_missing") == []


class TestQueue:
    def test_stats_count_every_status(self, container: Container) -> None:
        agent, session = _setup(container)
        done = _task(container, agent.id, session.id, "done")
        container.tasks.enqueue(done.id)
        container.runtime.execute(done.id)
        _task(container, agent.id, session.id, "waiting")
        stats = container.queue.stats()
        assert stats["counts"]["succeeded"] == 1
        assert stats["counts"]["created"] == 1
        assert stats["runnable"] == 0

    def test_scheduled_task_orders_after_ready_work_of_same_priority(
        self, clock_container: Container, manual_clock
    ) -> None:
        agent, session = _setup(clock_container)
        later = _task(
            clock_container,
            agent.id,
            session.id,
            "later",
            not_before=manual_clock.now() + timedelta(minutes=10),
        )
        now = _task(clock_container, agent.id, session.id, "now")
        clock_container.tasks.enqueue(later.id)
        clock_container.tasks.enqueue(now.id)
        assert [t.title for t in clock_container.queue.queued()] == ["now", "later"]
        assert [t.title for t in clock_container.queue.runnable()] == ["now"]
        manual_clock.advance(601)
        assert [t.title for t in clock_container.queue.runnable()] == ["now", "later"]
