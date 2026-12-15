"""Integration test: full state survives an application restart.

A real SQLite file is written by one container, the container is closed, and
a second container is built on the same file — the durable equivalent of
stopping and starting the service.
"""

from __future__ import annotations

from pathlib import Path

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.models import AgentStatus, ApprovalStatus, SessionStatus, TaskStatus


def _settings(tmp_path: Path) -> Settings:
    return Settings(db_path=str(tmp_path / "restart.db"), api_token="t", log_level="ERROR")


def test_full_agent_session_task_state_survives_restart(tmp_path: Path) -> None:
    settings = _settings(tmp_path)

    # --- process 1: do the whole vertical slice ---------------------------
    first = build_container(settings)
    agent = first.agents.register(
        RegisterAgentRequest(
            name="restart-agent",
            capabilities=("echo",),
            allowed_tools=frozenset({"echo", "mock.publish_report"}),
        )
    )
    session = first.sessions.create(agent_id=agent.id, title="restart session")
    first.sessions.activate(session.id)

    echo_task = first.tasks.create(
        agent_id=agent.id,
        session_id=session.id,
        title="echo task",
        input={"tool": "echo", "arguments": {"message": "durable"}},
    )
    first.tasks.enqueue(echo_task.id)
    report = first.runtime.execute(echo_task.id)
    assert report.task.status is TaskStatus.SUCCEEDED
    echo_history = first.tasks.history(echo_task.id).to_dict()

    approval_task = first.tasks.create(
        agent_id=agent.id,
        session_id=session.id,
        title="publish task",
        input={"tool": "mock.publish_report", "arguments": {"title": "T", "body": "B"}},
    )
    first.tasks.enqueue(approval_task.id)
    parked = first.runtime.execute(approval_task.id)
    assert parked.task.status is TaskStatus.WAITING_APPROVAL
    approval_id = parked.pending_approval_id
    assert approval_id is not None
    first.close()

    # --- process 2: fresh container on the same database -------------------
    second = build_container(settings)
    try:
        recovered_agent = second.agents.get(agent.id)
        assert recovered_agent.status is AgentStatus.READY
        assert recovered_agent.allowed_tools == frozenset({"echo", "mock.publish_report"})

        recovered_session = second.sessions.get(session.id)
        assert recovered_session.status is SessionStatus.ACTIVE
        assert recovered_session.title == "restart session"

        recovered_echo = second.tasks.get(echo_task.id)
        assert recovered_echo.status is TaskStatus.SUCCEEDED
        assert recovered_echo.result == {"steps_executed": 1, "outputs": [{"message": "durable"}]}
        assert second.tasks.history(echo_task.id).to_dict() == echo_history

        recovered_parked = second.tasks.get(approval_task.id)
        assert recovered_parked.status is TaskStatus.WAITING_APPROVAL
        recovered_approval = second.approvals.get(approval_id)
        assert recovered_approval.status is ApprovalStatus.PENDING

        # the approval can still be decided and the task resumed after restart
        second.approvals.decide(approval_id, approve=True, actor="operator")
        resumed = second.runtime.resume_after_approval(approval_task.id)
        assert resumed.task.status is TaskStatus.SUCCEEDED
        assert second.approvals.get(approval_id).status is ApprovalStatus.CONSUMED

        # events accumulated across both processes: task events by task id,
        # approval events by approval id (approvals are their own aggregate)
        task_event_types = {e["type"] for e in second.events.list(aggregate_id=approval_task.id)}
        assert {"task.created", "task.status_changed", "tool.executed"} <= task_event_types
        approval_event_types = {e["type"] for e in second.events.list(aggregate_id=approval_id)}
        assert {"approval.requested", "approval.decided"} <= approval_event_types
    finally:
        second.close()
