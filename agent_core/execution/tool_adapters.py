"""Permission-gated ToolRegistry adapters for execution, coding, and browser tools."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..tools.base import RiskLevel, ToolContext, ToolResult, ToolSpec
from ..tools.registry import ToolRegistry
from .backends import LocalSandboxBackend
from .browser import BrowserSessionManager
from .coding_tools import git_diff, git_status, resolve_workspace_path, run_shell
from .router import ExecutionRouter

WORKSPACE_TOOL_NAMES: tuple[str, ...] = (
    "execution_probe",
    "workspace_git_status",
    "workspace_git_diff",
    "browser_state",
    "workspace_shell",
    "browser_open",
    "browser_click",
    "browser_fill",
    "browser_screenshot",
    "browser_human_takeover",
)


def _missing_browser_error(exc: BaseException) -> ToolResult:
    name = type(exc).__name__
    msg = str(exc) or name
    if isinstance(exc, ImportError) or "playwright" in msg.lower() or "chromium" in msg.lower():
        return ToolResult.failure(
            "browser_unavailable",
            "Playwright/Chromium is not installed in this environment.",
            error_type=name,
        )
    return ToolResult.failure("browser_error", msg, error_type=name)


class _ExecutionProbeTool:
    def __init__(self, router: ExecutionRouter) -> None:
        self._router = router
        self.spec = ToolSpec(
            name="execution_probe",
            description="Inspect host CPU, RAM, disk, and GPU availability.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            risk=RiskLevel.LOW,
            tags=("execution", "read_only"),
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        del arguments, context
        try:
            resources = self._router._probe.sample()
            return ToolResult.success(resources.to_dict())
        except Exception as exc:
            return ToolResult.failure("probe_failed", str(exc))


class _GitStatusTool:
    def __init__(self, workspace_root: Path) -> None:
        self._root = workspace_root.resolve()
        self.spec = ToolSpec(
            name="workspace_git_status",
            description="Return git status for a repository inside the workspace.",
            input_schema={
                "type": "object",
                "properties": {
                    "repo_path": {"type": "string", "description": "Relative repo path."},
                    "short": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
            risk=RiskLevel.LOW,
            tags=("workspace", "git", "read_only"),
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        del context
        rel = str(arguments.get("repo_path", ".")).strip() or "."
        try:
            target = resolve_workspace_path(self._root, rel)
            res = git_status(
                target,
                short=bool(arguments.get("short", True)),
                workspace_root=self._root,
            )
            return (
                ToolResult.success(res.to_dict())
                if res.ok
                else ToolResult.failure("git_status_failed", res.stderr or res.message)
            )
        except ValueError as exc:
            return ToolResult.failure("invalid_path", str(exc))


class _GitDiffTool:
    def __init__(self, workspace_root: Path) -> None:
        self._root = workspace_root.resolve()
        self.spec = ToolSpec(
            name="workspace_git_diff",
            description="Return git diff for a repository inside the workspace.",
            input_schema={
                "type": "object",
                "properties": {
                    "repo_path": {"type": "string", "description": "Relative repo path."},
                    "staged": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
            risk=RiskLevel.LOW,
            tags=("workspace", "git", "read_only"),
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        del context
        rel = str(arguments.get("repo_path", ".")).strip() or "."
        try:
            target = resolve_workspace_path(self._root, rel)
            res = git_diff(
                target,
                staged=bool(arguments.get("staged", False)),
                workspace_root=self._root,
            )
            return (
                ToolResult.success(res.to_dict())
                if res.ok
                else ToolResult.failure("git_diff_failed", res.stderr or res.message)
            )
        except ValueError as exc:
            return ToolResult.failure("invalid_path", str(exc))


class _WorkspaceShellTool:
    def __init__(self, workspace_root: Path) -> None:
        self._backend = LocalSandboxBackend(workspace_root)
        self.spec = ToolSpec(
            name="workspace_shell",
            description="Run a bounded command inside the workspace sandbox.",
            input_schema={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                    "job_id": {"type": "string"},
                    "timeout_seconds": {"type": "number"},
                },
                "required": ["command"],
                "additionalProperties": False,
            },
            sensitive=True,
            risk=RiskLevel.HIGH,
            tags=("workspace", "shell"),
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        del context
        raw_cmd = arguments.get("command")
        if not isinstance(raw_cmd, list) or not raw_cmd:
            return ToolResult.failure("invalid_command", "command must be a non-empty list")
        cmd = [str(x) for x in raw_cmd]
        job_id = str(arguments.get("job_id", "shell-cmd")).strip() or "shell-cmd"
        timeout = float(arguments.get("timeout_seconds", 30.0))
        res = run_shell(self._backend, cmd, job_id=job_id, timeout_seconds=timeout)
        if res.ok:
            return ToolResult.success(res.to_dict())
        return ToolResult.failure(
            f"shell_{res.status}",
            res.stderr or res.message,
            exit_code=res.exit_code,
            stdout=res.stdout,
        )


class _BrowserBaseTool:
    def __init__(self, manager: BrowserSessionManager | None) -> None:
        self._manager = manager

    def _require_manager(self) -> BrowserSessionManager | ToolResult:
        if self._manager is None:
            return ToolResult.failure(
                "browser_unavailable",
                "No BrowserSessionManager is configured for this runtime.",
            )
        return self._manager


class _BrowserStateTool(_BrowserBaseTool):
    def __init__(self, manager: BrowserSessionManager | None) -> None:
        super().__init__(manager)
        self.spec = ToolSpec(
            name="browser_state",
            description="Read the current URL, title, and profile path of the browser session.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            risk=RiskLevel.LOW,
            tags=("browser", "read_only"),
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        del arguments, context
        mgr = self._require_manager()
        if isinstance(mgr, ToolResult):
            return mgr
        try:
            res = mgr.get_page_state()
            return (
                ToolResult.success(res.to_dict())
                if res.ok
                else ToolResult.failure(res.status, res.message)
            )
        except Exception as exc:
            return _missing_browser_error(exc)


class _BrowserOpenTool(_BrowserBaseTool):
    def __init__(self, manager: BrowserSessionManager | None) -> None:
        super().__init__(manager)
        self.spec = ToolSpec(
            name="browser_open",
            description="Navigate the persistent browser to an allowed http/https URL.",
            input_schema={
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
                "additionalProperties": False,
            },
            risk=RiskLevel.HIGH,
            tags=("browser",),
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        del context
        mgr = self._require_manager()
        if isinstance(mgr, ToolResult):
            return mgr
        try:
            res = mgr.open_url(str(arguments.get("url", "")))
            return (
                ToolResult.success(res.to_dict())
                if res.ok
                else ToolResult.failure(res.status, res.message)
            )
        except Exception as exc:
            return _missing_browser_error(exc)


class _BrowserClickTool(_BrowserBaseTool):
    def __init__(self, manager: BrowserSessionManager | None) -> None:
        super().__init__(manager)
        self.spec = ToolSpec(
            name="browser_click",
            description="Click an element selector in the active browser page.",
            input_schema={
                "type": "object",
                "properties": {"selector": {"type": "string"}},
                "required": ["selector"],
                "additionalProperties": False,
            },
            risk=RiskLevel.HIGH,
            tags=("browser",),
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        del context
        mgr = self._require_manager()
        if isinstance(mgr, ToolResult):
            return mgr
        try:
            res = mgr.click(str(arguments.get("selector", "")))
            return (
                ToolResult.success(res.to_dict())
                if res.ok
                else ToolResult.failure(res.status, res.message)
            )
        except Exception as exc:
            return _missing_browser_error(exc)


class _BrowserFillTool(_BrowserBaseTool):
    def __init__(self, manager: BrowserSessionManager | None) -> None:
        super().__init__(manager)
        self.spec = ToolSpec(
            name="browser_fill",
            description="Fill an input field in the active browser page (supports redaction).",
            input_schema={
                "type": "object",
                "properties": {
                    "selector": {"type": "string"},
                    "value": {"type": "string"},
                    "sensitive": {"type": "boolean"},
                },
                "required": ["selector", "value"],
                "additionalProperties": False,
            },
            sensitive=True,
            risk=RiskLevel.HIGH,
            tags=("browser",),
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        del context
        mgr = self._require_manager()
        if isinstance(mgr, ToolResult):
            return mgr
        try:
            res = mgr.fill(
                str(arguments.get("selector", "")),
                str(arguments.get("value", "")),
                sensitive=bool(arguments.get("sensitive", False)),
            )
            return (
                ToolResult.success(res.to_dict())
                if res.ok
                else ToolResult.failure(res.status, res.message)
            )
        except Exception as exc:
            return _missing_browser_error(exc)


class _BrowserScreenshotTool(_BrowserBaseTool):
    def __init__(self, manager: BrowserSessionManager | None, workspace_root: Path) -> None:
        super().__init__(manager)
        self._root = workspace_root.resolve()
        self.spec = ToolSpec(
            name="browser_screenshot",
            description="Capture a screenshot saved strictly inside the workspace.",
            input_schema={
                "type": "object",
                "properties": {"relative_path": {"type": "string"}},
                "required": ["relative_path"],
                "additionalProperties": False,
            },
            risk=RiskLevel.HIGH,
            tags=("browser",),
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        del context
        mgr = self._require_manager()
        if isinstance(mgr, ToolResult):
            return mgr
        try:
            dest = resolve_workspace_path(self._root, str(arguments.get("relative_path", "")))
            res = mgr.screenshot(dest)
            return (
                ToolResult.success(res.to_dict())
                if res.ok
                else ToolResult.failure(res.status, res.message)
            )
        except ValueError as exc:
            return ToolResult.failure("invalid_path", str(exc))
        except Exception as exc:
            return _missing_browser_error(exc)


class _BrowserTakeoverTool(_BrowserBaseTool):
    def __init__(self, manager: BrowserSessionManager | None) -> None:
        super().__init__(manager)
        self.spec = ToolSpec(
            name="browser_human_takeover",
            description="Pause automation and return the noVNC URL for manual login/2FA.",
            input_schema={
                "type": "object",
                "properties": {"reason": {"type": "string"}},
                "required": ["reason"],
                "additionalProperties": False,
            },
            risk=RiskLevel.HIGH,
            tags=("browser", "hitl"),
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        del context
        mgr = self._require_manager()
        if isinstance(mgr, ToolResult):
            return mgr
        res = mgr.request_human_takeover(str(arguments.get("reason", "Manual action required")))
        return ToolResult.success(res.to_dict())


def register_workspace_tools(
    registry: ToolRegistry,
    *,
    execution_router: ExecutionRouter,
    workspace_root: Path,
    browser_manager: BrowserSessionManager | None = None,
) -> tuple[str, ...]:
    """Register all 10 workspace and browser tool adapters if not already present."""
    tools = (
        _ExecutionProbeTool(execution_router),
        _GitStatusTool(workspace_root),
        _GitDiffTool(workspace_root),
        _BrowserStateTool(browser_manager),
        _WorkspaceShellTool(workspace_root),
        _BrowserOpenTool(browser_manager),
        _BrowserClickTool(browser_manager),
        _BrowserFillTool(browser_manager),
        _BrowserScreenshotTool(browser_manager, workspace_root),
        _BrowserTakeoverTool(browser_manager),
    )
    registered: list[str] = []
    for tool in tools:
        if not registry.has(tool.spec.name):
            registry.register(tool)
            registered.append(tool.spec.name)
    return tuple(registered)


__all__ = ["WORKSPACE_TOOL_NAMES", "register_workspace_tools"]
