"""Workflow cancellation endpoint ownership and execution-state tests."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from agent_core.agents import RegisterAgentRequest
from agent_core.api.server import ApiServer, Request
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.workflow.engine import WorkflowSpec, WorkflowStatus, WorkflowStep


def _issue_token(server: ApiServer, agent_id: str) -> str:
    response = server.handle(
        Request(
            method="POST",
            path="/v1/tokens",
            headers={
                "authorization": "Bearer operator-secret",
                "x-operator-key": "operator-secret",
            },
            body=json.dumps({"agent_id": agent_id, "scopes": ["workflow:run"]}).encode(),
        )
    )
    assert response.status == 201
    return response.body["token"]


def test_cancel_endpoint_checks_owner_and_signals_active_workflow(tmp_path: Path) -> None:
    container = build_container(
        Settings(
            db_path=tmp_path / "workflow-cancel.db",
            api_port=0,
            api_token="operator-secret",
            operator_key="operator-secret",
            token_signing_secret="dedicated-signing-secret-xyz",
        ),
        env={},
    )
    server = ApiServer(container)
    thread: threading.Thread | None = None
    try:
        owner = container.agents.register(RegisterAgentRequest(name="workflow-owner"))
        other = container.agents.register(RegisterAgentRequest(name="workflow-other"))
        owner_token = _issue_token(server, owner.id)
        other_token = _issue_token(server, other.id)

        started = threading.Event()
        result: dict[str, Any] = {}

        def wait_for_cancel(_outputs: dict[str, Any], context: Any) -> str:
            started.set()
            while not context.is_cancelled():
                time.sleep(0.005)
            return "cancelled cooperatively"

        workflow_id = "workflow-api-cancel"
        spec = WorkflowSpec(
            workflow_id=workflow_id,
            steps=(WorkflowStep(step_id="wait", action=wait_for_cancel),),
        )

        def run_workflow() -> None:
            result["run"] = container.workflow_engine.run(spec, agent_id=owner.id)

        thread = threading.Thread(target=run_workflow, daemon=True)
        thread.start()
        assert started.wait(timeout=2)

        forbidden = server.handle(
            Request(
                method="POST",
                path=f"/v1/workflows/{workflow_id}/cancel",
                headers={"authorization": f"Bearer {other_token}"},
            )
        )
        assert forbidden.status == 403
        assert thread.is_alive()

        accepted = server.handle(
            Request(
                method="POST",
                path=f"/v1/workflows/{workflow_id}/cancel",
                headers={"authorization": f"Bearer {owner_token}"},
            )
        )
        assert accepted.status == 202
        assert accepted.body == {
            "workflow_id": workflow_id,
            "status": "cancellation_requested",
        }

        thread.join(timeout=3)
        assert not thread.is_alive()
        assert result["run"].status is WorkflowStatus.CANCELLED
    finally:
        if thread is not None and thread.is_alive():
            container.workflow_engine.cancel("workflow-api-cancel")
            thread.join(timeout=3)
        server.close()
        container.close()
