"""Permission policy: default-deny tool grants, sensitive-tool approvals.

An agent may only use tools that are explicitly granted in its definition.
Only the operator (never the agent) can change grants; the agent HTTP surface
exposes no endpoint that mutates its own permissions.  Sensitive tools require
an operator approval bound to the exact invocation arguments.
"""

from .policy import (
    ApprovalDecision,
    PermissionDecision,
    PermissionPolicy,
    arguments_equal,
    check_tool_permission,
)

__all__ = [
    "ApprovalDecision",
    "PermissionDecision",
    "PermissionPolicy",
    "arguments_equal",
    "check_tool_permission",
]
