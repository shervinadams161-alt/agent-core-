"""Goal-oriented planning and reasoning core.

Planning, decision-making, evaluation and execution have explicit separate
contracts. Strategies are provider-independent; execution is adapted to the
existing Orchestrator and optional Agent lifecycle.
"""

from agent_core.reasoning.advanced import (
    ConfidenceAssessment,
    ConfidenceTracker,
    HierarchicalGoalPlanner,
    ModelBackedPlanningStrategy,
    ResourceBudget,
)
from agent_core.reasoning.completion import CompletionEvaluator
from agent_core.reasoning.config import ReasoningConfig
from agent_core.reasoning.decisions import DecisionEngine
from agent_core.reasoning.evaluation import Evaluator, SelfEvaluator
from agent_core.reasoning.execution import (
    PlanExecutionResult,
    PlanExecutor,
    TaskContext,
    TaskHandler,
)
from agent_core.reasoning.goals import GoalManager
from agent_core.reasoning.graph import DependencyGraph
from agent_core.reasoning.lifecycle import ReasoningDecisionModel, ReasoningLifecycleEngine
from agent_core.reasoning.lifecycle_models import (
    VALID_REASONING_TRANSITIONS,
    ClarificationCategory,
    ClarificationRequest,
    CompletionVerdict,
    EvidenceItem,
    NormalizedToolResult,
    ReasoningAction,
    ReasoningOutcome,
    ReasoningPlan,
    ReasoningSession,
    ReasoningState,
    ReasoningStep,
    ToolCallProposal,
    validate_reasoning_transition,
)
from agent_core.reasoning.model_adapter import ModelRouterDecisionModel
from agent_core.reasoning.models import (
    DecisionRecord,
    EvaluationCriteria,
    EvaluationResult,
    ExecutionStatus,
    Goal,
    GoalStatus,
    Plan,
    PlanningContext,
    PlanProposal,
    PlanValidation,
    TaskOutcome,
    TaskRunStatus,
    TaskSpec,
)
from agent_core.reasoning.planning import PlanningEngine, PlanningRequest, PlanningStrategy
from agent_core.reasoning.runner import GoalRunner, GoalRunResult
from agent_core.reasoning.service import ReasoningLifecycleService
from agent_core.reasoning.session_store import SqliteReasoningSessionStore
from agent_core.reasoning.strategies import DeterministicPlanningStrategy, ScriptedPlanningStrategy
from agent_core.reasoning.tool_feedback import ToolFeedbackExecutor

__all__ = [
    "VALID_REASONING_TRANSITIONS",
    "ClarificationCategory",
    "ClarificationRequest",
    "CompletionEvaluator",
    "CompletionVerdict",
    "ConfidenceAssessment",
    "ConfidenceTracker",
    "DecisionEngine",
    "DecisionRecord",
    "DependencyGraph",
    "DeterministicPlanningStrategy",
    "EvaluationCriteria",
    "EvaluationResult",
    "Evaluator",
    "EvidenceItem",
    "ExecutionStatus",
    "Goal",
    "GoalManager",
    "GoalRunResult",
    "GoalRunner",
    "GoalStatus",
    "HierarchicalGoalPlanner",
    "ModelBackedPlanningStrategy",
    "ModelRouterDecisionModel",
    "NormalizedToolResult",
    "Plan",
    "PlanExecutionResult",
    "PlanExecutor",
    "PlanProposal",
    "PlanValidation",
    "PlanningContext",
    "PlanningEngine",
    "PlanningRequest",
    "PlanningStrategy",
    "ReasoningAction",
    "ReasoningConfig",
    "ReasoningDecisionModel",
    "ReasoningLifecycleEngine",
    "ReasoningLifecycleService",
    "ReasoningOutcome",
    "ReasoningPlan",
    "ReasoningSession",
    "ReasoningState",
    "ReasoningStep",
    "ResourceBudget",
    "ScriptedPlanningStrategy",
    "SelfEvaluator",
    "SqliteReasoningSessionStore",
    "TaskContext",
    "TaskHandler",
    "TaskOutcome",
    "TaskRunStatus",
    "TaskSpec",
    "ToolCallProposal",
    "ToolFeedbackExecutor",
    "validate_reasoning_transition",
]
