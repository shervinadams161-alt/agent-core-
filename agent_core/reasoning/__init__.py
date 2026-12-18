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
from agent_core.reasoning.strategies import DeterministicPlanningStrategy, ScriptedPlanningStrategy

__all__ = [
    "ConfidenceAssessment",
    "ConfidenceTracker",
    "DecisionEngine",
    "DecisionRecord",
    "DependencyGraph",
    "DeterministicPlanningStrategy",
    "EvaluationCriteria",
    "EvaluationResult",
    "Evaluator",
    "ExecutionStatus",
    "Goal",
    "GoalManager",
    "GoalRunResult",
    "GoalRunner",
    "GoalStatus",
    "HierarchicalGoalPlanner",
    "ModelBackedPlanningStrategy",
    "Plan",
    "PlanExecutionResult",
    "PlanExecutor",
    "PlanProposal",
    "PlanValidation",
    "PlanningContext",
    "PlanningEngine",
    "PlanningRequest",
    "PlanningStrategy",
    "ReasoningConfig",
    "ResourceBudget",
    "ScriptedPlanningStrategy",
    "SelfEvaluator",
    "TaskContext",
    "TaskHandler",
    "TaskOutcome",
    "TaskRunStatus",
    "TaskSpec",
]
