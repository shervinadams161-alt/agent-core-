"""Mission 5 security regressions: agent status, agent self-management, worker replay, audit.

Each test drives the real HTTP route table (``ApiServer.handle``) with scoped agent tokens or
the static operator bearer. Each class names the defect it guards in its docstring.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.router import Request
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container, build_container
from agent_core.clock import ManualClock
from agent_core.config import Settings
from agent_core.models import AgentStatus

OPERATOR = "operator-secret"


def _settings(tmp_path, name: str = "hardening.db") -> Settings:
    return Settings(
        db_path=str(tmp_path / name),
        api_host="127.0.0.1",
        api_port=0,
        api_token=OPERATOR,
        operator_key=OPERATOR,
        token_signing_secret="hardening-signing-secret-xyz",
        log_level="ERROR",
        model_provider="mock",
        model="mock-fast",
    )


def _headers(token: str | None) -> dict[str, str]:
    # Operator calls (no agent token) carry both the static bearer and the operator key.
    if token is None:
        return {"authorization": f"Bearer {OPERATOR}", "x-operator-key": OPERATOR}
    return {"authorization": f"Bearer {token}"}


class Harness:
    def __init__(self, tmp_path, name: str = "hardening.db") -> None:
        self.clock = ManualClock()
        self.settings = _settings(tmp_path, name)
        self.container: Container = build_container(self.settings, env={}, clock=self.clock)
        self.server: ApiServer = create_server(self.container)

    def agent(self, label: str, capabilities: tuple[str, ...] = ()) -> str:
        agent = self.container.agents.register(
            RegisterAgentRequest(
                name=f"sec-{label.lower()}-{id(self) % 10_000}-{len(label)}",
                capabilities=capabilities,
                allowed_tools=("echo",),
            )
        )
        return agent.id

    def token(self, agent_id: str, scopes: tuple[str, ...], ttl: int = 3600) -> str:
        assert self.container.token_authority is not None
        return self.container.token_authority.issue(agent_id, scopes=scopes, ttl_seconds=ttl)

    def call(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: Any = None,
    ) -> tuple[int, dict[str, Any]]:
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        response = self.server.handle(
            Request(
                method=method,
                path=path,
                headers=_headers(token),
                body=raw,
            )
        )
        payload = response.body if isinstance(response.body, dict) else {}
        return response.status, payload

    def close(self) -> None:
        self.server.close()
        self.container.close()


@pytest.fixture()
def h(tmp_path):
    harness = Harness(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def _code(body: dict[str, Any]) -> str | None:
    error = body.get("error")
    return error.get("code") if isinstance(error, dict) else None


# --------------------------------------------------------------------------------------------
class TestSuspendedAgentTokens:
    """Defect: a token stays valid after its agent is suspended or archived.

    ``TokenAuthority.verify`` checks signature, expiry, and revocation, but never the agent's
    lifecycle status. A suspended or archived agent therefore keeps every scope its token
    carries until the token expires.
    """

    @pytest.mark.parametrize("status", [AgentStatus.SUSPENDED, AgentStatus.ARCHIVED])
    def test_token_of_an_inactive_agent_is_refused(self, h: Harness, status: AgentStatus) -> None:
        agent = h.agent("inactive")
        token = h.token(agent, ("agents:read", "conversation:read"))
        assert h.call("GET", f"/v1/agents/{agent}", token=token)[0] == 200

        h.container.agents.transition(agent, status, reason="test", actor="operator")

        status_code, body = h.call("GET", f"/v1/agents/{agent}", token=token)
        assert status_code in (401, 403), body
        assert _code(body) in ("authentication_error", "permission_denied"), body


# --------------------------------------------------------------------------------------------
class TestAgentSelfManagement:
    """Defect: an agent token with ``agents:write`` may register new agents with any tool
    grants, and may change its own lifecycle status, including reactivating itself after an
    operator suspended it. Both are operator decisions.
    """

    def test_agent_token_cannot_register_agents(self, h: Harness) -> None:
        agent = h.agent("registrar")
        token = h.token(agent, ("agents:write",))
        status, body = h.call(
            "POST",
            "/v1/agents",
            token=token,
            body={"name": "sec-spawned-agent", "allowed_tools": ["echo"]},
        )
        assert status == 403, body
        assert _code(body) == "permission_denied", body

    def test_agent_token_cannot_reactivate_itself(self, h: Harness) -> None:
        agent = h.agent("self-reactivator")
        h.container.agents.transition(agent, AgentStatus.SUSPENDED, reason="op", actor="operator")
        token = h.token(agent, ("agents:write",))
        status, body = h.call(
            "POST",
            f"/v1/agents/{agent}/status",
            token=token,
            body={"status": "ready"},
        )
        assert status in (401, 403), body
        assert h.container.agents.get(agent).status is AgentStatus.SUSPENDED

    def test_static_operator_bearer_still_registers_agents(self, h: Harness) -> None:
        # The operator path is unchanged: the static bearer (the harness and CLI use it).
        status, body = h.call("POST", "/v1/agents", body={"name": "sec-operator-made"})
        assert status == 201, body


# --------------------------------------------------------------------------------------------
class TestWorkerReplayIsOwnerChecked:
    """Defect: ``record_worker_result`` (and clarification and handoff) returned an existing
    request for a repeated ``correlation_id`` before checking that the caller is the agent
    the request belongs to. Another worker holding ``mission:work`` could replay a
    correlation id and learn the owning agent, step, and state of a request it does not own.
    """

    def _assigned_mission(self, h: Harness) -> tuple[str, str, str, str]:
        """Return (mission_id, assignee_id, assignee_token, other_worker_token)."""
        worker_a = h.agent("worker-a", ("deploy",))
        worker_b = h.agent("worker-b", ("deploy",))
        token_a = h.token(worker_a, ("mission:work",))
        token_b = h.token(worker_b, ("mission:work",))
        status, body = h.call(
            "POST",
            "/v1/missions",
            body={"steps": [{"step_id": "a", "required_capability": "deploy", "idempotent": True}]},
        )
        assert status == 201, body
        mission_id = body["mission_id"]
        status, body = h.call("POST", f"/v1/missions/{mission_id}/run", body={})
        assert status == 200, body
        assigned = h.container.mission_requests.latest_assignment(mission_id, "a")
        assert assigned is not None and assigned["state"] == "open", assigned
        if assigned["agent_id"] == worker_a:
            return mission_id, worker_a, token_a, token_b
        return mission_id, worker_b, token_b, token_a

    def test_a_foreign_worker_cannot_replay_another_workers_result(self, h: Harness) -> None:
        mission_id, assignee, token_a, token_b = self._assigned_mission(h)
        status, body = h.call(
            "POST",
            f"/v1/missions/{mission_id}/steps/a/result",
            token=token_a,
            body={"correlation_id": "r-guessable", "outcome": "succeeded", "output": "ok"},
        )
        assert status in (200, 201), body

        status, body = h.call(
            "POST",
            f"/v1/missions/{mission_id}/steps/a/result",
            token=token_b,
            body={"correlation_id": "r-guessable", "outcome": "succeeded", "output": "ok"},
        )
        assert status in (401, 403, 409), body
        assert assignee not in json.dumps(body), body


# --------------------------------------------------------------------------------------------
class TestTokenIssuanceIsAudited:
    """Defect: issuing an agent token is a privileged change with no audit event."""

    def test_issuing_a_token_records_an_audit_event(self, h: Harness) -> None:
        agent = h.agent("audited")
        status, body = h.call(
            "POST",
            "/v1/tokens",
            body={"agent_id": agent, "scopes": ["agents:read"], "ttl_seconds": 60},
        )
        assert status == 201, body
        events = h.container.events.list(limit=500)
        names = [e.get("type") for e in events]
        assert "agent.token_issued" in names, names
        assert body["token"] not in json.dumps(events), "the token itself must never be audited"
