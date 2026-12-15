"""Tool registry, tool contracts and safe built-in mock tools.

Tools never execute shell commands or touch the host filesystem/network.
Phase 1 ships deterministic, side-effect-free mock tools; real integrations
(for example the dev-environment sandbox API) arrive in later phases behind
the same :class:`~agent_core.tools.base.Tool` interface.
"""

from .base import RiskLevel, Tool, ToolContext, ToolError, ToolResult, ToolSpec
from .builtin import make_default_registry, register_builtin_tools
from .extensions import (
    ExtensionCapability,
    ExtensionHost,
    ExtensionManifest,
    ToolExtension,
)
from .governance import ToolGovernanceService
from .memory import MemoryRecallTool, MemoryRememberTool
from .registry import ToolRegistry
from .validation import validate_arguments

__all__ = [
    "ExtensionCapability",
    "ExtensionHost",
    "ExtensionManifest",
    "MemoryRecallTool",
    "MemoryRememberTool",
    "RiskLevel",
    "Tool",
    "ToolContext",
    "ToolError",
    "ToolExtension",
    "ToolGovernanceService",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "make_default_registry",
    "register_builtin_tools",
    "validate_arguments",
]
