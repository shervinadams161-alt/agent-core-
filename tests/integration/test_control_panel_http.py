"""Integration test: the Control Panel UI over a real loopback socket.

Serving the static page must work with no credentials (it contains no data),
while the data endpoints it calls keep requiring the bearer token. No CORS
headers are introduced for cross-origin callers.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from agent_core.api.routes import CONTROL_PANEL_PATH
from agent_core.api.server import create_server
from agent_core.bootstrap import build_container
from agent_core.config import Settings


class TestControlPanelHttp:
    def test_ui_served_over_http_without_token_and_data_routes_stay_gated(
        self, settings: Settings
    ) -> None:
        settings = settings.with_overrides(api_port=0)
        container = build_container(settings)
        server = create_server(container)
        server.start_background()
        try:
            host, port = server.address
            base = f"http://{host}:{port}"

            with urllib.request.urlopen(f"{base}{CONTROL_PANEL_PATH}", timeout=5) as resp:
                assert resp.status == 200
                assert resp.headers.get_content_type() == "text/html"
                assert resp.headers.get("Access-Control-Allow-Origin") is None
                body = resp.read().decode("utf-8")
                assert body.startswith("<!DOCTYPE html>")
                assert "Vazirmatn" in body

            # The landing page links to the UI.
            with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
                assert CONTROL_PANEL_PATH in resp.read().decode("utf-8")

            # Data endpoints remain token-gated over the same socket.
            try:
                urllib.request.urlopen(f"{base}/v1/agents", timeout=5)
                raise AssertionError("expected 401")
            except urllib.error.HTTPError as err:
                assert err.code == 401

            # Live chat over the same socket: 401 without a token, then a
            # real (mock-provider) reply with the test fixture token.
            chat_request = urllib.request.Request(
                f"{base}/v1/chat",
                data='{"message": "سلام"}'.encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                urllib.request.urlopen(chat_request, timeout=5)
                raise AssertionError("expected 401")
            except urllib.error.HTTPError as err:
                assert err.code == 401

            chat_request = urllib.request.Request(
                f"{base}/v1/chat",
                data='{"message": "سلام"}'.encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer test-token",
                },
                method="POST",
            )
            with urllib.request.urlopen(chat_request, timeout=5) as resp:
                assert resp.status == 200
                payload = json.loads(resp.read().decode("utf-8"))
                assert "سلام" in payload["reply"]
                assert payload["model"] == "mock-fast"
        finally:
            server.shutdown()
            container.close()
