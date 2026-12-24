"""Workspace Git boundary, folder-name preservation and browser shutdown."""

from __future__ import annotations

import pathlib
import subprocess
import sys

import pytest

from agent_core.bootstrap import Container, build_container
from agent_core.config import Settings
from agent_core.execution import (
    BrowserConfig,
    BrowserSessionManager,
    ExecutionRequest,
    LocalSandboxBackend,
    git_diff,
    git_status,
    init_git_repo,
)
from agent_core.tools.base import ToolContext, ToolResult

SECRET = "PARENT-CHECKOUT-CONTENT"
CTX = ToolContext(task_id="t", agent_id="a", session_id="s")
GIT_TOOLS = ("workspace_git_status", "workspace_git_diff")


def _git(cwd: pathlib.Path, *args: str) -> None:
    identity = ("-c", "user.name=test", "-c", "user.email=test@example.com")
    subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True)


def _modified_repo(path: pathlib.Path, filename: str, content: str) -> None:
    """Create a repository with one committed file that has an unstaged change."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    (path / filename).write_text("original\n", encoding="utf-8")
    _git(path, "add", filename)
    _git(path, "commit", "-m", "initial")
    (path / filename).write_text(f"{content}\n", encoding="utf-8")


@pytest.fixture
def workspace(tmp_path: pathlib.Path) -> pathlib.Path:
    """A workspace nested in a modified checkout, like the default ``var/workspace``."""
    checkout = tmp_path / "checkout"
    _modified_repo(checkout, "parent.txt", SECRET)
    root = checkout / "var" / "workspace"
    root.mkdir(parents=True)
    return root


def _container(tmp_path: pathlib.Path, workspace: pathlib.Path) -> Container:
    settings = Settings(
        db_path=str(tmp_path / "db.sqlite3"),
        model_provider="mock",
        model="mock-fast",
        log_level="ERROR",
        workspace_root=workspace,
        enable_workspace_tools=True,
    )
    return build_container(settings, env={})


def _run(
    tmp_path: pathlib.Path, workspace: pathlib.Path, tool: str, arguments: dict[str, object]
) -> ToolResult:
    container = _container(tmp_path, workspace)
    try:
        return container.registry.get(tool).execute(arguments, CTX)
    finally:
        container.close()


def _assert_refused(result: ToolResult) -> None:
    assert not result.ok
    assert SECRET not in str(result.to_dict())
    assert "parent.txt" not in str(result.to_dict())


class TestGitBoundary:
    @pytest.mark.parametrize("tool", GIT_TOOLS)
    @pytest.mark.parametrize("layout", ["root", "plain", "empty_git_dir"])
    def test_parent_checkout_is_never_read(
        self, tmp_path: pathlib.Path, workspace: pathlib.Path, tool: str, layout: str
    ) -> None:
        target = workspace if layout == "root" else workspace / "project"
        target.mkdir(exist_ok=True)
        if layout == "empty_git_dir":
            (target / ".git").mkdir()  # exists, but Git ignores it and keeps climbing
        repo_path = target.relative_to(workspace).as_posix()
        _assert_refused(_run(tmp_path, workspace, tool, {"repo_path": repo_path}))

    @pytest.mark.parametrize("tool", GIT_TOOLS)
    def test_git_file_pointing_outside_is_refused(
        self, tmp_path: pathlib.Path, workspace: pathlib.Path, tool: str
    ) -> None:
        project = workspace / "project"
        project.mkdir()
        (project / ".git").write_text("gitdir: ../../../.git\n", encoding="utf-8")
        _assert_refused(_run(tmp_path, workspace, tool, {"repo_path": "project"}))

    @pytest.mark.parametrize("tool", GIT_TOOLS)
    def test_worktree_setting_pointing_outside_is_refused(
        self, tmp_path: pathlib.Path, workspace: pathlib.Path, tool: str
    ) -> None:
        project = workspace / "project"
        assert init_git_repo(project).ok
        _git(project, "config", "core.worktree", str(workspace.parent.parent))
        _assert_refused(_run(tmp_path, workspace, tool, {"repo_path": "project"}))

    def test_ceiling_is_not_required_for_the_check(self, tmp_path: pathlib.Path) -> None:
        # Git splits the ceiling list on ":", so it has no effect for a path like this one.
        checkout = tmp_path / "a:b"
        _modified_repo(checkout, "parent.txt", SECRET)
        root = checkout / "ws"
        root.mkdir()
        for result in (git_status(root, workspace_root=root), git_diff(root, workspace_root=root)):
            assert not result.ok
            assert SECRET not in result.stdout

    def test_repositories_inside_the_workspace_still_work(
        self, tmp_path: pathlib.Path, workspace: pathlib.Path
    ) -> None:
        _modified_repo(workspace / "project", "own.txt", "changed")
        (workspace / "project" / "src").mkdir()
        for repo_path in ("project", "project/src"):
            result = _run(tmp_path, workspace, "workspace_git_diff", {"repo_path": repo_path})
            assert result.ok, result.error
            assert result.output is not None
            assert "+changed" in result.output["stdout"]

    def test_without_a_workspace_the_directory_itself_must_be_the_repository(
        self, tmp_path: pathlib.Path
    ) -> None:
        _modified_repo(tmp_path / "repo", "own.txt", "changed")
        (tmp_path / "repo" / "src").mkdir()
        assert git_status(tmp_path / "repo").ok
        assert not git_status(tmp_path / "repo" / "src").ok


class TestFolderNames:
    @pytest.mark.parametrize("name", ["my repo", "my (repo)", ".hidden", "پروژه"])
    def test_git_tools_use_the_exact_folder(
        self, tmp_path: pathlib.Path, workspace: pathlib.Path, name: str
    ) -> None:
        assert init_git_repo(workspace / name).ok
        (workspace / name / "inside.txt").write_text("x", encoding="utf-8")
        result = _run(tmp_path, workspace, "workspace_git_status", {"repo_path": name})
        assert result.ok, result.error
        assert result.output is not None
        assert result.output["stdout"] == "?? inside.txt\n"
        assert [entry.name for entry in workspace.iterdir()] == [name]

    def test_missing_folder_is_reported_and_not_created(
        self, tmp_path: pathlib.Path, workspace: pathlib.Path
    ) -> None:
        result = _run(tmp_path, workspace, "workspace_git_status", {"repo_path": "no such"})
        assert not result.ok
        assert list(workspace.iterdir()) == []

    def test_shell_job_folder_keeps_spaces(
        self, tmp_path: pathlib.Path, workspace: pathlib.Path
    ) -> None:
        command = [sys.executable, "-c", "import os; print(os.getcwd())"]
        result = _run(
            tmp_path, workspace, "workspace_shell", {"command": command, "job_id": "my repo"}
        )
        assert result.ok, result.error
        assert result.output is not None
        assert result.output["stdout"].strip() == str(workspace / "my repo")

    @pytest.mark.parametrize("repo_path", ["..", "../..", "my repo/../..", "/tmp"])
    def test_traversal_is_still_blocked(
        self, tmp_path: pathlib.Path, workspace: pathlib.Path, repo_path: str
    ) -> None:
        for tool in GIT_TOOLS:
            result = _run(tmp_path, workspace, tool, {"repo_path": repo_path})
            assert result.error is not None
            assert result.error["code"] == "invalid_path"

    @pytest.mark.parametrize("job_id", ["../escape", "../../my repo", " .. ", ". ./x", "a/../../b"])
    def test_job_ids_cannot_leave_the_workspace(self, tmp_path: pathlib.Path, job_id: str) -> None:
        root = tmp_path / "ws"
        request = ExecutionRequest(
            job_id=job_id, command=(sys.executable, "-c", "import os; print(os.getcwd())")
        )
        result = LocalSandboxBackend(root).execute(request)
        assert pathlib.Path(result.stdout.strip()).parent == root

    def test_working_dir_cannot_leave_the_workspace(self, tmp_path: pathlib.Path) -> None:
        backend = LocalSandboxBackend(tmp_path / "ws")
        with pytest.raises(ValueError, match="escapes workspace root"):
            backend.execute(ExecutionRequest(job_id="x", command=("true",)), working_dir=tmp_path)


class _Bundle:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.close_calls = 0
        self.url = "about:blank"

    def get_page(self) -> _Bundle:
        return self

    def close(self) -> None:
        self.close_calls += 1
        if self.error is not None:
            raise self.error


class TestBrowserShutdown:
    @staticmethod
    def _with_browser(
        tmp_path: pathlib.Path, bundle: _Bundle
    ) -> tuple[Container, BrowserSessionManager]:
        container = _container(tmp_path, tmp_path / "ws")
        manager = BrowserSessionManager(
            BrowserConfig(profile_dir=tmp_path / "profile"), driver_factory=lambda _config: bundle
        )
        container.browser_manager = manager
        return container, manager

    def test_started_browser_is_closed_once(self, tmp_path: pathlib.Path) -> None:
        bundle = _Bundle()
        container, manager = self._with_browser(tmp_path, bundle)
        manager.get_page_state()
        assert manager.is_open
        container.close()
        container.close()
        assert bundle.close_calls == 1
        assert not manager.is_open

    def test_unused_browser_is_not_started(self, tmp_path: pathlib.Path) -> None:
        bundle = _Bundle()
        container, _ = self._with_browser(tmp_path, bundle)
        container.close()
        assert bundle.close_calls == 0
        assert not (tmp_path / "profile").exists()

    def test_browser_failure_still_closes_the_database(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        container, manager = self._with_browser(tmp_path, _Bundle(RuntimeError("crashed")))
        manager.get_page_state()
        closed: list[bool] = []
        close_database = container.uow.close

        def record_close() -> None:
            closed.append(True)
            close_database()

        monkeypatch.setattr(container.uow, "close", record_close)
        container.close()
        assert closed == [True]
