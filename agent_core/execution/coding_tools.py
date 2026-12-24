"""Safe workspace-pinned coding and Git helpers reusing LocalSandboxBackend."""

from __future__ import annotations

import shutil
from pathlib import Path

from .backends import LocalSandboxBackend
from .interface import ExecutionRequest, ExecutionResult


def detect_installed_tools() -> dict[str, str | None]:
    """Detect coding and desktop binaries available on PATH."""
    tools = (
        "python3",
        "git",
        "node",
        "npm",
        "curl",
        "xvfb-run",
        "fluxbox",
        "x11vnc",
        "websockify",
    )
    return {name: shutil.which(name) for name in tools}


def resolve_workspace_path(workspace_root: str | Path, relative_path: str | Path) -> Path:
    """Resolve ``relative_path`` strictly inside ``workspace_root`` (blocks traversal)."""
    root = Path(workspace_root).resolve()
    rel = Path(relative_path)
    if rel.is_absolute():
        raise ValueError(f"absolute paths are not allowed: {relative_path}")
    resolved = (root / rel).resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError(f"path escapes workspace root: {relative_path}")
    return resolved


def run_shell(
    backend: LocalSandboxBackend,
    command: tuple[str, ...] | list[str],
    *,
    job_id: str = "coding-cmd",
    timeout_seconds: float = 30.0,
    env: dict[str, str] | None = None,
    allowed_env_keys: tuple[str, ...] = (),
) -> ExecutionResult:
    """Execute a bounded command inside ``LocalSandboxBackend`` with safe env filtering."""
    return backend.execute(
        ExecutionRequest(
            job_id=job_id,
            command=tuple(command),
            timeout_seconds=timeout_seconds,
            env=env or {},
            allowed_env_keys=allowed_env_keys,
        )
    )


def init_git_repo(
    repo_dir: str | Path,
    *,
    timeout_seconds: float = 15.0,
) -> ExecutionResult:
    """Initialize a Git repository inside ``repo_dir``."""
    target = Path(repo_dir).resolve()
    target.mkdir(parents=True, exist_ok=True)
    return LocalSandboxBackend(target).execute(
        ExecutionRequest(
            job_id=target.name or "git",
            command=("git", "init"),
            timeout_seconds=timeout_seconds,
        ),
        working_dir=target,
    )


def _run_git_read(
    repo_dir: str | Path,
    command: tuple[str, ...],
    *,
    workspace_root: str | Path | None,
    timeout_seconds: float,
) -> ExecutionResult:
    """Run a read-only Git command without reading a repository outside the boundary.

    Git normally searches parent directories for a repository. The ceiling stops that
    search at the boundary, and the ``rev-parse`` check then confirms what Git found,
    because a ``.git`` file or ``core.worktree`` can also point somewhere else.
    """
    target = Path(repo_dir).resolve()
    boundary = target if workspace_root is None else Path(workspace_root).resolve()

    def refuse(message: str) -> ExecutionResult:
        return ExecutionResult(
            job_id=target.name or "git",
            backend="local",
            status="failed",
            exit_code=None,
            stderr=message,
            message=message,
        )

    if not target.is_relative_to(boundary):
        return refuse("repository path is outside the workspace")
    if not target.is_dir():
        return refuse("repository path is not an existing directory")

    backend = LocalSandboxBackend(target)

    def run(cmd: tuple[str, ...]) -> ExecutionResult:
        return backend.execute(
            ExecutionRequest(
                job_id=target.name or "git",
                command=cmd,
                timeout_seconds=timeout_seconds,
                env={"GIT_CEILING_DIRECTORIES": str(boundary.parent)},
            ),
            working_dir=target,
        )

    found = run(("git", "rev-parse", "--show-toplevel", "--absolute-git-dir"))
    if not found.ok:
        return found
    locations = found.stdout.splitlines()
    if len(locations) != 2 or not all(
        Path(location).resolve().is_relative_to(boundary) for location in locations
    ):
        return refuse("not a git repository inside the workspace")
    return run(command)


def git_status(
    repo_dir: str | Path,
    *,
    short: bool = True,
    timeout_seconds: float = 15.0,
    workspace_root: str | Path | None = None,
) -> ExecutionResult:
    """Return ``git status`` for ``repo_dir``.

    The repository must lie inside ``workspace_root``; without one, ``repo_dir`` itself
    must be the repository.
    """
    return _run_git_read(
        repo_dir,
        ("git", "status", "--short") if short else ("git", "status"),
        workspace_root=workspace_root,
        timeout_seconds=timeout_seconds,
    )


def git_diff(
    repo_dir: str | Path,
    *,
    staged: bool = False,
    timeout_seconds: float = 15.0,
    workspace_root: str | Path | None = None,
) -> ExecutionResult:
    """Return ``git diff`` for ``repo_dir``, with the same boundary as :func:`git_status`."""
    return _run_git_read(
        repo_dir,
        ("git", "diff", "--cached") if staged else ("git", "diff"),
        workspace_root=workspace_root,
        timeout_seconds=timeout_seconds,
    )


__all__ = [
    "detect_installed_tools",
    "git_diff",
    "git_status",
    "init_git_repo",
    "resolve_workspace_path",
    "run_shell",
]
