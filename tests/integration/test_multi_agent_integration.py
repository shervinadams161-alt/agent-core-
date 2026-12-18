"""Integration: multi-agent coordination over the real container.

Uses real AgentService, TaskService, SequentialRuntime, EventBus, and the API
router.  No providers or network access are involved; the only test doubles are
thin wrappers around the real runtime that inject a worker-side failure.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.router import Request
from agent_core.api.server import create_server
from agent_core.bootstrap import Container
from agent_core.models import TaskStatus
from agent_core.multi_agent import DelegatedStep

AUTH = {"authorization": "Bearer test-token", "x-operator-key": "test-operator-key"}


def _register_echo_workers(container: Container, *names: str) -> dict[str, str]:
    ids: dict[str, str] = {}
    for name in names:
        agent = container.agents.register(RegisterAgentRequest(name=name, allowed_tools=("echo",)))
        ids[name] = agent.id
    container.supervisor.registry.sync_from_agent_service(container.agents)
    return ids


def _echo_step(step_id: str, message: str, **extra: Any) -> DelegatedStep:
    return DelegatedStep(
        step_id=step_id,
        required_capability="echo",
        payload={"tool": "echo", "arguments": {"message": message}},
        **extra,
    )


class _FailFirstExecutionAfterRun:
    """Wraps the real runtime: the first task really runs, then reports FAILED.

    This models a worker that performed its side effect and then failed to
    report success.  Any failover would re-run the step on another agent.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.executed_agents: list[str] = []

    def execute(self, task_id: str) -> Any:
        report = self._inner.execute(task_id)
        self.executed_agents.append(report.task.agent_id)
        if len(self.executed_agents) == 1:
            failed = dataclasses.replace(report.task, status=TaskStatus.FAILED)
            return dataclasses.replace(report, task=failed)
        return report


def test_runtime_coordination_runs_canonical_tasks_for_fan_out(container: Container) -> None:
    _register_echo_workers(container, "fan-a", "fan-b")
    report = container.supervisor.coordinate_runtime(
        [_echo_step("p", "one"), _echo_step("q", "two")],
        agent_service=container.agents,
        session_service=container.sessions,
        task_service=container.tasks,
        runtime=container.runtime,
        deadline_seconds=30,
    )
    assert report.succeeded is True
    assert report.coordination_id.startswith("coord_")
    for step_id in ("p", "q"):
        result = report.results[step_id]
        assert result.state is not None and result.state.value == "succeeded"
        assert result.verified is True
        assert result.side_effects_possible is True


def test_failed_runtime_task_is_never_re_executed_on_backup(container: Container) -> None:
    """Regression: a task that already ran and failed must not fail over and run again."""
    _register_echo_workers(container, "dup-a", "dup-b")
    wrapper = _FailFirstExecutionAfterRun(container.runtime)
    report = container.supervisor.coordinate_runtime(
        [_echo_step("only", "side-effect")],
        agent_service=container.agents,
        session_service=container.sessions,
        task_service=container.tasks,
        runtime=wrapper,
        deadline_seconds=30,
    )
    assert len(wrapper.executed_agents) == 1  # no second execution on the backup
    result = report.results["only"]
    assert result.succeeded is False
    assert result.error_code == "worker_terminal"
    assert result.side_effects_possible is True
    assert result.attempts == 1
    assert len(result.attempted_agents) == 1


def test_unauthorized_tool_is_refused_before_execution_and_backup_runs(
    container: Container,
) -> None:
    """A worker whose grant was revoked is refused pre-execution; the backup runs once."""
    ids = _register_echo_workers(container, "auth-a", "auth-b")
    # Revoke echo from one worker; the next sync must drop it from the registry.
    container.agents.update_permissions(ids["auth-a"], allowed_tools=frozenset())
    report = container.supervisor.coordinate_runtime(
        [_echo_step("tool", "hello")],
        agent_service=container.agents,
        session_service=container.sessions,
        task_service=container.tasks,
        runtime=container.runtime,
        deadline_seconds=30,
    )
    result = report.results["tool"]
    assert result.succeeded is True
    assert result.agent_id == ids["auth-b"]
    # The revoked grant is reflected by the sync, so the refused worker is never chosen.
    assert ids["auth-a"] not in result.attempted_agents
    assert result.attempted_agents == (ids["auth-b"],)


# ----------------------------------------------------------------- HTTP API


def _call(
    server: Any, method: str, path: str, body: dict[str, Any] | None = None, auth: bool = True
) -> tuple[int, Any]:
    headers = dict(AUTH) if auth else {}
    request = Request(
        method=method,
        path=path,
        headers={k.lower(): v for k, v in headers.items()},
        body=json.dumps(body).encode() if body is not None else b"",
    )
    response = server.handle(request)
    return response.status, response.body


def test_api_coordinate_happy_path_and_roster(container: Container) -> None:
    ids = _register_echo_workers(container, "api-a")
    server = create_server(container)
    try:
        status, body = _call(
            server,
            "POST",
            "/v1/supervisor/coordinate",
            {
                "steps": [
                    {
                        "step_id": "s1",
                        "required_capability": "echo",
                        "payload": {"tool": "echo", "arguments": {"message": "hi"}},
                        "idempotent": False,
                    }
                ],
                "deadline_seconds": 30,
            },
        )
        assert status == 200, body
        assert body["succeeded"] is True
        assert body["coordination_id"].startswith("coord_")
        assert body["results"]["s1"]["state"] == "succeeded"

        status, roster = _call(server, "GET", "/v1/supervisor/roster")
        assert status == 200
        assert ids["api-a"] in {row["agent_id"] for row in roster["agents"]}
    finally:
        server.close()


def test_api_validation_and_authorization(container: Container) -> None:
    _register_echo_workers(container, "api-v")
    server = create_server(container)
    try:
        status, _ = _call(
            server,
            "POST",
            "/v1/supervisor/coordinate",
            {"steps": [{"required_capability": "echo"}]},
            auth=False,
        )
        assert status in (401, 403)

        status, body = _call(server, "POST", "/v1/supervisor/coordinate", {"steps": []})
        assert status == 400

        status, body = _call(
            server,
            "POST",
            "/v1/supervisor/coordinate",
            {"steps": [{"step_id": "a", "required_capability": ""}]},
        )
        assert status == 400

        status, body = _call(
            server,
            "POST",
            "/v1/supervisor/coordinate",
            {"steps": [{"step_id": "a", "required_capability": "echo", "depends_on": ["ghost"]}]},
        )
        assert status == 400

        status, body = _call(
            server,
            "POST",
            "/v1/supervisor/coordinate",
            {
                "steps": [
                    {
                        "step_id": "leak",
                        "required_capability": "echo",
                        "payload": {"tool": "echo", "arguments": {"api_key": "sk-leak"}},
                    }
                ]
            },
        )
        assert status == 409  # coordinated, but the step was refused before any worker ran
        assert body["results"]["leak"]["error_code"] == "invalid_payload"
        assert body["results"]["leak"]["side_effects_possible"] is False
        assert "sk-leak" not in json.dumps(body)
    finally:
        server.close()


def test_api_honors_requires_approval_for_coordination(container: Container) -> None:
    """Mission 2 accepts the gate and parks with an exact approval binding."""
    _register_echo_workers(container, "api-unknown")
    server = create_server(container)
    status, body = _call(
        server,
        "POST",
        "/v1/supervisor/coordinate",
        {
            "steps": [
                {
                    "step_id": "a",
                    "required_capability": "echo",
                    "payload": {"tool": "echo", "arguments": {"message": "hi"}},
                    "requires_approval": True,
                    "unsupported_flag": True,
                }
            ]
        },
    )
    assert status == 400
    assert body["error"]["details"]["fields"] == ["unsupported_flag"]

    status, body = _call(
        server,
        "POST",
        "/v1/supervisor/coordinate",
        {
            "steps": [
                {
                    "step_id": "a",
                    "required_capability": "echo",
                    "payload": {"tool": "echo", "arguments": {"message": "hi"}},
                    "requires_approval": True,
                }
            ]
        },
    )
    assert status == 409
    assert body["results"]["a"]["error_code"] == "approval_pending"
    approval = container.approvals.list()[0]
    binding = approval.binding or {}
    assert binding["step_id"] == "a"
    assert binding["mission_id"] == body["mission_id"]
    assert binding["agent_id"]
    assert binding["tool"] == "echo"
    assert binding["arguments"]["arguments"] == {"message": "hi"}

    request = {
        "coordination_id": body["coordination_id"],
        "steps": [
            {
                "step_id": "a",
                "required_capability": "echo",
                "payload": {"tool": "echo", "arguments": {"message": "hi"}},
                "requires_approval": True,
            }
        ],
    }
    status, decided = _call(
        server,
        "POST",
        f"/v1/approvals/{approval.id}/decision",
        {"approve": True},
    )
    assert status == 200, decided
    status, resumed = _call(server, "POST", "/v1/supervisor/coordinate", request)
    assert status == 200, resumed
    assert resumed["succeeded"] is True
    tasks = [
        task
        for task in container.tasks.list()
        if task.metadata.get("coordination_id") == body["coordination_id"]
        and task.metadata.get("delegated_step_id") == "a"
    ]
    assert len(tasks) == 1
    assert tasks[0].status.value == "succeeded"
    server.close()
