"""Error taxonomy (Scope K).

Agent Core exceptions derive from AgentCoreError so callers can catch
broadly or narrowly. Exception text is not a secrets-safe channel: provider
and tool integrations can produce their own messages. API and task boundaries
apply best-effort SecretRedactor handling, but callers must still avoid
logging raw prompts, results, credentials, or arbitrary third-party errors.
"""


class AgentCoreError(Exception):
    """Base class for all Agent Core errors."""


class ConfigurationError(AgentCoreError):
    """Invalid or unsafe configuration."""


class ValidationError(AgentCoreError):
    """Caller supplied invalid input."""


class NotFoundError(AgentCoreError):
    """Requested entity does not exist."""


class AuthorizationError(AgentCoreError):
    """Caller lacks permission for the requested action."""


class ProviderError(AgentCoreError):
    """Provider / transport failure."""


class TimeoutError(AgentCoreError):
    """Operation exceeded its deadline."""


class CancellationError(AgentCoreError):
    """Operation was cancelled by the caller."""


class StateError(AgentCoreError):
    """Invalid lifecycle state transition."""


class PlanningError(AgentCoreError):
    """No valid, constraint-satisfying plan could be produced."""


class PersistenceError(AgentCoreError):
    """Persistence layer failure (corrupt data, IO error)."""


class MemoryConflictError(AgentCoreError):
    """A memory write conflicted with an existing version or fact."""
