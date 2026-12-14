"""Agent Core — offline-first orchestration and goal-oriented reasoning.

Stdlib-only library covering orchestration, lifecycle, memory, tool
governance, multi-agent execution, API facade, persistence, provider
abstraction, security boundaries, concurrency, and configuration.

No real network calls are made by this package. Provider access is
abstracted behind :class:`agent_core.providers.Provider` and the
deterministic :class:`agent_core.providers.MockProvider` /
:class:`agent_core.providers.FakeTransport` used in tests.
"""

from agent_core.config import AgentConfig
from agent_core.errors import (
    AgentCoreError,
    AuthorizationError,
    CancellationError,
    ConfigurationError,
    NotFoundError,
    PersistenceError,
    PlanningError,
    ProviderError,
    StateError,
    TimeoutError,
    ValidationError,
)
from agent_core.orchestration import Orchestrator, Task, TaskStatus
from agent_core.agent import Agent, AgentState
from agent_core.memory import MemoryManager
from agent_core.tools import AuditEntry, Tool, ToolRegistry
from agent_core.multi_agent import Message, MultiAgentSystem
from agent_core.api import AgentAPI
from agent_core.persistence import FileStore
from agent_core.providers import FakeTransport, MockProvider, Provider, ProviderResponse
from agent_core.security import SecretRedactor, keys_match, validate_identifier, validate_input, validate_timeout
from agent_core.reasoning import (
    DecisionEngine,
    DecisionRecord,
    DependencyGraph,
    DeterministicPlanningStrategy,
    EvaluationCriteria,
    EvaluationResult,
    ExecutionStatus,
    Goal,
    GoalManager,
    GoalRunResult,
    GoalRunner,
    GoalStatus,
    Plan,
    PlanExecutionResult,
    PlanExecutor,
    PlanProposal,
    PlanValidation,
    PlanningContext,
    PlanningEngine,
    PlanningRequest,
    PlanningStrategy,
    ReasoningConfig,
    ScriptedPlanningStrategy,
    SelfEvaluator,
    TaskContext,
    TaskHandler,
    TaskOutcome,
    TaskRunStatus,
    TaskSpec,
)

__version__ = "0.1.0"
__all__ = [
    "AgentConfig",
    "AgentCoreError",
    "AuthorizationError",
    "CancellationError",
    "ConfigurationError",
    "NotFoundError",
    "PersistenceError",
    "PlanningError",
    "ProviderError",
    "StateError",
    "TimeoutError",
    "ValidationError",
    "Orchestrator",
    "Task",
    "TaskStatus",
    "Agent",
    "AgentState",
    "MemoryManager",
    "Tool",
    "AuditEntry",
    "ToolRegistry",
    "Message",
    "MultiAgentSystem",
    "AgentAPI",
    "FileStore",
    "MockProvider",
    "FakeTransport",
    "Provider",
    "ProviderResponse",
    "SecretRedactor",
    "keys_match",
    "validate_identifier",
    "validate_input",
    "validate_timeout",
    "ReasoningConfig",
    "DecisionEngine",
    "DecisionRecord",
    "DependencyGraph",
    "DeterministicPlanningStrategy",
    "EvaluationCriteria",
    "EvaluationResult",
    "ExecutionStatus",
    "Goal",
    "GoalManager",
    "GoalRunResult",
    "GoalRunner",
    "GoalStatus",
    "Plan",
    "PlanExecutionResult",
    "PlanExecutor",
    "PlanProposal",
    "PlanValidation",
    "PlanningContext",
    "PlanningEngine",
    "PlanningRequest",
    "PlanningStrategy",
    "ScriptedPlanningStrategy",
    "SelfEvaluator",
    "TaskContext",
    "TaskHandler",
    "TaskOutcome",
    "TaskRunStatus",
    "TaskSpec",
]
