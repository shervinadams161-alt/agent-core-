"""Agent lifecycle: initialization, shutdown, health and the lifecycle stream."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_core.agents.lifecycle import SHUTDOWN_MODES
from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.router import Request
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container
from agent_core.errors import (
    InvalidTransitionError,
    NotFoundError,
    ToolDisabledError,
    ToolNotRegisteredError,
    ValidationError,
)
from agent_core.events.contracts import agent_lifecycle_phase
from agent_core.memory.permissions import MemoryActor
from agent_core.models import AgentStatus, ApprovalStatus, TaskStatus

AUTH = {"authorization": "Bearer test-token"}
OPERATOR = {"authorization": "Bearer test-token", "x-operator-key": "test-operator-key"}


@pytest.fixture()
def server(container: Container):
    s = create_server(container)
    try:
        yield s
    finally:
        s.close()


def _req(
    server: ApiServer,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    response = server.handle(
        Request(
            method=method,
            path=path,
            headers={k.lower(): v for k, v in (headers or {}).items()},
            body=json.dumps(body).encode() if body is not None else b"",
        )
    )
    return response.status, response.body


def _agent(container: Container, name: str = "lifecycle", **kwargs):
    return container.agents.register(RegisterAgentRequest(name=name, **kwargs))


def _task(
    container: Container,
    agent_id: str,
    *,
    title: str = "task",
    tool: str = "echo",
    **kwargs: Any,
):
    session = container.sessions.activate(container.sessions.create(agent_id=agent_id).id)
    return container.tasks.create(
        agent_id=agent_id,
        session_id=session.id,
        title=title,
        input={"tool": tool, "arguments": {"message": "x"}},
        **kwargs,
    )


def _lifecycle_types(container: Container, agent_id: str) -> list[str]:
    return [
        event["type"]
        for event in container.events.list(aggregate_id=agent_id, limit=1000)
        if agent_lifecycle_phase(event["type"]) is not None
    ]


class TestInitialize:
    def test_registered_agent_becomes_ready(self, container: Container) -> None:
        agent = _agent(container, activate=False, allowed_tools=frozenset({"echo"}))
        assert agent.status is AgentStatus.REGISTERED
        result = container.agent_lifecycle.initialize(agent.id)
        assert result.initialized is True
        assert result.agent.status is AgentStatus.READY
        assert [check["name"] for check in result.checks] == [
            "tool_grants",
            "tool_budget",
            "model_preference",
        ]
        assert all(check["status"] == "ok" for check in result.checks)
        assert _lifecycle_types(container, agent.id) == [
            "agent.registered",
            "agent.initialized",
            "agent.ready",
        ]

    def test_result_serialises(self, container: Container) -> None:
        agent = _agent(container, activate=False)
        body = container.agent_lifecycle.initialize(agent.id).to_dict()
        assert body["initialized"] is True
        assert body["agent"]["status"] == "ready"
        assert isinstance(body["checks"], list)

    def test_only_a_registered_agent_can_be_initialized(self, container: Container) -> None:
        agent = _agent(container)  # already ready
        with pytest.raises(InvalidTransitionError) as excinfo:
            container.agent_lifecycle.initialize(agent.id)
        assert excinfo.value.details["from"] == "ready"
        assert excinfo.value.details["to"] == "ready"
        assert "suspended" in excinfo.value.details["allowed"]

    def test_unknown_agent(self, container: Container) -> None:
        with pytest.raises(NotFoundError):
            container.agent_lifecycle.initialize("agt_missing")

    def test_a_disabled_tool_blocks_initialization(self, container: Container) -> None:
        agent = _agent(container, activate=False, allowed_tools=frozenset({"echo"}))
        container.tool_governance.set_enabled("echo", enabled=False, actor="test")
        with pytest.raises(ToolDisabledError) as excinfo:
            container.agent_lifecycle.initialize(agent.id)
        assert excinfo.value.details["tools"] == ["echo"]
        assert container.agents.get(agent.id).status is AgentStatus.REGISTERED
        assert "agent.initialized" not in _lifecycle_types(container, agent.id)

    def test_an_unknown_tool_blocks_initialization(self, container: Container) -> None:
        agent = _agent(container, activate=False)
        container.uow.agents.update_config(
            container.agents.get(agent.id).__class__(
                **{
                    **{
                        field: getattr(container.agents.get(agent.id), field)
                        for field in (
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
                        )
                    },
                    "allowed_tools": frozenset({"ghost"}),
                }
            )
        )
        with pytest.raises(ToolNotRegisteredError):
            container.agent_lifecycle.initialize(agent.id)

    def test_no_tools_is_default_deny_and_ready(self, container: Container) -> None:
        agent = _agent(container, activate=False)
        result = container.agent_lifecycle.initialize(agent.id)
        assert result.agent.status is AgentStatus.READY
        assert "default-deny" in result.checks[0]["detail"]

    def test_an_unregistered_preferred_provider_is_a_warning_not_a_failure(
        self, container: Container
    ) -> None:
        agent = _agent(container, activate=False, preferred_provider="ghost", preferred_model="m")
        result = container.agent_lifecycle.initialize(agent.id)
        assert result.agent.status is AgentStatus.READY
        assert result.checks[-1]["status"] == "warning"


class TestShutdown:
    def test_suspend_cancels_every_non_terminal_task(self, container: Container) -> None:
        agent = _agent(container, allowed_tools=frozenset({"echo"}))
        created = _task(container, agent.id, title="created")
        queued = _task(container, agent.id, title="queued")
        container.tasks.enqueue(queued.id)
        # one task at a time per agent: finish and park the others before the
        # task that stays ``running``
        done = _task(container, agent.id, title="done")
        container.tasks.enqueue(done.id)
        container.runtime.execute(done.id)
        retry = _task(container, agent.id, title="retry", max_attempts=3)
        container.tasks.enqueue(retry.id)
        container.tasks.claim_for_execution(retry.id)
        container.tasks.begin_attempt(retry.id)
        container.tasks.schedule_retry(
            retry.id, error={"code": "upstream_unavailable"}, reason="flaky", delay_seconds=60
        )
        running = _task(container, agent.id, title="running")
        container.tasks.enqueue(running.id)
        container.tasks.claim_for_execution(running.id)
        waiting = _task(container, agent.id, title="waiting")
        container.tasks.enqueue(waiting.id)
        container.tasks.transition(waiting.id, TaskStatus.WAITING_APPROVAL, reason="needs review")
        approval = container.approvals.request(
            agent_id=agent.id,
            session_id=waiting.session_id,
            task_id=waiting.id,
            tool_name="echo",
            arguments={},
            reason="needs review",
        )

        result = container.agent_lifecycle.shutdown(agent.id, reason="maintenance")
        assert result.already_shut_down is False
        assert result.mode == "suspend"
        assert result.agent.status is AgentStatus.SUSPENDED
        assert set(result.cancelled_task_ids) == {
            created.id,
            queued.id,
            running.id,
            waiting.id,
            retry.id,
        }
        assert result.running_task_ids == (running.id,)
        assert result.to_dict()["cancelled_count"] == 5
        assert "not preempted" in result.to_dict()["note"]

        for task_id in result.cancelled_task_ids:
            assert container.tasks.get(task_id).status is TaskStatus.CANCELLED
        assert container.tasks.get(done.id).status is TaskStatus.SUCCEEDED
        assert container.approvals.get(approval.id).status is ApprovalStatus.CANCELLED

        types = _lifecycle_types(container, agent.id)
        assert types[-3:] == [
            "agent.shutdown_requested",
            "agent.suspended",
            "agent.shutdown_completed",
        ]

    def test_archive(self, container: Container) -> None:
        agent = _agent(container)
        result = container.agent_lifecycle.shutdown(agent.id, mode="archive")
        assert result.agent.status is AgentStatus.ARCHIVED
        assert _lifecycle_types(container, agent.id)[-2:] == [
            "agent.archived",
            "agent.shutdown_completed",
        ]

    def test_is_idempotent(self, container: Container) -> None:
        agent = _agent(container)
        first = container.agent_lifecycle.shutdown(agent.id)
        before = len(container.events.list(aggregate_id=agent.id, limit=1000))
        second = container.agent_lifecycle.shutdown(agent.id)
        assert second.already_shut_down is True
        assert second.agent.status is AgentStatus.SUSPENDED
        assert second.cancelled_task_ids == ()
        assert len(container.events.list(aggregate_id=agent.id, limit=1000)) == before
        assert first.already_shut_down is False

    def test_suspending_an_archived_or_failed_agent_is_a_no_op(self, container: Container) -> None:
        archived = _agent(container, "archived")
        container.agent_lifecycle.shutdown(archived.id, mode="archive")
        failed = _agent(container, "failed")
        container.agents.transition(failed.id, AgentStatus.FAILED, reason="broken")
        for agent, expected in (
            (archived, AgentStatus.ARCHIVED),
            (failed, AgentStatus.FAILED),
        ):
            result = container.agent_lifecycle.shutdown(agent.id)
            assert result.already_shut_down is True
            assert result.agent.status is expected

    def test_archiving_a_suspended_agent_is_a_real_transition(self, container: Container) -> None:
        agent = _agent(container)
        container.agent_lifecycle.shutdown(agent.id)
        result = container.agent_lifecycle.shutdown(agent.id, mode="archive")
        assert result.already_shut_down is False
        assert result.agent.status is AgentStatus.ARCHIVED

    def test_archiving_a_failed_agent_goes_straight_to_archived(self, container: Container) -> None:
        agent = _agent(container)
        container.agents.transition(agent.id, AgentStatus.FAILED, reason="broken")
        result = container.agent_lifecycle.shutdown(agent.id, mode="archive")
        assert result.agent.status is AgentStatus.ARCHIVED
        assert "agent.suspended" not in _lifecycle_types(container, agent.id)

    def test_a_registered_agent_can_be_shut_down(self, container: Container) -> None:
        agent = _agent(container, activate=False)
        assert container.agent_lifecycle.shutdown(agent.id).agent.status is AgentStatus.SUSPENDED

    def test_invalid_mode(self, container: Container) -> None:
        agent = _agent(container)
        with pytest.raises(ValidationError) as excinfo:
            container.agent_lifecycle.shutdown(agent.id, mode="explode")
        assert excinfo.value.details == {"field": "mode", "allowed": list(SHUTDOWN_MODES)}

    def test_a_task_that_became_terminal_meanwhile_is_left_alone(
        self, container: Container, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        agent = _agent(container)
        task = _task(container, agent.id)
        container.tasks.enqueue(task.id)
        original = container.tasks.cancel

        def racing_cancel(task_id: str, **kwargs: Any):
            container.tasks.transition(task_id, TaskStatus.RUNNING, reason="claimed elsewhere")
            container.tasks.transition(task_id, TaskStatus.SUCCEEDED, reason="finished elsewhere")
            return original(task_id, **kwargs)

        monkeypatch.setattr(container.tasks, "cancel", racing_cancel)
        result = container.agent_lifecycle.shutdown(agent.id)
        assert result.cancelled_task_ids == ()
        assert container.tasks.get(task.id).status is TaskStatus.SUCCEEDED
        assert result.agent.status is AgentStatus.SUSPENDED


class TestHealth:
    def test_ready_agent_with_nothing_to_do_is_ok(self, container: Container) -> None:
        agent = _agent(container, allowed_tools=frozenset({"echo"}))
        health = container.agent_lifecycle.health(agent.id)
        assert health["health"] == "ok"
        assert health["reasons"] == []
        assert health["status"] == "ready"
        assert health["tasks"]["total"] == 0
        assert health["tasks"]["stuck"] == []
        assert health["tools"] == {"granted": ["echo"], "enabled": ["echo"], "disabled": []}
        assert health["pending_approvals"] == 0
        assert health["last_activity_at"]

    def test_counts_tasks_sessions_memories_and_approvals(self, container: Container) -> None:
        agent = _agent(container, allowed_tools=frozenset({"echo"}))
        done = _task(container, agent.id, title="done")
        container.tasks.enqueue(done.id)
        container.runtime.execute(done.id)
        failed = _task(container, agent.id, title="failed", tool="does.not.exist")
        container.tasks.enqueue(failed.id)
        container.runtime.execute(failed.id)
        queued = _task(container, agent.id, title="queued")
        container.tasks.enqueue(queued.id)
        container.approvals.request(
            agent_id=agent.id,
            session_id=queued.session_id,
            task_id=queued.id,
            tool_name="echo",
            arguments={},
            reason="review",
        )
        container.memories.remember(
            agent_id=agent.id, content="a fact", actor=MemoryActor.agent(agent.id)
        )
        health = container.agent_lifecycle.health(agent.id)
        assert health["tasks"]["by_status"]["succeeded"] == 1
        assert health["tasks"]["by_status"]["failed"] == 1
        assert health["tasks"]["by_status"]["queued"] == 1
        assert health["tasks"]["total"] == 3
        assert health["tasks"]["active"] == 1
        assert health["tasks"]["recent_failures"][0]["task_id"] == failed.id
        assert health["tasks"]["recent_failures"][0]["error_code"]
        assert health["sessions"]["total"] == 3
        assert health["sessions"]["open"] == 3
        assert health["memories"]["active"] == 1
        assert health["pending_approvals"] == 1

    def test_inactive_states(self, container: Container) -> None:
        for name, status in (
            ("registered", AgentStatus.REGISTERED),
            ("suspended", AgentStatus.SUSPENDED),
            ("archived", AgentStatus.ARCHIVED),
        ):
            agent = _agent(container, name, activate=status is not AgentStatus.REGISTERED)
            if status in (AgentStatus.SUSPENDED, AgentStatus.ARCHIVED):
                container.agents.transition(agent.id, status, reason="test")
            health = container.agent_lifecycle.health(agent.id)
            assert health["health"] == "inactive", name
            assert health["status"] == status.value

    def test_a_failed_agent_is_degraded(self, container: Container) -> None:
        agent = _agent(container)
        container.agents.transition(agent.id, AgentStatus.FAILED, reason="broken")
        health = container.agent_lifecycle.health(agent.id)
        assert health["health"] == "degraded"
        assert health["reasons"] == ["agent_failed"]

    def test_a_stuck_task_degrades_the_agent(
        self, clock_container: Container, manual_clock
    ) -> None:
        agent = _agent(clock_container)
        task = _task(clock_container, agent.id)
        clock_container.tasks.enqueue(task.id)
        clock_container.tasks.claim_for_execution(task.id)
        assert clock_container.agent_lifecycle.health(agent.id)["health"] == "ok"
        manual_clock.advance(120)
        health = clock_container.agent_lifecycle.health(agent.id, stuck_after_seconds=60)
        assert health["health"] == "degraded"
        assert health["reasons"] == ["stuck_tasks:1"]
        assert health["tasks"]["stuck"][0]["task_id"] == task.id
        assert health["tasks"]["stuck"][0]["idle_seconds"] == pytest.approx(120, abs=1)
        assert health["tasks"]["stuck_after_seconds"] == 60

    def test_threshold_must_be_positive(self, container: Container) -> None:
        agent = _agent(container)
        with pytest.raises(ValidationError):
            container.agent_lifecycle.health(agent.id, stuck_after_seconds=0)

    def test_disabled_tools_are_reported(self, container: Container) -> None:
        agent = _agent(container, allowed_tools=frozenset({"echo", "time.now"}))
        container.tool_governance.set_enabled("echo", enabled=False, actor="test")
        health = container.agent_lifecycle.health(agent.id)
        assert health["tools"]["disabled"] == ["echo"]
        assert health["tools"]["enabled"] == ["time.now"]

    def test_unknown_agent(self, container: Container) -> None:
        with pytest.raises(NotFoundError):
            container.agent_lifecycle.health("agt_missing")


class TestLifecycleStream:
    def test_phases_in_order(self, container: Container) -> None:
        agent = _agent(container, activate=False)
        container.agent_lifecycle.initialize(agent.id)
        container.agent_lifecycle.shutdown(agent.id, mode="archive")
        items, has_more = container.agent_lifecycle.lifecycle(agent.id)
        assert has_more is False
        assert [item["event"] for item in items] == [
            "created",
            "initialized",
            "ready",
            "shutdown_requested",
            "suspended",
            "archived",
            "shutdown_completed",
        ]
        assert items[2]["from"] == "registered" and items[2]["to"] == "ready"
        assert items[2]["actor"] == "operator"
        assert all(item["at"] for item in items)

    def test_degraded_events_appear(self, container: Container) -> None:
        agent = _agent(container, allowed_tools=frozenset({"echo"}))
        task = _task(container, agent.id, tool="does.not.exist")
        container.tasks.enqueue(task.id)
        container.runtime.execute(task.id)
        items, _ = container.agent_lifecycle.lifecycle(agent.id)
        degraded = [item for item in items if item["event"] == "degraded"]
        assert len(degraded) == 1
        assert degraded[0]["task_id"] == task.id
        assert degraded[0]["error_code"]

    def test_paging(self, container: Container) -> None:
        agent = _agent(container, activate=False)
        container.agent_lifecycle.initialize(agent.id)
        first, has_more = container.agent_lifecycle.lifecycle(agent.id, limit=2)
        assert len(first) == 2 and has_more is True
        second, has_more = container.agent_lifecycle.lifecycle(agent.id, limit=2, offset=2)
        assert len(second) == 1 and has_more is False
        assert [item["id"] for item in first + second] == sorted(
            item["id"] for item in first + second
        )

    def test_only_lifecycle_events_are_returned(self, container: Container) -> None:
        agent = _agent(container)
        _task(container, agent.id)
        items, _ = container.agent_lifecycle.lifecycle(agent.id)
        assert {item["type"] for item in items} <= {
            "agent.registered",
            "agent.initialized",
            "agent.ready",
            "agent.degraded",
            "agent.failed",
            "agent.shutdown_requested",
            "agent.shutdown_completed",
            "agent.suspended",
            "agent.archived",
        }
        assert "agent.status_changed" not in {item["type"] for item in items}


class TestLifecycleApi:
    def test_initialize(self, server: ApiServer, container: Container) -> None:
        agent = _agent(container, activate=False)
        status, body = _req(server, "POST", f"/v1/agents/{agent.id}/initialize", {}, AUTH)
        assert status == 200
        assert body["initialized"] is True
        assert body["agent"]["status"] == "ready"

    def test_initialize_conflict(self, server: ApiServer, container: Container) -> None:
        agent = _agent(container)
        status, body = _req(server, "POST", f"/v1/agents/{agent.id}/initialize", {}, AUTH)
        assert status == 409
        assert body["error"]["code"] == "invalid_transition"

    def test_initialize_unknown_agent(self, server: ApiServer) -> None:
        status, _ = _req(server, "POST", "/v1/agents/agt_missing/initialize", {}, AUTH)
        assert status == 404

    def test_shutdown_requires_the_operator_key(
        self, server: ApiServer, container: Container
    ) -> None:
        agent = _agent(container)
        status, body = _req(server, "POST", f"/v1/agents/{agent.id}/shutdown", {}, AUTH)
        assert status == 401
        assert body["error"]["details"]["reason"] == "operator_key_required"
        assert container.agents.get(agent.id).status is AgentStatus.READY

    def test_shutdown(self, server: ApiServer, container: Container) -> None:
        agent = _agent(container)
        task = _task(container, agent.id)
        container.tasks.enqueue(task.id)
        status, body = _req(
            server, "POST", f"/v1/agents/{agent.id}/shutdown", {"reason": "bye"}, OPERATOR
        )
        assert status == 200
        assert body["agent"]["status"] == "suspended"
        assert body["cancelled_tasks"] == [task.id]
        assert body["already_shut_down"] is False
        status, body = _req(server, "POST", f"/v1/agents/{agent.id}/shutdown", {}, OPERATOR)
        assert status == 200 and body["already_shut_down"] is True

    def test_shutdown_archive_and_validation(self, server: ApiServer, container: Container) -> None:
        agent = _agent(container)
        status, body = _req(
            server, "POST", f"/v1/agents/{agent.id}/shutdown", {"mode": "explode"}, OPERATOR
        )
        assert status == 400 and body["error"]["details"]["field"] == "mode"
        status, body = _req(
            server, "POST", f"/v1/agents/{agent.id}/shutdown", {"mode": "archive"}, OPERATOR
        )
        assert status == 200 and body["agent"]["status"] == "archived"

    def test_health(self, server: ApiServer, container: Container) -> None:
        agent = _agent(container)
        status, body = _req(server, "GET", f"/v1/agents/{agent.id}/health", headers=AUTH)
        assert status == 200
        assert body["health"] == "ok"
        status, body = _req(
            server, "GET", f"/v1/agents/{agent.id}/health?stuck_after_seconds=soon", headers=AUTH
        )
        assert status == 400
        status, _ = _req(server, "GET", "/v1/agents/agt_missing/health", headers=AUTH)
        assert status == 404

    def test_lifecycle_is_paged(self, server: ApiServer, container: Container) -> None:
        agent = _agent(container, activate=False)
        container.agent_lifecycle.initialize(agent.id)
        status, body = _req(server, "GET", f"/v1/agents/{agent.id}/lifecycle?limit=2", headers=AUTH)
        assert status == 200
        assert body["count"] == 2 and body["has_more"] is True
        assert [event["event"] for event in body["events"]] == ["created", "initialized"]
        status, body = _req(
            server, "GET", f"/v1/agents/{agent.id}/lifecycle?limit=2&offset=2", headers=AUTH
        )
        assert [event["event"] for event in body["events"]] == ["ready"]
        assert body["has_more"] is False
