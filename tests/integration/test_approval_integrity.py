"""Integration tests: approval integrity across real persistence (SQLite).

These run the full runtime against a real database file and cover the
Phase 1.1 invariants:

* every sensitive tool invocation needs its **own** approval;
* a consumed approval never authorizes a second invocation and never blocks a
  new approval request;
* approvals are bound to the exact arguments they were requested with.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.server import create_server
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.models import ApprovalStatus, TaskStatus


def _settings(tmp_path: Path) -> Settings:
    return Settings(db_path=str(tmp_path / "approval_integrity.db"), log_level="ERROR")


class TestRepeatedSensitiveToolCalls:
    def test_two_calls_to_same_sensitive_tool_require_two_approvals(self, tmp_path: Path) -> None:
        """The full 7-step expected sequence from the Phase 1.1 requirement."""
        container = build_container(_settings(tmp_path))
        try:
            agent = container.agents.register(
                RegisterAgentRequest(
                    name="publisher",
                    allowed_tools=frozenset({"mock.publish_report"}),
                )
            )
            session = container.sessions.create(agent_id=agent.id, title="two publishes")
            container.sessions.activate(session.id)
            task = container.tasks.create(
                agent_id=agent.id,
                session_id=session.id,
                title="two sensitive calls with different arguments",
                input={
                    "steps": [
                        {
                            "tool": "mock.publish_report",
                            "arguments": {"title": "First", "body": "first body"},
                        },
                        {
                            "tool": "mock.publish_report",
                            "arguments": {"title": "Second", "body": "second body"},
                        },
                    ]
                },
            )
            container.tasks.enqueue(task.id)

            # 1. First call requests approval.
            parked1 = container.runtime.execute(task.id)
            assert parked1.task.status is TaskStatus.WAITING_APPROVAL
            assert parked1.completed is False
            approval1_id = parked1.pending_approval_id
            assert approval1_id is not None
            approval1 = container.approvals.get(approval1_id)
            assert approval1.status is ApprovalStatus.PENDING
            assert approval1.arguments == {"title": "First", "body": "first body"}
            assert container.tasks.history(task.id).tool_executions == []

            # 2. Operator approves the first call.
            container.approvals.decide(approval1_id, approve=True, actor="operator")

            # 3. First call executes exactly once; second call parks for a NEW approval.
            parked2 = container.runtime.resume_after_approval(task.id)
            assert parked2.task.status is TaskStatus.WAITING_APPROVAL
            assert parked2.completed is False
            approval2_id = parked2.pending_approval_id
            assert approval2_id is not None
            assert approval2_id != approval1_id
            executions = container.tasks.history(task.id).tool_executions
            assert len(executions) == 1
            assert executions[0]["ok"] is True
            assert executions[0]["arguments"] == {"title": "First", "body": "first body"}
            assert executions[0]["approval_id"] == approval1_id
            # The first approval was consumed and did not authorize the second call.
            assert container.approvals.get(approval1_id).status is ApprovalStatus.CONSUMED
            approval2 = container.approvals.get(approval2_id)
            assert approval2.status is ApprovalStatus.PENDING
            assert approval2.arguments == {"title": "Second", "body": "second body"}

            # 4-5. Second call requests a new approval; operator approves it.
            container.approvals.decide(approval2_id, approve=True, actor="operator")

            # 6. Second call executes exactly once.
            done = container.runtime.resume_after_approval(task.id)
            assert done.completed is True
            assert done.task.status is TaskStatus.SUCCEEDED

            # 7. Task succeeded; history contains both executions and both approvals.
            history = container.tasks.history(task.id)
            assert history.task.status is TaskStatus.SUCCEEDED
            assert history.task.tool_calls == 2
            assert [e["tool_name"] for e in history.tool_executions] == [
                "mock.publish_report",
                "mock.publish_report",
            ]
            assert [e["approval_id"] for e in history.tool_executions] == [
                approval1_id,
                approval2_id,
            ]
            assert [e["arguments"] for e in history.tool_executions] == [
                {"title": "First", "body": "first body"},
                {"title": "Second", "body": "second body"},
            ]
            assert [a["status"] for a in history.approvals] == ["consumed", "consumed"]
            assert [a["id"] for a in history.approvals] == [approval1_id, approval2_id]
            assert [a["arguments"] for a in history.approvals] == [
                {"title": "First", "body": "first body"},
                {"title": "Second", "body": "second body"},
            ]
            # Two approval requests, two approval decisions, two tool executions.
            approval_requested = container.events.list(
                aggregate_id=approval1_id, event_type="approval.requested"
            ) + container.events.list(aggregate_id=approval2_id, event_type="approval.requested")
            assert len(approval_requested) == 2
            tool_executed = container.events.list(aggregate_id=task.id, event_type="tool.executed")
            assert len(tool_executed) == 2
            assert container.agents.get(agent.id).status.value == "ready"
        finally:
            container.close()

    def test_two_calls_with_identical_arguments_still_need_two_approvals(
        self, tmp_path: Path
    ) -> None:
        """Same tool + same arguments: the consumed first approval must not be reused,
        and must not block a fresh approval request either."""
        container = build_container(_settings(tmp_path))
        try:
            agent = container.agents.register(
                RegisterAgentRequest(
                    name="same-args-publisher",
                    allowed_tools=frozenset({"mock.publish_report"}),
                )
            )
            session = container.sessions.create(agent_id=agent.id)
            container.sessions.activate(session.id)
            args = {"title": "Same", "body": "identical"}
            task = container.tasks.create(
                agent_id=agent.id,
                session_id=session.id,
                title="two identical sensitive calls",
                input={
                    "steps": [
                        {"tool": "mock.publish_report", "arguments": dict(args)},
                        {"tool": "mock.publish_report", "arguments": dict(args)},
                    ]
                },
            )
            container.tasks.enqueue(task.id)

            parked1 = container.runtime.execute(task.id)
            assert parked1.task.status is TaskStatus.WAITING_APPROVAL
            approval1_id = parked1.pending_approval_id
            assert approval1_id is not None
            container.approvals.decide(approval1_id, approve=True, actor="operator")

            # First executes; consumed approval does NOT fail the task — a new
            # approval request is created for the second identical call.
            parked2 = container.runtime.resume_after_approval(task.id)
            assert parked2.task.status is TaskStatus.WAITING_APPROVAL
            assert parked2.pending_approval_id is not None
            assert parked2.pending_approval_id != approval1_id
            assert container.approvals.get(approval1_id).status is ApprovalStatus.CONSUMED

            container.approvals.decide(parked2.pending_approval_id, approve=True, actor="operator")
            done = container.runtime.resume_after_approval(task.id)
            assert done.task.status is TaskStatus.SUCCEEDED
            executions = container.tasks.history(task.id).tool_executions
            assert len(executions) == 2
            assert [e["approval_id"] for e in executions] == [
                approval1_id,
                parked2.pending_approval_id,
            ]
        finally:
            container.close()

    def test_second_call_rejected_approval_fails_task_without_third_approval(
        self, tmp_path: Path
    ) -> None:
        container = build_container(_settings(tmp_path))
        try:
            agent = container.agents.register(
                RegisterAgentRequest(
                    name="reject-second",
                    allowed_tools=frozenset({"mock.publish_report"}),
                )
            )
            session = container.sessions.create(agent_id=agent.id)
            container.sessions.activate(session.id)
            task = container.tasks.create(
                agent_id=agent.id,
                session_id=session.id,
                title="reject the second",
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
            parked1 = container.runtime.execute(task.id)
            assert parked1.pending_approval_id is not None
            container.approvals.decide(parked1.pending_approval_id, approve=True, actor="operator")
            parked2 = container.runtime.resume_after_approval(task.id)
            assert parked2.pending_approval_id is not None
            container.approvals.decide(parked2.pending_approval_id, approve=False, actor="operator")
            failed = container.runtime.resume_after_approval(task.id)
            assert failed.task.status is TaskStatus.FAILED
            assert failed.task.error is not None
            assert failed.task.error["code"] == "permission_denied"
            # Only the first call executed; the rejected second did not.
            executions = container.tasks.history(task.id).tool_executions
            assert len(executions) == 2  # 1 ok + 1 denial record
            assert [e["ok"] for e in executions] == [True, False]
            assert executions[1]["error"]["code"] == "permission_denied"
        finally:
            container.close()

    def test_repeated_sensitive_tool_flow_over_real_http(self, tmp_path: Path) -> None:
        """The repeated-sensitive-tool flow, driven entirely through the HTTP API."""
        settings = _settings(tmp_path).with_overrides(
            api_token="test-token", operator_key="test-operator-key", api_port=0
        )
        container = build_container(settings)
        server = create_server(container)
        server.start_background()
        auth = {"Authorization": "Bearer test-token", "Content-Type": "application/json"}
        operator = {**auth, "X-Operator-Key": "test-operator-key"}
        try:
            host, port = server.address
            base = f"http://{host}:{port}"

            def call(
                method: str, path: str, payload: dict | None = None, headers: dict | None = None
            ) -> tuple[int, dict]:
                data = json.dumps(payload).encode() if payload is not None else None
                req = urllib.request.Request(
                    f"{base}{path}",
                    data=data,
                    method=method,
                    headers=headers if headers is not None else auth,
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode())
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read().decode())

            status, body = call(
                "POST",
                "/v1/agents",
                {
                    "name": "http-publisher-twice",
                    "allowed_tools": ["mock.publish_report"],
                },
            )
            assert status == 201
            agent_id = body["agent"]["id"]
            _, body = call("POST", "/v1/sessions", {"agent_id": agent_id})
            session_id = body["session"]["id"]
            status, body = call(
                "POST",
                "/v1/tasks",
                {
                    "agent_id": agent_id,
                    "session_id": session_id,
                    "title": "two publishes over http",
                    "input": {
                        "steps": [
                            {
                                "tool": "mock.publish_report",
                                "arguments": {"title": "H1", "body": "first"},
                            },
                            {
                                "tool": "mock.publish_report",
                                "arguments": {"title": "H2", "body": "second"},
                            },
                        ]
                    },
                },
            )
            assert status == 201
            task_id = body["task"]["id"]

            status, body = call("POST", f"/v1/tasks/{task_id}/execute", {})
            assert status == 200
            assert body["task"]["status"] == "waiting_approval"
            approval1 = body["pending_approval_id"]
            assert approval1 is not None

            status, _ = call(
                "POST", f"/v1/approvals/{approval1}/decision", {"approve": True}, operator
            )
            assert status == 200
            status, body = call("POST", f"/v1/tasks/{task_id}/resume", {})
            assert status == 200
            assert body["task"]["status"] == "waiting_approval"
            approval2 = body["pending_approval_id"]
            assert approval2 is not None and approval2 != approval1

            status, _ = call(
                "POST", f"/v1/approvals/{approval2}/decision", {"approve": True}, operator
            )
            assert status == 200
            status, body = call("POST", f"/v1/tasks/{task_id}/resume", {})
            assert status == 200
            assert body["task"]["status"] == "succeeded"
            assert body["task"]["tool_calls"] == 2

            status, body = call("GET", f"/v1/tasks/{task_id}/history")
            assert status == 200
            assert [e["approval_id"] for e in body["tool_executions"]] == [
                approval1,
                approval2,
            ]
            assert [a["status"] for a in body["approvals"]] == ["consumed", "consumed"]
        finally:
            server.shutdown()
            container.close()
