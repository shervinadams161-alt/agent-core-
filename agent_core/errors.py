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
        # Optional internal accounting metadata (for example provider spend
        # for a planning call whose document failed validation).
        self.usage: Any | None = None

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


class AgentBusyError(ConflictError):
    """The agent already runs as many tasks as its concurrency limit allows."""

    code = "agent_busy"


class PermissionDeniedError(AgentCoreError):
    """The agent is not granted the requested tool/capability (default-deny)."""

    code = "permission_denied"
    http_status = 403


class ToolNotFoundError(NotFoundError):
    code = "tool_not_found"


class ToolNotRegisteredError(NotFoundError):
    """A permission was requested for a tool that is not in the registry."""

    code = "tool_not_registered"


class ToolDisabledError(ConflictError):
    """The tool exists but is disabled: it cannot be executed or newly granted."""

    code = "tool_disabled"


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


class DependenciesUnsatisfiedError(ConflictError):
    """The task cannot run because a task it depends on has not succeeded."""

    code = "dependencies_unsatisfied"


class TaskNotRunnableError(ConflictError):
    """The task is not runnable yet (for example scheduled for a later time)."""

    code = "task_not_runnable"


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


# --- Model provider / routing errors ------------------------------------------


class ProviderError(AgentCoreError):
    """Base class for normalized provider failures.

    The normalized error keeps the underlying cause visible: ``details`` carries
    the provider name, upstream error code, upstream HTTP status and a sanitized
    cause message.  Never include credentials or request headers in any field.
    """

    code = "provider_error"
    http_status = 502
    classification = "provider_error"
    retryable = False
    fallback_eligible = False

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        upstream_code: str | None = None,
        upstream_status: int | None = None,
        retry_after_seconds: float | None = None,
        cause: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        merged: dict[str, Any] = dict(details or {})
        if provider is not None:
            merged["provider"] = provider
        if upstream_code is not None:
            merged["upstream_code"] = upstream_code
        if upstream_status is not None:
            merged["upstream_status"] = upstream_status
        if retry_after_seconds is not None:
            merged["retry_after_seconds"] = retry_after_seconds
        if cause is not None:
            merged["cause"] = cause
        merged["classification"] = self.classification
        merged["retryable"] = self.retryable
        super().__init__(message, details=merged)
        self.provider = provider
        self.upstream_status = upstream_status
        self.retry_after_seconds = retry_after_seconds


class ProviderAuthenticationError(ProviderError):
    """The provider rejected the credentials (bad/missing/revoked API key)."""

    code = "provider_authentication_failed"
    classification = "authentication"
    retryable = False
    fallback_eligible = True


class ProviderRateLimitError(ProviderError):
    """The provider rate-limited the request; retry after a delay."""

    code = "provider_rate_limited"
    classification = "rate_limit"
    retryable = True
    fallback_eligible = True


class ProviderTimeoutError(ProviderError):
    """The provider did not answer within the configured timeout."""

    code = "provider_timeout"
    classification = "timeout"
    retryable = True
    fallback_eligible = True


class ProviderUnavailableError(ProviderError):
    """The provider is unreachable or reported an internal/overloaded error."""

    code = "provider_unavailable"
    classification = "unavailable"
    retryable = True
    fallback_eligible = True


class ProviderInvalidResponseError(ProviderError):
    """The provider answered with a payload that does not match the contract."""

    code = "provider_invalid_response"
    classification = "invalid_response"
    retryable = False
    fallback_eligible = True


class ProviderInvalidRequestError(ProviderError):
    """The provider rejected the request itself (e.g. unknown model, bad shape)."""

    code = "provider_invalid_request"
    classification = "invalid_request"
    retryable = False
    fallback_eligible = False


class ProviderStreamError(ProviderError):
    """A streaming response failed after partial output was already produced.

    Streaming failures are never retried automatically once a chunk was
    delivered, so partial output cannot be silently duplicated.
    """

    code = "provider_stream_interrupted"
    classification = "stream_interrupted"
    retryable = False
    fallback_eligible = False


class ContextOverflowError(AgentCoreError):
    """The conversation cannot fit in the model context window."""

    code = "context_overflow"
    http_status = 400


class UnsupportedCapabilityError(AgentCoreError):
    """The request needs a capability the selected model/provider lacks."""

    code = "unsupported_capability"
    http_status = 409


class NoCompatibleProviderError(AgentCoreError):
    """No registered, available, capable provider/model can serve the request."""

    code = "no_compatible_provider"
    http_status = 409

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message, details=details)


class ProviderNotFoundError(NotFoundError):
    """A provider name was not registered in the registry."""

    code = "provider_not_found"


class PlanningError(AgentCoreError):
    """Planning, validation, or reasoning execution failed."""

    code = "planning_error"
    http_status = 422


class PlanInvalidError(AgentCoreError):
    """A proposed multi-step plan failed deterministic verification.

    ``details`` carries every verification issue (``issues``), how many
    generation attempts were made (``attempts``) and the per-attempt
    ``transcript``; ``provider`` / ``model`` name the model that produced the
    last candidate, when one was used.  The plan engine never executes or
    persists an unverified plan: this error is the typed outcome of a
    candidate that could not be repaired within its budget.
    """

    code = "plan_invalid"
    http_status = 422

    def __init__(
        self,
        message: str,
        *,
        issues: tuple[Any, ...] = (),
        attempts: int = 1,
        transcript: tuple[dict[str, Any], ...] = (),
        provider: str | None = None,
        model: str | None = None,
        usage: Any | None = None,
    ) -> None:
        serialized = [
            issue.to_dict() if hasattr(issue, "to_dict") else dict(issue) for issue in issues
        ]
        details: dict[str, Any] = {
            "issues": serialized,
            "attempts": attempts,
            "transcript": [dict(entry) for entry in transcript],
        }
        if provider is not None:
            details["provider"] = provider
        if model is not None:
            details["model"] = model
        super().__init__(message, details=details)
        # Provider spend is internal accounting metadata.  It is deliberately
        # not part of the public error document, but the planner can recover
        # it when an automatic fallback still produces a persistable plan.
        self.usage = usage


class DelegationError(AgentCoreError):
    """Multi-agent delegation or coordination policy rejected the action."""

    code = "delegation_error"
    http_status = 403


class BudgetExceededError(AgentCoreError):
    """Model token or cost budget has been exhausted."""

    code = "budget_exceeded"
    http_status = 429


class CircuitOpenError(AgentCoreError):
    """Provider or tool circuit breaker is open."""

    code = "circuit_open"
    http_status = 503


class ConfigurationError(AgentCoreError):
    """Invalid or inconsistent runtime configuration."""

    code = "configuration_error"
    http_status = 500
