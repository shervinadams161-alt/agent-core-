"""Safe workspace-pinned coding and Git helpers reusing LocalSandboxBackend."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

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
    backend = LocalSandboxBackend(target.parent)
    return backend.execute(
        ExecutionRequest(
            job_id=target.name,
            command=("git", "init"),
            timeout_seconds=timeout_seconds,
        )
    )


def git_status(
    repo_dir: str | Path,
    *,
    short: bool = True,
    timeout_seconds: float = 15.0,
) -> ExecutionResult:
    """Return ``git status`` for ``repo_dir``."""
    target = Path(repo_dir).resolve()
    backend = LocalSandboxBackend(target.parent)
    cmd = ("git", "status", "--short") if short else ("git", "status")
    return backend.execute(
        ExecutionRequest(
            job_id=target.name,
            command=cmd,
            timeout_seconds=timeout_seconds,
        )
    )


def git_diff(
    repo_dir: str | Path,
    *,
    staged: bool = False,
    timeout_seconds: float = 15.0,
) -> ExecutionResult:
    """Return ``git diff`` for ``repo_dir``."""
    target = Path(repo_dir).resolve()
    backend = LocalSandboxBackend(target.parent)
    cmd = ("git", "diff", "--cached") if staged else ("git", "diff")
    return backend.execute(
        ExecutionRequest(
            job_id=target.name,
            command=cmd,
            timeout_seconds=timeout_seconds,
        )
    )


__all__ = [
    "detect_installed_tools",
    "git_diff",
    "git_status",
    "init_git_repo",
    "resolve_workspace_path",
    "run_shell",
]
