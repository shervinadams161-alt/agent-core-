"""Memory tools: grant-gated, scoped to the executing agent and session."""

from __future__ import annotations

from typing import Any

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.memory.permissions import MemoryActor
from agent_core.models import MemoryScope, MemoryStatus, TaskStatus
from agent_core.tools.base import ToolContext
from agent_core.tools.memory import MemoryRecallTool, MemoryRememberTool


def _setup(container: Container, *, allowed: tuple[str, ...] = (), name: str = "tool-agent"):
    agent = container.agents.register(
        RegisterAgentRequest(name=name, allowed_tools=frozenset(allowed))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
    return agent, session


def _run(container: Container, agent: Any, session: Any, steps: list[dict[str, Any]]):
    task = container.tasks.create(
        agent_id=agent.id, session_id=session.id, title="memory tools", input={"steps": steps}
    )
    container.tasks.enqueue(task.id)
    return container.runtime.execute(task.id)


class TestRegistration:
    def test_tools_are_registered_and_not_sensitive(self, container: Container) -> None:
        assert container.registry.has("memory.remember")
        assert container.registry.has("memory.recall")
        assert container.registry.spec("memory.remember").sensitive is False
        assert container.registry.spec("memory.recall").sensitive is False

    def test_default_registry_is_unchanged(self) -> None:
        from agent_core.tools.builtin import make_default_registry

        names = {spec.name for spec in make_default_registry().list_specs()}
        assert "memory.remember" not in names

    def test_tools_without_a_service_report_unavailable(self) -> None:
        context = ToolContext(task_id="tsk_x", agent_id="agt_x", session_id="ses_x")
        for tool, arguments in (
            (MemoryRememberTool(), {"content": "x"}),
            (MemoryRecallTool(), {"query": "x"}),
        ):
            result = tool.execute(arguments, context)
            assert result.ok is False
            assert result.error is not None and result.error["code"] == "memory_unavailable"


class TestGrantGate:
    def test_ungranted_memory_tools_are_denied(self, container: Container) -> None:
        agent, session = _setup(container)
        report = _run(
            container,
            agent,
            session,
            [{"tool": "memory.remember", "arguments": {"content": "should not be stored"}}],
        )
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "permission_denied"
        assert container.memories.count(agent.id) == 0

    def test_model_only_sees_memory_tools_it_was_granted(self, container: Container) -> None:
        granted, _ = _setup(container, allowed=("memory.recall",), name="granted")
        denied, _ = _setup(container, name="denied")
        assert container.model_runner is not None
        visible = {
            definition.name
            for definition in container.model_runner._available_tool_definitions(granted)
        }
        hidden = {
            definition.name
            for definition in container.model_runner._available_tool_definitions(denied)
        }
        assert "memory.recall" in visible and "memory.remember" not in visible
        assert "memory.recall" not in hidden


class TestRememberAndRecall:
    def test_remember_then_recall_in_one_task(self, container: Container) -> None:
        agent, session = _setup(container, allowed=("memory.remember", "memory.recall"))
        report = _run(
            container,
            agent,
            session,
            [
                {
                    "tool": "memory.remember",
                    "arguments": {
                        "content": "The deploy window is Tuesday 02:00 UTC",
                        "kind": "fact",
                        "key": "deploy.window",
                        "tags": ["ops"],
                        "importance": 0.9,
                    },
                },
                {"tool": "memory.recall", "arguments": {"query": "deploy window"}},
            ],
        )
        assert report.task.status is TaskStatus.SUCCEEDED
        stored, recalled = report.tool_executions
        assert stored["ok"] is True
        assert stored["output"]["created"] is True
        assert stored["output"]["scope"] == "agent"
        assert stored["output"]["key"] == "deploy.window"
        assert recalled["ok"] is True
        assert recalled["output"]["count"] == 1
        memory = recalled["output"]["memories"][0]
        assert memory["content"] == "The deploy window is Tuesday 02:00 UTC"
        assert memory["tags"] == ["ops"]
        assert memory["score"] > 0
        record = container.memories.get(
            stored["output"]["memory_id"], actor=MemoryActor.agent(agent.id)
        )
        assert record.source == "tool:memory.remember"
        assert record.scope is MemoryScope.AGENT and record.session_id is None

    def test_session_scope_is_limited_to_the_session(self, container: Container) -> None:
        agent, first = _setup(container, allowed=("memory.remember", "memory.recall"))
        second = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
        report = _run(
            container,
            agent,
            first,
            [
                {
                    "tool": "memory.remember",
                    "arguments": {"content": "session only", "scope": "session"},
                }
            ],
        )
        memory_id = report.tool_executions[0]["output"]["memory_id"]
        inside = _run(
            container,
            agent,
            first,
            [{"tool": "memory.recall", "arguments": {"query": "session only"}}],
        )
        outside = _run(
            container,
            agent,
            second,
            [{"tool": "memory.recall", "arguments": {"query": "session only"}}],
        )
        assert inside.tool_executions[0]["output"]["count"] == 1
        assert outside.tool_executions[0]["output"]["count"] == 0
        assert (
            container.memories.get(
                memory_id, actor=MemoryActor.agent(agent.id, session_id=first.id)
            ).scope
            is MemoryScope.SESSION
        )

    def test_shared_scope_is_not_available_to_agents(self, container: Container) -> None:
        agent, session = _setup(container, allowed=("memory.remember",))
        report = _run(
            container,
            agent,
            session,
            [{"tool": "memory.remember", "arguments": {"content": "x", "scope": "shared"}}],
        )
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "invalid_arguments"

    def test_keyed_writes_supersede_by_default(self, container: Container) -> None:
        agent, session = _setup(container, allowed=("memory.remember",))
        step = {"tool": "memory.remember", "arguments": {"content": "first", "key": "k"}}
        first = _run(container, agent, session, [step])
        second = _run(
            container,
            agent,
            session,
            [{"tool": "memory.remember", "arguments": {"content": "second", "key": "k"}}],
        )
        kept = _run(
            container,
            agent,
            session,
            [
                {
                    "tool": "memory.remember",
                    "arguments": {"content": "third", "key": "k", "on_conflict": "keep_existing"},
                }
            ],
        )
        assert first.tool_executions[0]["output"]["version"] == 1
        assert (
            second.tool_executions[0]["output"]["superseded_id"]
            == (first.tool_executions[0]["output"]["memory_id"])
        )
        assert second.tool_executions[0]["output"]["version"] == 2
        assert kept.tool_executions[0]["output"]["created"] is False
        assert kept.tool_executions[0]["output"]["version"] == 2
        assert container.memories.count(agent.id) == 1

    def test_recall_returns_shared_but_never_another_agents_records(
        self, container: Container
    ) -> None:
        agent, session = _setup(container, allowed=("memory.recall",))
        other, _ = _setup(container, name="other-agent")
        container.memories.remember(
            agent_id=other.id,
            content="private launch code",
            actor=MemoryActor.agent(other.id),
        )
        shared = container.memories.remember(
            agent_id=other.id,
            content="company holiday",
            actor=MemoryActor.operator(),
            scope="shared",
        )
        report = _run(
            container,
            agent,
            session,
            [{"tool": "memory.recall", "arguments": {"query": "launch code company holiday"}}],
        )
        found = report.tool_executions[0]["output"]["memories"]
        assert [item["id"] for item in found] == [shared.record.id]

    def test_recall_filters(self, container: Container) -> None:
        agent, session = _setup(container, allowed=("memory.remember", "memory.recall"))
        actor = MemoryActor.agent(agent.id, session_id=session.id)
        container.memories.remember(
            agent_id=agent.id, content="deploy note", actor=actor, kind="note", tags=("ops",)
        )
        container.memories.remember(agent_id=agent.id, content="deploy fact", actor=actor)
        report = _run(
            container,
            agent,
            session,
            [
                {
                    "tool": "memory.recall",
                    "arguments": {"query": "deploy", "kind": "note", "tags": ["ops"]},
                }
            ],
        )
        assert [item["kind"] for item in report.tool_executions[0]["output"]["memories"]] == [
            "note"
        ]

    def test_invalid_arguments_fail_the_step_with_a_structured_error(
        self, container: Container
    ) -> None:
        agent, session = _setup(container, allowed=("memory.remember",))
        report = _run(
            container,
            agent,
            session,
            # passes the tool schema (a bounded string) but not the memory rules
            [{"tool": "memory.remember", "arguments": {"content": "x", "key": "bad key"}}],
        )
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "validation_error"
        assert container.memories.count(agent.id) == 0

    def test_history_shows_the_memory_write(self, container: Container) -> None:
        agent, session = _setup(container, allowed=("memory.remember",))
        report = _run(
            container, agent, session, [{"tool": "memory.remember", "arguments": {"content": "x"}}]
        )
        history = container.tasks.history(report.task.id)
        assert history.tool_executions[0]["tool_name"] == "memory.remember"
        assert history.tool_executions[0]["ok"] is True
        assert container.memories.count(agent.id) == 1
        found = container.memories.search(actor=MemoryActor.agent(agent.id), limit=10)
        assert [item.record.status for item in found] == [MemoryStatus.ACTIVE]
