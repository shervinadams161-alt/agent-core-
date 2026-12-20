"""Portable execution backends, browser session manager, and coding tools for Agent Core."""

from .backends import (
    DEFAULT_SAFE_ENV_KEYS,
    ColabBackend,
    DispatchFn,
    LocalSandboxBackend,
)
from .browser import (
    BrowserActionResult,
    BrowserConfig,
    BrowserSessionManager,
    DriverFactory,
)
from .coding_tools import (
    detect_installed_tools,
    git_diff,
    git_status,
    init_git_repo,
    resolve_workspace_path,
    run_shell,
)
from .interface import (
    BackendKind,
    ExecutionBackend,
    ExecutionRequest,
    ExecutionResult,
    ExecutionStatus,
    HostResources,
    ResourceRequirement,
    RoutingDecision,
)
from .probe import ProbeFn, ResourceProbe, parse_proc_meminfo
from .router import ExecutionRouter

__all__ = [
    "DEFAULT_SAFE_ENV_KEYS",
    "BackendKind",
    "BrowserActionResult",
    "BrowserConfig",
    "BrowserSessionManager",
    "ColabBackend",
    "DispatchFn",
    "DriverFactory",
    "ExecutionBackend",
    "ExecutionRequest",
    "ExecutionResult",
    "ExecutionRouter",
    "ExecutionStatus",
    "HostResources",
    "LocalSandboxBackend",
    "ProbeFn",
    "ResourceProbe",
    "ResourceRequirement",
    "RoutingDecision",
    "detect_installed_tools",
    "git_diff",
    "git_status",
    "init_git_repo",
    "parse_proc_meminfo",
    "resolve_workspace_path",
    "run_shell",
]
