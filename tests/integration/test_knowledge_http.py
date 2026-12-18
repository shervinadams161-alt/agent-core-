"""Real-socket coverage for scoped knowledge HTTP routes."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from agent_core.api.server import create_server
from agent_core.bootstrap import build_container
from agent_core.config import Settings


def test_knowledge_flow_and_scoped_token_over_real_http(settings: Settings) -> None:
    container = build_container(settings.with_overrides(api_port=0))
    server = create_server(container)
    server.start_background()
    host, port = server.address
    base = f"http://{host}:{port}"
    static = {"Authorization": "Bearer test-token", "Content-Type": "application/json"}

    def call(
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        request = urllib.request.Request(
            f"{base}{path}",
            data=json.dumps(payload).encode() if payload is not None else None,
            method=method,
            headers=headers or static,
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode())

    try:
        status, body = call("POST", "/v1/agents", {"name": "socket-knowledge"})
        assert status == 201
        agent_id = body["agent"]["id"]
        status, body = call(
            "POST",
            f"/v1/agents/{agent_id}/knowledge/documents",
            {
                "source_id": "socket",
                "format": "text",
                "content": "Socket knowledge marker",
            },
        )
        assert status == 201
        document_id = body["document"]["document_id"]
        status, body = call(
            "GET",
            f"/v1/agents/{agent_id}/knowledge/search?q=socket&mode=lexical",
        )
        assert status == 200 and body["count"] == 1
        assert body["hits"][0]["chunk"]["document"]["document_id"] == document_id

        assert container.token_authority is not None
        read_token = container.token_authority.issue(agent_id, scopes=("knowledge:read",))
        scoped = {"Authorization": f"Bearer {read_token}", "Content-Type": "application/json"}
        status, _ = call(
            "GET",
            f"/v1/agents/{agent_id}/knowledge/search?q=socket&mode=lexical",
            headers=scoped,
        )
        assert status == 200
        status, body = call(
            "POST",
            f"/v1/agents/{agent_id}/knowledge/documents",
            {"source_id": "denied", "format": "text", "content": "denied"},
            headers=scoped,
        )
        assert status == 403
        assert body["error"]["details"]["required_scope"] == "knowledge:write"

        status, body = call("POST", "/v1/agents", {"name": "socket-knowledge-other"})
        assert status == 201
        other_id = body["agent"]["id"]
        status, body = call(
            "GET",
            f"/v1/agents/{other_id}/knowledge/search?q=socket&mode=lexical",
            headers=scoped,
        )
        assert status == 403
        assert body["error"]["code"] == "permission_denied"
    finally:
        server.shutdown()
        container.close()
