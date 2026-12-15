"""HTTP API tests for task orchestration: scheduling, queue, retries, worker, recovery."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import pytest

from agent_core.api.router import Request
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container
from agent_core.models import TaskStatus
from agent_core.tools.base import ToolContext, ToolError, ToolResult, ToolSpec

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
    request = Request(
        method=method,
        path=path,
        headers={k.lower(): v for k, v in (headers or {}).items()},
        body=json.dumps(body).encode() if body is not None else b"",
    )
    response = server.handle(request)
    return response.status, response.body


def _agent_and_session(server: ApiServer, allowed: list[str]) -> tuple[str, str]:
    _, body = _req(
        server, "POST", "/v1/agents", {"name": "orch-agent", "allowed_tools": allowed}, AUTH
    )
    agent_id = body["agent"]["id"]
    _, body = _req(server, "POST", "/v1/sessions", {"agent_id": agent_id}, AUTH)
    session_id = body["session"]["id"]
    _req(server, "POST", f"/v1/sessions/{session_id}/activate", {}, AUTH)
    return agent_id, session_id


def _create_task(
    server: ApiServer, agent_id: str, session_id: str, **extra: Any
) -> tuple[int, Any]:
    body: dict[str, Any] = {
        "agent_id": agent_id,
        "session_id": session_id,
        "title": "orchestration",
        "input": {"tool": "echo", "arguments": {"message": "hi"}},
    }
    body.update(extra)
    return _req(server, "POST", "/v1/tasks", body, AUTH)


class FlakyTool:
    def __init__(self) -> None:
        self.calls = 0
        self.spec = ToolSpec(
            name="flaky",
            description="fails once",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        self.calls += 1
        if self.calls == 1:
            raise ToolError("upstream_unavailable", "temporary outage", retryable=True)
        return ToolResult.success({"calls": self.calls})


class TestTaskSchedulingApi:
    def test_create_with_scheduling_fields(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(server, ["echo"])
        status, body = _create_task(
            server,
            agent_id,
            session_id,
            priority="high",
            timeout_seconds=30,
            max_attempts=3,
            not_before="2030-01-01T00:00:00Z",
        )
        assert status == 201
        task = body["task"]
        assert task["priority"] == "high"
        assert task["depends_on"] == []
        assert task["timeout_seconds"] == 30.0
        assert task["max_attempts"] == 3
        assert task["attempt"] == 0
        assert task["not_before"] == "2030-01-01T00:00:00Z"
        assert task["next_attempt_at"] is None

    def test_create_with_dependency(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(server, ["echo"])
        _, first = _create_task(server, agent_id, session_id)
        status, second = _create_task(
            server, agent_id, session_id, depends_on=[first["task"]["id"]]
        )
        assert status == 201
        assert second["task"]["depends_on"] == [first["task"]["id"]]

    def test_invalid_scheduling_fields_are_rejected(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(server, ["echo"])
        for extra in (
            {"priority": "whenever"},
            {"depends_on": ["tsk_missing"]},
            {"depends_on": "tsk_x"},
            {"timeout_seconds": "30"},
            {"timeout_seconds": 0},
            {"max_attempts": 99},
            {"not_before": "tomorrow"},
            {"not_before": 12345},
        ):
            status, body = _create_task(server, agent_id, session_id, **extra)
            assert status == 400, extra
            assert body["error"]["code"] == "validation_error"

    def test_list_filters_by_status_and_limit(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(server, ["echo"])
        for _ in range(3):
            _create_task(server, agent_id, session_id)
        status, body = _req(server, "GET", "/v1/tasks?status=created&limit=2", headers=AUTH)
        assert status == 200
        assert body["count"] == 2
        _, body = _req(server, "GET", "/v1/tasks?status=queued", headers=AUTH)
        assert body["count"] == 0
        status, body = _req(server, "GET", "/v1/tasks?status=nope", headers=AUTH)
        assert status == 400

    def test_execute_report_and_history_expose_orchestration_state(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(server, ["echo"])
        _, created = _create_task(server, agent_id, session_id)
        task_id = created["task"]["id"]
        status, body = _req(server, "POST", f"/v1/tasks/{task_id}/execute", {}, AUTH)
        assert status == 200
        assert body["completed"] is True
        assert body["attempt"] == 1
        assert [s["status"] for s in body["steps"]] == ["succeeded"]
        assert body["next_attempt_at"] is None

        status, history = _req(server, "GET", f"/v1/tasks/{task_id}/history", headers=AUTH)
        assert status == 200
        assert [a["status"] for a in history["attempts"]] == ["succeeded"]
        assert [s["tool"] for s in history["steps"]] == ["echo"]

        status, steps = _req(server, "GET", f"/v1/tasks/{task_id}/steps", headers=AUTH)
        assert status == 200 and steps["count"] == 1
        status, attempts = _req(server, "GET", f"/v1/tasks/{task_id}/attempts", headers=AUTH)
        assert status == 200 and attempts["count"] == 1

    def test_steps_endpoint_404s_for_unknown_task(self, server: ApiServer) -> None:
        status, _ = _req(server, "GET", "/v1/tasks/tsk_missing/steps", headers=AUTH)
        assert status == 404
        status, _ = _req(server, "GET", "/v1/tasks/tsk_missing/attempts", headers=AUTH)
        assert status == 404

    def test_retry_endpoint_releases_a_scheduled_retry(
        self, server: ApiServer, container: Container
    ) -> None:
        container.registry.register(FlakyTool())
        agent_id, session_id = _agent_and_session(server, ["flaky"])
        _, created = _create_task(
            server,
            agent_id,
            session_id,
            input={"tool": "flaky", "arguments": {}},
            max_attempts=2,
        )
        task_id = created["task"]["id"]
        status, body = _req(server, "POST", f"/v1/tasks/{task_id}/execute", {}, AUTH)
        assert status == 200
        assert body["task"]["status"] == "retry_scheduled"
        assert body["next_attempt_at"] is not None

        status, body = _req(server, "POST", f"/v1/tasks/{task_id}/retry", {}, AUTH)
        assert status == 200
        assert body["task"]["status"] == "queued"
        status, body = _req(server, "POST", f"/v1/tasks/{task_id}/execute", {}, AUTH)
        assert body["task"]["status"] == "succeeded"
        assert body["attempt"] == 2

    def test_retry_of_a_finished_task_is_a_conflict(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(server, ["echo"])
        _, created = _create_task(server, agent_id, session_id)
        task_id = created["task"]["id"]
        _req(server, "POST", f"/v1/tasks/{task_id}/execute", {}, AUTH)
        status, body = _req(server, "POST", f"/v1/tasks/{task_id}/retry", {}, AUTH)
        assert status == 409
        assert body["error"]["code"] == "conflict"

    def test_execution_with_unmet_dependency_is_a_conflict(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(server, ["echo"])
        _, first = _create_task(server, agent_id, session_id)
        _, second = _create_task(server, agent_id, session_id, depends_on=[first["task"]["id"]])
        status, body = _req(server, "POST", f"/v1/tasks/{second['task']['id']}/execute", {}, AUTH)
        assert status == 409
        assert body["error"]["code"] == "dependencies_unsatisfied"


class TestQueueApi:
    def test_queue_view_reports_runnable_and_blocked(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(server, ["echo"])
        _, first = _create_task(server, agent_id, session_id)
        _, second = _create_task(server, agent_id, session_id, depends_on=[first["task"]["id"]])
        _, later = _create_task(server, agent_id, session_id, not_before="2030-01-01T00:00:00Z")
        # enqueue through the service (the API executes directly by default)
        container = server.container
        for task in (first, second, later):
            container.tasks.enqueue(task["task"]["id"])
        status, body = _req(server, "GET", "/v1/queue", headers=AUTH)
        assert status == 200
        assert [t["id"] for t in body["runnable"]] == [first["task"]["id"]]
        reasons = {item["task_id"]: item["reason"] for item in body["blocked"]}
        assert reasons[second["task"]["id"]] == "dependencies_unsatisfied"
        assert reasons[later["task"]["id"]] == "scheduled_for_later"
        assert body["stats"]["counts"]["queued"] == 3
        assert body["stats"]["runnable"] == 1


class TestWorkerApi:
    def test_status_is_visible_with_the_bearer_token(self, server: ApiServer) -> None:
        status, body = _req(server, "GET", "/v1/worker", headers=AUTH)
        assert status == 200
        assert body["worker"]["running"] is False

    def test_start_and_stop_require_the_operator_key(self, server: ApiServer) -> None:
        status, body = _req(server, "POST", "/v1/worker/start", {}, AUTH)
        assert status == 401
        assert body["error"]["details"]["reason"] == "operator_key_required"
        status, _ = _req(server, "POST", "/v1/worker/stop", {}, AUTH)
        assert status == 401

    def test_operator_can_start_and_stop_the_worker(self, server: ApiServer) -> None:
        status, body = _req(server, "POST", "/v1/worker/start", {}, OPERATOR)
        assert status == 200
        assert body["worker"]["running"] is True
        status, body = _req(server, "POST", "/v1/worker/stop", {}, OPERATOR)
        assert status == 200
        assert body["worker"]["running"] is False


class TestRecoveryApi:
    def _orphan(self, server: ApiServer) -> str:
        agent_id, session_id = _agent_and_session(server, ["echo"])
        _, created = _create_task(server, agent_id, session_id)
        task_id = created["task"]["id"]
        container = server.container
        container.tasks.enqueue(task_id)
        container.tasks.claim_for_execution(task_id)
        container.tasks.begin_attempt(task_id)
        return task_id

    def test_recover_requires_the_operator_key(self, server: ApiServer) -> None:
        task_id = self._orphan(server)
        status, body = _req(server, "POST", "/v1/tasks/recover", {"confirm": True}, AUTH)
        assert status == 401
        assert body["error"]["details"]["reason"] == "operator_key_required"
        assert server.container.tasks.get(task_id).status is TaskStatus.RUNNING

    def test_recover_requires_explicit_confirmation(self, server: ApiServer) -> None:
        task_id = self._orphan(server)
        status, body = _req(server, "POST", "/v1/tasks/recover", {}, OPERATOR)
        assert status == 400
        assert body["error"]["details"]["field"] == "confirm"
        assert server.container.tasks.get(task_id).status is TaskStatus.RUNNING

    def test_recover_fails_an_orphaned_task_without_attempts_left(self, server: ApiServer) -> None:
        self._orphan(server)
        status, body = _req(server, "POST", "/v1/tasks/recover", {"confirm": True}, OPERATOR)
        assert status == 200
        assert body["count"] == 1
        assert body["recovered"][0]["status"] == "failed"
        assert body["recovered"][0]["error"]["code"] == "interrupted"

    def test_recover_schedules_a_retry_when_attempts_remain(self, server: ApiServer) -> None:
        agent_id, session_id = _agent_and_session(server, ["echo"])
        _, created = _create_task(server, agent_id, session_id, max_attempts=2)
        task_id = created["task"]["id"]
        container = server.container
        container.tasks.enqueue(task_id)
        container.tasks.claim_for_execution(task_id)
        container.tasks.begin_attempt(task_id)
        status, body = _req(server, "POST", "/v1/tasks/recover", {"confirm": True}, OPERATOR)
        assert status == 200
        assert body["recovered"][0]["status"] == "retry_scheduled"
        assert body["recovered"][0]["next_attempt_at"] is not None
