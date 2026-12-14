"""Error taxonomy shared by every module.

Errors carry a stable machine-readable ``code`` and an HTTP status hint so the
API layer can map them without importing module internals.  Domain errors
never contain stack traces or secrets.
"""

from __future__ import annotations

from typing import Any


class AgentCoreError(Exception):
    """Base class for all domain errors."""

    code: str = "internal_error"
    http_status: int = 500

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details: dict[str, Any] = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload


class ValidationError(AgentCoreError):
    """Input failed validation (shape, type, bounds)."""

    code = "validation_error"
    http_status = 400


class NotFoundError(AgentCoreError):
    """A referenced entity does not exist."""

    code = "not_found"
    http_status = 404


class ConflictError(AgentCoreError):
    """The request conflicts with existing state (duplicate id, conflicting version...)."""

    code = "conflict"
    http_status = 409


class InvalidTransitionError(ConflictError):
    """A lifecycle state transition is not permitted."""

    code = "invalid_transition"


class DuplicateExecutionError(ConflictError):
    """A task execution was already claimed; duplicate execution is prevented."""

    code = "duplicate_execution"


class PermissionDeniedError(AgentCoreError):
    """The agent is not granted the requested tool/capability (default-deny)."""

    code = "permission_denied"
    http_status = 403


class ToolNotFoundError(NotFoundError):
    code = "tool_not_found"


class ToolNotRegisteredError(NotFoundError):
    """A permission was requested for a tool that is not in the registry."""

    code = "tool_not_registered"


class ApprovalRequiredError(AgentCoreError):
    """The operation needs an operator approval before it may run."""

    code = "approval_required"
    http_status = 409


class ApprovalNotFoundError(NotFoundError):
    code = "approval_not_found"


class ApprovalRejectedError(AgentCoreError):
    """An approval was explicitly rejected by an operator."""

    code = "approval_rejected"
    http_status = 409


class ApprovalExpiredError(AgentCoreError):
    """An approval request expired before being decided."""

    code = "approval_expired"
    http_status = 409


class ToolExecutionError(AgentCoreError):
    """The tool executed and failed; details hold the structured tool error contract."""

    code = "tool_execution_failed"
    http_status = 502


class PersistenceError(AgentCoreError):
    code = "persistence_error"
    http_status = 500


class ConfigError(AgentCoreError):
    code = "config_error"
    http_status = 500


class AuthenticationError(AgentCoreError):
    code = "unauthorized"
    http_status = 401
