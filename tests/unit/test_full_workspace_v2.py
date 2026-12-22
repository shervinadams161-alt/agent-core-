"""Unit tests for Full Workspace v2 (BrowserSessionManager, coding_tools, and desktop config)."""

from __future__ import annotations

import pathlib
import shutil
import sys
import tempfile
import unittest

from agent_core.execution import (
    BrowserConfig,
    BrowserSessionManager,
    LocalSandboxBackend,
    detect_installed_tools,
    git_diff,
    git_status,
    init_git_repo,
    resolve_workspace_path,
    run_shell,
)


class _FakePage:
    def __init__(self) -> None:
        self.url = "about:blank"
        self._title = "Blank"
        self.clicked: list[str] = []
        self.filled: list[tuple[str, str]] = []
        self.waited: list[str] = []
        self.screenshots: list[str] = []

    def goto(self, url: str, *, timeout: int = 30000) -> None:
        self.url = url
        self._title = f"Title for {url}"

    def title(self) -> str:
        return self._title

    def click(self, selector: str, *, timeout: int = 30000) -> None:
        self.clicked.append(selector)

    def fill(self, selector: str, value: str, *, timeout: int = 30000) -> None:
        self.filled.append((selector, value))

    def wait_for_selector(self, selector: str, *, timeout: int = 30000) -> None:
        self.waited.append(selector)

    def screenshot(self, *, path: str) -> None:
        self.screenshots.append(path)
        pathlib.Path(path).write_bytes(b"PNG-FAKE")


class _FakeBundle:
    def __init__(self) -> None:
        self.page = _FakePage()
        self.closed = False

    def get_page(self) -> _FakePage:
        return self.page

    def close(self) -> None:
        self.closed = True


class TestBrowserConfig(unittest.TestCase):
    def test_defaults_and_validation(self) -> None:
        cfg = BrowserConfig(profile_dir="/tmp/prof")
        cfg.validate()
        self.assertFalse(cfg.headless)
        self.assertEqual(cfg.viewport_width, 1280)
        self.assertEqual(cfg.display, ":99")
        self.assertIn("file", cfg.blocked_schemes)

        with self.assertRaises(ValueError):
            BrowserConfig(profile_dir="/tmp/prof", viewport_width=100).validate()
        with self.assertRaises(ValueError):
            BrowserConfig(profile_dir="/tmp/prof", timeout_ms=0).validate()
        with self.assertRaises(ValueError):
            BrowserConfig(profile_dir="/tmp/prof", novnc_url="ftp://bad").validate()


class TestBrowserSessionManager(unittest.TestCase):
    def test_persistent_profile_navigation_guards_redaction_and_takeover(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prof = pathlib.Path(td) / "browser_profile"
            shot = pathlib.Path(td) / "artifacts" / "page.png"
            bundles: list[_FakeBundle] = []

            def factory(cfg: BrowserConfig) -> _FakeBundle:
                self.assertEqual(cfg.profile_dir, prof)
                b = _FakeBundle()
                bundles.append(b)
                return b

            mgr = BrowserSessionManager(
                BrowserConfig(
                    profile_dir=prof,
                    allowed_domains=("example.com",),
                    novnc_url="http://127.0.0.1:6080/vnc.html",
                ),
                driver_factory=factory,
            )

            # Blocked schemes and disallowed domains never launch Chromium
            for bad_url in (
                "file:///etc/passwd",
                "javascript:alert(1)",
                "chrome://settings",
                "data:text/html,<h1>hi</h1>",
                "https://evil.example.org/login",
            ):
                res = mgr.open_url(bad_url)
                self.assertFalse(res.ok, bad_url)
                self.assertEqual(res.status, "blocked")
            self.assertFalse(mgr.is_open)

            # Allowed URL creates persistent profile dir and launches
            ok = mgr.open_url("https://sub.example.com/dashboard")
            self.assertTrue(ok.ok)
            self.assertTrue(prof.exists())
            self.assertTrue(mgr.is_open)

            # Actions
            st = mgr.get_page_state()
            self.assertEqual(st.url, "https://sub.example.com/dashboard")
            self.assertTrue(mgr.wait_for_selector("#login").ok)
            self.assertTrue(mgr.click("#submit").ok)

            # Sensitive fill redacts secret in returned result
            fill_res = mgr.fill("input[type=password]", "super-secret-pw", sensitive=True)
            self.assertTrue(fill_res.ok)
            self.assertEqual(fill_res.data["value"], "[REDACTED]")
            self.assertNotIn("super-secret-pw", str(fill_res.to_dict()))
            # Underlying page still received the real value
            self.assertEqual(
                bundles[0].page.filled[-1], ("input[type=password]", "super-secret-pw")
            )

            # Screenshot
            shot_res = mgr.screenshot(shot)
            self.assertTrue(shot_res.ok)
            self.assertTrue(shot.exists())

            # Human takeover pauses and returns noVNC URL
            takeover = mgr.request_human_takeover("Complete 2FA login")
            self.assertTrue(takeover.ok)
            self.assertEqual(takeover.status, "awaiting_human")
            self.assertEqual(takeover.novnc_url, "http://127.0.0.1:6080/vnc.html")

            # Clean close
            mgr.close()
            self.assertFalse(mgr.is_open)
            self.assertTrue(bundles[0].closed)


class TestCodingTools(unittest.TestCase):
    def test_detect_tools_and_path_traversal_guard(self) -> None:
        detected = detect_installed_tools()
        self.assertIn("python3", detected)
        self.assertIsNotNone(detected["python3"])

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td).resolve()
            safe = resolve_workspace_path(root, "projects/app.py")
            self.assertEqual(safe, root / "projects/app.py")

            with self.assertRaises(ValueError):
                resolve_workspace_path(root, "../escape.txt")
            with self.assertRaises(ValueError):
                resolve_workspace_path(root, "/etc/passwd")

    def test_run_shell_pinned_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backend = LocalSandboxBackend(td)
            res = run_shell(
                backend,
                (sys.executable, "-c", "import os; print(os.getcwd())"),
                job_id="proj-1",
            )
            self.assertTrue(res.ok)
            self.assertTrue(res.stdout.strip().endswith("proj-1"))

    def test_git_helpers(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git binary not installed")
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td) / "demo_repo"
            r_init = init_git_repo(repo)
            self.assertTrue(r_init.ok, r_init.stderr)
            (repo / "hello.txt").write_text("hi\n", encoding="utf-8")
            r_status = git_status(repo)
            self.assertTrue(r_status.ok, r_status.stderr)
            self.assertIn("hello.txt", r_status.stdout)
            r_diff = git_diff(repo)
            self.assertTrue(r_diff.ok, r_diff.stderr)


if __name__ == "__main__":
    unittest.main()
