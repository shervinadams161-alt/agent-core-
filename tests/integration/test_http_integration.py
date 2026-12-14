"""Integration tests: the real HTTP server over a real socket.

These tests bind an ephemeral loopback port and perform genuine HTTP requests
through ``urllib``, proving the stdlib server layer end-to-end: auth headers,
status codes, body-size limits and JSON encoding.  No external network is used.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from agent_core.api.server import create_server
from agent_core.bootstrap import build_container
from agent_core.config import Settings


class TestApiHttpSocket:
    """Real-socket HTTP tests (one server per test, closed in a finally)."""

    def test_real_http_request(self, settings: Settings) -> None:
        settings = settings.with_overrides(api_port=0)
        c = build_container(settings)
        server = create_server(c)
        server.start_background()
        try:
            host, port = server.address
            base = f"http://{host}:{port}"

            with urllib.request.urlopen(f"{base}/v1/health", timeout=5) as resp:
                assert resp.status == 200
                assert json.loads(resp.read())["status"] == "ok"

            # Missing token -> 401 over real HTTP
            try:
                urllib.request.urlopen(f"{base}/v1/agents", timeout=5)
                raise AssertionError("expected 401")
            except urllib.error.HTTPError as err:
                assert err.code == 401

            body = json.dumps({"name": "socket-agent", "allowed_tools": ["echo"]}).encode()
            req = urllib.request.Request(
                f"{base}/v1/agents",
                data=body,
                method="POST",
                headers={
                    "Authorization": "Bearer test-token",
                    "Content-Type": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 201
                data = json.loads(resp.read())
                assert data["agent"]["name"] == "socket-agent"

            # Oversized body -> 413 over real HTTP
            big = json.dumps({"name": "x" * 300000}).encode()
            req = urllib.request.Request(
                f"{base}/v1/agents",
                data=big,
                method="POST",
                headers={
                    "Authorization": "Bearer test-token",
                    "Content-Type": "application/json",
                },
            )
            try:
                urllib.request.urlopen(req, timeout=5)
                raise AssertionError("expected 413")
            except urllib.error.HTTPError as err:
                assert err.code == 413
        finally:
            server.shutdown()
            c.close()

    def test_full_vertical_slice_over_real_http(self, settings: Settings) -> None:
        """The Phase 1 vertical slice, driven entirely through HTTP."""
        settings = settings.with_overrides(api_port=0)
        c = build_container(settings)
        server = create_server(c)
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

            # 1. register agent
            status, body = call(
                "POST",
                "/v1/agents",
                {
                    "name": "http-slice-agent",
                    "capabilities": ["echo", "arithmetic"],
                    "allowed_tools": ["echo", "math.evaluate"],
                },
            )
            assert status == 201
            agent_id = body["agent"]["id"]

            # 2. retrieve configuration
            status, body = call("GET", f"/v1/agents/{agent_id}/configuration")
            assert status == 200
            assert {t["name"] for t in body["tool_schemas"]} == {"echo", "math.evaluate"}

            # 3. create session (+ activate)
            status, body = call("POST", "/v1/sessions", {"agent_id": agent_id, "title": "http"})
            assert status == 201
            session_id = body["session"]["id"]
            status, body = call("POST", f"/v1/sessions/{session_id}/activate", {})
            assert status == 200 and body["session"]["status"] == "active"

            # 4. create task
            status, body = call(
                "POST",
                "/v1/tasks",
                {
                    "agent_id": agent_id,
                    "session_id": session_id,
                    "title": "http slice",
                    "input": {"tool": "echo", "arguments": {"message": "over http"}},
                },
            )
            assert status == 201
            task_id = body["task"]["id"]

            # 5-8. execute: validates permissions, runs tool, updates state, persists
            status, body = call("POST", f"/v1/tasks/{task_id}/execute", {})
            assert status == 200
            assert body["task"]["status"] == "succeeded"
            assert body["task"]["result"]["outputs"] == [{"message": "over http"}]

            # 9. retrieve execution history
            status, body = call("GET", f"/v1/tasks/{task_id}/history")
            assert status == 200
            assert [t["to"] for t in body["transitions"]] == [
                "created",
                "queued",
                "running",
                "succeeded",
            ]
            assert len(body["tool_executions"]) == 1

            # Operator-gated approval flow over real HTTP
            status, body = call(
                "POST",
                "/v1/agents",
                {"name": "http-publisher", "allowed_tools": ["mock.publish_report"]},
            )
            pub_agent = body["agent"]["id"]
            _, body = call("POST", "/v1/sessions", {"agent_id": pub_agent})
            pub_session = body["session"]["id"]
            _, body = call(
                "POST",
                "/v1/tasks",
                {
                    "agent_id": pub_agent,
                    "session_id": pub_session,
                    "title": "publish",
                    "input": {
                        "tool": "mock.publish_report",
                        "arguments": {"title": "T", "body": "B"},
                    },
                },
            )
            pub_task = body["task"]["id"]
            status, body = call("POST", f"/v1/tasks/{pub_task}/execute", {})
            assert status == 200 and body["task"]["status"] == "waiting_approval"
            approval_id = body["pending_approval_id"]

            # bearer-only cannot approve (401)
            status, body = call(
                "POST", f"/v1/approvals/{approval_id}/decision", {"approve": True}, headers=auth
            )
            assert status == 401
            # operator approves; task resumes to success
            status, body = call(
                "POST",
                f"/v1/approvals/{approval_id}/decision",
                {"approve": True, "reason": "ok"},
                headers=operator,
            )
            assert status == 200 and body["approval"]["status"] == "approved"
            status, body = call("POST", f"/v1/tasks/{pub_task}/resume", {})
            assert status == 200 and body["task"]["status"] == "succeeded"
        finally:
            server.shutdown()
            c.close()
