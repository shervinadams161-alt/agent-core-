"""Persisted statistics: domain metrics aggregated from the database at scrape time."""

from __future__ import annotations

from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.memory.permissions import MemoryActor
from agent_core.models import TaskStatus
from agent_core.observability.statistics import PersistedStatistics


@pytest.fixture()
def populated(container: Container) -> Container:
    agent = container.agents.register(
        RegisterAgentRequest(name="stats", allowed_tools=frozenset({"echo"}))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
    container.memories.remember(
        agent_id=agent.id, content="a fact", actor=MemoryActor.agent(agent.id)
    )

    def run(task_input: dict[str, Any], title: str) -> None:
        task = container.tasks.create(
            agent_id=agent.id, session_id=session.id, title=title, input=task_input
        )
        container.tasks.enqueue(task.id)
        container.runtime.execute(task.id)

    run({"tool": "echo", "arguments": {"message": "hello-from-echo"}}, "ok")
    run({"tool": "does.not.exist", "arguments": {}}, "missing tool")
    run({"tool": "time.now", "arguments": {}}, "not granted")
    run({"prompt": "hello model"}, "model task")
    queued = container.tasks.create(
        agent_id=agent.id,
        session_id=session.id,
        title="still queued",
        input={"tool": "echo", "arguments": {"message": "later"}},
    )
    container.tasks.enqueue(queued.id)
    return container


class TestSnapshot:
    def test_entities_are_zero_filled_by_status(self, populated: Container) -> None:
        entities = populated.statistics.snapshot()["entities"]
        assert entities["agents"] == {
            "registered": 0,
            "ready": 1,
            "busy": 0,
            "suspended": 0,
            "failed": 0,
            "archived": 0,
        }
        assert entities["sessions"]["active"] == 1
        assert entities["memories"]["active"] == 1
        assert entities["approvals"]["pending"] == 0
        assert entities["tasks"]["succeeded"] == 2
        assert entities["tasks"]["failed"] == 2
        assert entities["tasks"]["queued"] == 1

    def test_totals(self, populated: Container) -> None:
        totals = populated.statistics.snapshot()["totals"]
        assert totals["agents"] == 1
        assert totals["sessions"] == 1
        assert totals["tasks"] == 5
        assert totals["memories"] == 1
        assert totals["task_attempts"] == 4
        assert totals["tool_executions"] == 2
        assert totals["model_invocations"] == 1
        assert totals["events"] == populated.events.list(limit=5000).__len__()

    def test_task_rollup(self, populated: Container) -> None:
        tasks = populated.statistics.snapshot()["tasks"]
        assert tasks["total"] == 5
        assert tasks["terminal"] == 4
        assert tasks["active"] == 1
        assert tasks["by_status"] is not None

    def test_attempts_and_durations(self, populated: Container) -> None:
        attempts = populated.statistics.snapshot()["attempts"]
        assert attempts["by_status"] == {"succeeded": 2, "failed": 2}
        durations = attempts["durations_seconds"]
        assert durations["count"] == 4
        assert durations["sum"] >= 0
        assert durations["buckets"]["+Inf"] == 4
        # buckets are cumulative and non-decreasing
        counts = list(durations["buckets"].values())
        assert counts == sorted(counts)

    def test_tool_outcomes(self, populated: Container) -> None:
        tools = populated.statistics.snapshot()["tools"]
        assert tools["total"] == 2
        by_tool = {item["tool"]: item for item in tools["by_tool"]}
        assert by_tool["echo"]["ok"] == 1
        assert by_tool["echo"]["error"] == 0
        assert by_tool["time.now"]["denied"] == 1
        assert by_tool["time.now"]["ok"] == 0
        assert tools["errors_by_code"] == {"permission_denied": 1}
        assert by_tool["echo"]["durations_seconds"]["count"] == 1

    def test_model_usage(self, populated: Container) -> None:
        models = populated.statistics.snapshot()["models"]
        assert models["total"] == 1
        entry = models["by_provider_model"][0]
        assert entry["provider"] == "mock"
        assert entry["model"] == "mock-fast"
        assert entry["succeeded"] == 1 and entry["failed"] == 0
        assert entry["total_tokens"] == entry["input_tokens"] + entry["output_tokens"]
        assert entry["input_tokens"] > 0
        assert models["latency_seconds_by_provider"]["mock"]["count"] == 1

    def test_errors_by_source(self, populated: Container) -> None:
        errors = populated.statistics.snapshot()["errors"]
        assert errors["tasks"] == {"permission_denied": 1, "tool_not_found": 1}
        assert errors["tools"] == {"permission_denied": 1}
        assert errors["models"] == {}

    def test_events_by_type(self, populated: Container) -> None:
        events = populated.statistics.snapshot()["events"]
        assert events["by_type"]["agent.registered"] == 1
        assert events["by_type"]["tool.executed"] == 1
        assert events["by_type"]["tool.denied"] == 1
        assert events["total"] == sum(events["by_type"].values())

    def test_only_aggregates_leave_the_database(self, populated: Container) -> None:
        rendered = repr(populated.statistics.snapshot())
        for content in ("a fact", "hello model", "missing tool", "still queued", "hello-from-echo"):
            assert content not in rendered

    def test_an_empty_database_is_all_zeroes(self, container: Container) -> None:
        snapshot = container.statistics.snapshot()
        assert snapshot["totals"] == {
            name: 0
            for name in (
                "agents",
                "sessions",
                "tasks",
                "memories",
                "approvals",
                "messages",
                "task_attempts",
                "task_steps",
                "tool_executions",
                "model_invocations",
                "events",
            )
        }
        assert snapshot["tools"]["by_tool"] == []
        assert snapshot["models"]["by_provider_model"] == []
        assert snapshot["attempts"]["durations_seconds"]["count"] == 0
        assert snapshot["errors"] == {"tasks": {}, "tools": {}, "models": {}}

    def test_statistics_reflect_a_later_state(self, populated: Container) -> None:
        before = populated.statistics.snapshot()["tasks"]["by_status"]["queued"]
        assert before == 1
        populated.worker.run_once()
        after = populated.statistics.snapshot()["tasks"]["by_status"]
        assert after["queued"] == 0
        assert after["succeeded"] == 3
        assert populated.tasks.list(status=TaskStatus.SUCCEEDED)


class TestPrometheusSamples:
    def test_samples_cover_every_section(self, populated: Container) -> None:
        samples = populated.statistics.prometheus_samples()
        by_name: dict[str, list[Any]] = {}
        for sample in samples:
            by_name.setdefault(sample.name, []).append(sample)
        assert {s.labels["status"]: s.value for s in by_name["agent_core_agents"]}["ready"] == 1
        assert {s.labels["status"]: s.value for s in by_name["agent_core_tasks"]}["succeeded"] == 2
        assert {s.labels["status"]: s.value for s in by_name["agent_core_task_attempts_total"]} == {
            "succeeded": 2,
            "failed": 2,
        }
        tool_outcomes = {
            (s.labels["tool"], s.labels["outcome"]): s.value
            for s in by_name["agent_core_tool_executions_total"]
        }
        assert tool_outcomes[("echo", "ok")] == 1
        assert tool_outcomes[("echo", "error")] == 0
        assert tool_outcomes[("time.now", "denied")] == 1
        assert tool_outcomes[("time.now", "ok")] == 0
        errors = by_name["agent_core_errors_total"]
        assert {(s.labels["source"], s.labels["code"]): s.value for s in errors} == {
            ("tasks", "permission_denied"): 1,
            ("tasks", "tool_not_found"): 1,
            ("tools", "permission_denied"): 1,
        }
        tokens = by_name["agent_core_model_tokens_total"]
        assert {s.labels["kind"] for s in tokens} == {"input", "output"}
        assert {
            s.labels["status"]: s.value for s in by_name["agent_core_model_requests_total"]
        } == {
            "succeeded": 1,
            "failed": 0,
        }
        assert by_name["agent_core_model_request_duration_seconds_count"][0].value == 1

    def test_samples_can_be_rendered(self, populated: Container) -> None:
        text = populated.metrics.render_prometheus(populated.statistics.prometheus_samples())
        assert 'agent_core_agents{status="ready"} 1' in text
        assert "# TYPE agent_core_task_attempt_duration_seconds histogram" in text

    def test_samples_accept_a_precomputed_snapshot(self, populated: Container) -> None:
        snapshot = populated.statistics.snapshot()
        assert populated.statistics.prometheus_samples(snapshot) == (
            populated.statistics.prometheus_samples()
        )


class TestConstruction:
    def test_works_against_any_query_source(self, container: Container) -> None:
        statistics = PersistedStatistics(container.db)
        assert statistics.snapshot()["totals"]["agents"] == 0
