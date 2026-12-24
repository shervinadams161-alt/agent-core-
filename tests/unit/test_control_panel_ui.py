"""Control Panel UI asset and static-route tests.

The UI at ``ui/agent-core-control-panel-fa.html`` is a static prototype with a
small same-origin live layer. These tests pin the properties that matter for
merging it: the file exists and is a single bilingual HTML document, it holds
no secrets and never persists credentials in the browser, every model name it
shows exists in the server's Gemini catalogue, every API path it references
is a real route, and the serving route is public for the HTML only while all
data routes keep their bearer/operator auth (with no CORS headers added).
"""

from __future__ import annotations

import re
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from agent_core.api.openapi import ROUTES, spec_for
from agent_core.api.router import Request
from agent_core.api.routes import CONTROL_PANEL_PATH, PUBLIC_PATHS
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container
from agent_core.providers.gemini import DEFAULT_GEMINI_MODELS

ROOT = Path(__file__).resolve().parents[2]
UI_FILE = ROOT / "ui" / "agent-core-control-panel-fa.html"

_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)


def _ui_html() -> str:
    assert UI_FILE.is_file(), "Control Panel UI file is missing from ui/"
    return UI_FILE.read_text(encoding="utf-8")


class _Collector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: list[str] = []
        self.script_tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if attr.get("id"):
            self.ids.append(str(attr["id"]))
        if tag == "script":
            self.script_tags.append(self.get_starttag_text() or "")


class TestUiAsset:
    def test_file_exists_and_is_a_complete_document(self) -> None:
        html = _ui_html()
        assert UI_FILE.stat().st_size > 100_000
        assert html.startswith("<!DOCTYPE html>")
        assert html.rstrip().endswith("</html>")

    def test_bilingual_rtl_layout_and_expected_ports(self) -> None:
        html = _ui_html()
        assert '<html lang="fa" dir="rtl">' in html
        assert "Vazirmatn" in html
        assert "Inter" in html
        assert "8430" in html  # API port (AGENT_CORE_API_PORT default)
        assert "6080" in html  # noVNC port

    def test_no_secrets_or_persisted_credentials(self) -> None:
        html = _ui_html()
        for pattern in _SECRET_PATTERNS:
            assert pattern.search(html) is None, pattern.pattern
        assert "sk-ant-" not in html
        assert "ac_tok_" not in html
        # Bearer/operator credentials live in page memory only.
        assert "localStorage" not in html
        assert "sessionStorage" not in html

    def test_no_cloudflare_rocket_loader_artifacts(self) -> None:
        # The downloaded copy had been served through Cloudflare Rocket Loader,
        # which rewrites the main script to a custom type and guards inline
        # handlers; without that loader all of the UI's JavaScript is dead.
        html = _ui_html()
        for artifact in ("__cfRLUnblockHandlers", "cdn-cgi", "data-cf-modified", "rocket-loader"):
            assert artifact not in html
        collector = _Collector()
        collector.feed(html)
        assert collector.script_tags, "expected inline scripts"
        assert all(tag == "<script>" for tag in collector.script_tags)

    def test_html_parses_and_ids_are_unique(self) -> None:
        collector = _Collector()
        collector.feed(_ui_html())
        duplicates = [item for item, count in Counter(collector.ids).items() if count > 1]
        assert duplicates == []

    def test_every_gemini_model_name_is_in_the_server_catalogue(self) -> None:
        found = {match.rstrip(".-") for match in re.findall(r"gemini-[0-9a-z.\-]+", _ui_html())}
        catalogue = {spec.name for spec in DEFAULT_GEMINI_MODELS}
        assert found <= catalogue
        assert "gemini-helium" not in found

    def test_every_referenced_api_path_is_a_real_route(self) -> None:
        candidates = {
            match.rstrip("/.") for match in re.findall(r"/v1/[a-z0-9_/\-\.{}]+", _ui_html())
        }
        assert candidates, "expected the live layer to reference API paths"
        real_paths = {route.path for route in ROUTES}
        assert sorted(candidates - real_paths) == []

    def test_live_wiring_uses_same_origin_relative_calls(self) -> None:
        html = _ui_html()
        assert '"/v1/health"' in html
        assert '"/v1/config"' in html
        assert "/v1/budget/report" in html
        # The noVNC deep link is the only absolute service URL the page needs.
        assert 'id="novncLiveLink"' in html

    def test_chat_is_wired_to_the_real_endpoint(self) -> None:
        html = _ui_html()
        assert 'apiBase + "/v1/chat"' in html
        assert "window.acLiveChat" in html
        assert 'id="chatLiveBadge"' in html
        assert 'id="chatModeNote"' in html
        # The old preview-only placeholder explanation must be gone.
        assert "گفت‌وگوی زنده به توکن اختصاصی عامل نیاز دارد" not in html

    def test_connect_clears_inputs_only_after_config_succeeds(self) -> None:
        html = _ui_html()
        connect_start = html.index("async function connect()")
        connect_end = html.index("function fmtClock()", connect_start)
        connect_fn = html[connect_start:connect_end]
        config_at = connect_fn.index('await api("/v1/config")')
        clear_token_at = connect_fn.index('if (tokenEl) tokenEl.value = "";')
        clear_operator_at = connect_fn.index('if (operatorEl) operatorEl.value = "";')
        # Inputs are cleared only after the 200 from /v1/config, so a failed
        # first attempt leaves the typed values in place for an instant retry.
        assert config_at < clear_token_at
        assert config_at < clear_operator_at
        assert connect_fn.count('tokenEl.value = ""') == 1
        # Empty-token connect is an explicit inline error, not a silent return.
        assert "توکنی وارد نشده است" in connect_fn

    def test_chat_picks_up_a_pending_token_input(self) -> None:
        html = _ui_html()
        chat_start = html.index("window.acLiveChat = async function")
        chat_end = html.index("window.acDisconnect", chat_start)
        chat_fn = html[chat_start:chat_end]
        # Pasting a token and sending straight from Chat must connect first.
        assert 'byId("apiTokenInput")' in chat_fn
        assert "await connect()" in chat_fn
        # Credentials still never touch browser storage.
        assert "localStorage" not in html
        assert "sessionStorage" not in html

    def test_chat_no_token_and_loading_states_exist(self) -> None:
        html = _ui_html()
        # No-token sends must say the message was not sent and point to settings.
        assert "پیام شما ارسال نشد" in html
        assert "کلیدهای API" in html
        # A thinking indicator while awaiting the provider reply.
        assert "در حال فکر کردن" in html
        assert "chatInFlight" in html
        # Replies are rendered as text, never injected as HTML.
        assert "thinking.bubble.textContent" in html


@pytest.fixture()
def server(container: Container) -> Any:
    api_server = create_server(container)
    try:
        yield api_server
    finally:
        api_server.close()


def _call(api_server: ApiServer, method: str, path: str, headers: dict[str, str]) -> Any:
    return api_server.handle(
        Request(method=method, path=path, headers={k.lower(): v for k, v in headers.items()})
    )


class TestControlPanelRoute:
    def test_serves_the_ui_file_without_a_token(self, server: ApiServer) -> None:
        response = _call(server, "GET", CONTROL_PANEL_PATH, {})
        assert response.status == 200
        assert response.headers["Content-Type"] == "text/html; charset=utf-8"
        assert response.body == _ui_html()

    def test_route_is_public_in_the_spec_and_paths(self) -> None:
        spec = spec_for("GET", CONTROL_PANEL_PATH)
        assert spec is not None
        assert spec.auth == "public"
        assert CONTROL_PANEL_PATH in PUBLIC_PATHS
        assert CONTROL_PANEL_PATH == "/ui/agent-core-control-panel-fa.html"

    def test_data_routes_still_require_the_bearer_token(self, server: ApiServer) -> None:
        assert _call(server, "GET", "/v1/agents", {}).status == 401
        assert _call(server, "GET", "/v1/providers", {}).status == 401

    def test_other_methods_are_not_allowed(self, server: ApiServer) -> None:
        headers = {"authorization": "Bearer test-token"}
        assert _call(server, "POST", CONTROL_PANEL_PATH, headers).status == 405

    def test_no_cors_headers_are_added(self, server: ApiServer) -> None:
        response = _call(server, "GET", CONTROL_PANEL_PATH, {})
        assert not any(name.lower().startswith("access-control-") for name in response.headers)

    def test_landing_page_links_to_the_ui(self, server: ApiServer) -> None:
        response = _call(server, "GET", "/", {})
        assert response.status == 200
        assert f'href="{CONTROL_PANEL_PATH}"' in str(response.body)
