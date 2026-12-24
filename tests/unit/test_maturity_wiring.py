"""Unit tests for Maturity Phase 1 runtime wiring (Settings, bootstrap, tool adapters)."""

from __future__ import annotations

import json
import pathlib
import shutil
import sys
import tempfile
import unittest

from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.execution import BrowserConfig, BrowserSessionManager
from agent_core.execution.tool_adapters import WORKSPACE_TOOL_NAMES, register_workspace_tools
from agent_core.tools.base import RiskLevel, ToolContext


class _FakePage:
    def __init__(self) -> None:
        self.url = "about:blank"
        self.filled: list[tuple[str, str]] = []

    def goto(self, url: str, *, timeout: int = 30000) -> None:
        self.url = url

    def title(self) -> str:
        return "Mock Title"

    def click(self, selector: str, *, timeout: int = 30000) -> None:
        pass

    def fill(self, selector: str, value: str, *, timeout: int = 30000) -> None:
        self.filled.append((selector, value))

    def wait_for_selector(self, selector: str, *, timeout: int = 30000) -> None:
        pass

    def screenshot(self, *, path: str) -> None:
        pathlib.Path(path).write_bytes(b"PNG")


class _FakeBundle:
    def __init__(self) -> None:
        self.page = _FakePage()

    def get_page(self) -> _FakePage:
        return self.page

    def close(self) -> None:
        pass


def _ctx(agent_id: str = "agt_test") -> ToolContext:
    return ToolContext(
        agent_id=agent_id,
        session_id="ses_test",
        task_id="tsk_test",
        trace_id="trc_test",
    )


class TestMaturityWiring(unittest.TestCase):
    def test_defaults_are_safe_and_non_breaking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            settings = Settings(
                db_path=str(pathlib.Path(td) / "db.sqlite3"),
                model_provider="mock",
                model="mock-fast",
                log_level="ERROR",
            )
            c = build_container(settings, env={})
            try:
                self.assertFalse(c.model_rate_limiter.policy.enabled)
                self.assertIsNone(c.gemini_key_pool)
                self.assertIsNone(c.persona)
                self.assertIsNone(c.adaptive_behavior)
                self.assertIsNone(c.persona_ui)
                self.assertIsNotNone(c.task_model_policy)
                self.assertIsNotNone(c.execution_router)
                self.assertIsNone(c.browser_manager)
                for name in WORKSPACE_TOOL_NAMES:
                    self.assertFalse(c.registry.has(name), f"{name} should not be registered")
            finally:
                c.close()

    def test_rate_limiter_and_multi_key_pool_wired(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            k1 = "AIzaSyTestKeyOne111111"
            k2 = "AIzaSyTestKeyTwo222222"
            settings = Settings.from_env(
                {
                    "AGENT_CORE_DB_PATH": str(pathlib.Path(td) / "db.sqlite3"),
                    "AGENT_CORE_MODEL_PROVIDER": "mock",
                    "AGENT_CORE_MODEL": "mock-fast",
                    "AGENT_CORE_LOG_LEVEL": "ERROR",
                    "AGENT_CORE_RATE_LIMIT_ENABLED": "true",
                    "AGENT_CORE_RATE_LIMIT_MIN_INTERVAL_SECONDS": "0.5",
                    "GEMINI_API_KEYS": f"{k1},{k2}",
                }
            )
            c = build_container(settings, env={})
            try:
                self.assertTrue(c.model_rate_limiter.policy.enabled)
                self.assertEqual(c.model_rate_limiter.policy.min_interval_seconds, 0.5)
                self.assertIs(c.router.rate_limiter, c.model_rate_limiter)
                self.assertIsNotNone(c.gemini_key_pool)
                self.assertEqual(len(c.gemini_key_pool), 2)
                combined = repr(c.gemini_key_pool) + str(c.gemini_key_pool.snapshot())
                self.assertNotIn(k1, combined)
                self.assertNotIn(k2, combined)
            finally:
                c.close()

    def test_persona_bundle_loaded_from_settings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            persona_file = tdp / "persona.json"
            adaptive_file = tdp / "adaptive.json"
            persona_file.write_text(
                json.dumps(
                    {
                        "persona_id": "aria-v1",
                        "display_name": "Aria",
                        "identity_statement": "Orchestrator.",
                        "immutable_rules": ["Never fabricate results."],
                    }
                ),
                encoding="utf-8",
            )
            settings = Settings.from_env(
                {
                    "AGENT_CORE_DB_PATH": str(tdp / "db.sqlite3"),
                    "AGENT_CORE_MODEL_PROVIDER": "mock",
                    "AGENT_CORE_MODEL": "mock-fast",
                    "AGENT_CORE_LOG_LEVEL": "ERROR",
                    "AGENT_CORE_PERSONA_FILE": str(persona_file),
                    "AGENT_CORE_ADAPTIVE_MEMORY_PATH": str(adaptive_file),
                }
            )
            c = build_container(settings, env={})
            try:
                self.assertIsNotNone(c.persona)
                self.assertEqual(c.persona.display_name, "Aria")
                self.assertIsNotNone(c.adaptive_behavior)
                self.assertIsNotNone(c.persona_ui)
                self.assertIsNotNone(c.task_model_policy)
                snap = c.adaptive_behavior.record_preference("verbosity", "concise", user_id="u1")
                self.assertEqual(snap.preferences["verbosity"], "concise")
                self.assertTrue(adaptive_file.exists())
            finally:
                c.close()

    def test_workspace_tools_registration_risk_and_execution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            ws_root = tdp / "workspace"
            ws_root.mkdir()
            settings = Settings(
                db_path=str(tdp / "db.sqlite3"),
                model_provider="mock",
                model="mock-fast",
                log_level="ERROR",
                workspace_root=ws_root,
                enable_workspace_tools=True,
            )
            c = build_container(settings, env={})
            try:
                for name in WORKSPACE_TOOL_NAMES:
                    self.assertTrue(c.registry.has(name), f"missing tool: {name}")

                # Check risk tiers
                for ro in (
                    "execution_probe",
                    "workspace_git_status",
                    "workspace_git_diff",
                    "browser_state",
                ):
                    self.assertEqual(c.registry.spec(ro).risk, RiskLevel.LOW)
                    self.assertFalse(c.registry.spec(ro).requires_approval)
                for gated in (
                    "workspace_shell",
                    "browser_open",
                    "browser_click",
                    "browser_fill",
                    "browser_screenshot",
                    "browser_human_takeover",
                ):
                    self.assertTrue(c.registry.spec(gated).requires_approval, gated)

                # Execute execution_probe
                probe_res = c.registry.get("execution_probe").execute({}, _ctx())
                self.assertTrue(probe_res.ok)
                self.assertIn("cpu_count", probe_res.output)

                # Execute workspace_shell
                shell_res = c.registry.get("workspace_shell").execute(
                    {"command": [sys.executable, "-c", "print('wired-ok')"], "job_id": "t1"},
                    _ctx(),
                )
                self.assertTrue(shell_res.ok)
                self.assertIn("wired-ok", shell_res.output["stdout"])

                # Execute workspace_git_status on temp git repo if git exists
                if shutil.which("git"):
                    from agent_core.execution import init_git_repo

                    repo_dir = ws_root / "repo"
                    self.assertTrue(init_git_repo(repo_dir).ok)
                    gs_res = c.registry.get("workspace_git_status").execute(
                        {"repo_path": "repo"}, _ctx()
                    )
                    self.assertTrue(gs_res.ok)

                # Browser tools fail gracefully when no BrowserSessionManager configured
                no_br = c.registry.get("browser_state").execute({}, _ctx())
                self.assertFalse(no_br.ok)
                self.assertEqual(no_br.error["code"], "browser_unavailable")
            finally:
                c.close()

    def test_mock_backed_browser_tools(self) -> None:
        from agent_core.execution import (
            ColabBackend,
            ExecutionRouter,
            LocalSandboxBackend,
            ResourceProbe,
        )
        from agent_core.tools.registry import ToolRegistry

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            ws_root = tdp / "ws"
            ws_root.mkdir()
            reg = ToolRegistry()
            router = ExecutionRouter(
                ResourceProbe(disk_path=ws_root, check_gpu=False),
                LocalSandboxBackend(ws_root / "local"),
                ColabBackend(ws_root / "colab"),
            )
            mgr = BrowserSessionManager(
                BrowserConfig(profile_dir=tdp / "prof", allowed_domains=("example.com",)),
                driver_factory=lambda cfg: _FakeBundle(),
            )
            register_workspace_tools(
                reg, execution_router=router, workspace_root=ws_root, browser_manager=mgr
            )

            open_res = reg.get("browser_open").execute({"url": "https://example.com"}, _ctx())
            self.assertTrue(open_res.ok)

            fill_res = reg.get("browser_fill").execute(
                {"selector": "#pw", "value": "top-secret-pw", "sensitive": True},
                _ctx(),
            )
            self.assertTrue(fill_res.ok)
            self.assertEqual(fill_res.output["data"]["value"], "[REDACTED]")
            self.assertNotIn("top-secret-pw", json.dumps(fill_res.to_dict()))

            to_res = reg.get("browser_human_takeover").execute({"reason": "2FA"}, _ctx())
            self.assertTrue(to_res.ok)
            self.assertEqual(to_res.output["status"], "awaiting_human")
            mgr.close()


if __name__ == "__main__":
    unittest.main()
