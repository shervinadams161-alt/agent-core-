"""Goal-oriented planning and reasoning core.

Planning, decision-making, evaluation and execution have explicit separate
contracts. Strategies are provider-independent; execution is adapted to the
existing Orchestrator and optional Agent lifecycle.
"""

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
    PlanProposal,
    PlanValidation,
    PlanningContext,
    TaskOutcome,
    TaskRunStatus,
    TaskSpec,
)
from agent_core.reasoning.planning import PlanningEngine, PlanningRequest, PlanningStrategy
from agent_core.reasoning.runner import GoalRunResult, GoalRunner
from agent_core.reasoning.strategies import DeterministicPlanningStrategy, ScriptedPlanningStrategy

__all__ = [
    "ReasoningConfig",
    "DecisionEngine",
    "Evaluator",
    "SelfEvaluator",
    "PlanExecutionResult",
    "PlanExecutor",
    "TaskContext",
    "TaskHandler",
    "GoalManager",
    "DependencyGraph",
    "DecisionRecord",
    "EvaluationCriteria",
    "EvaluationResult",
    "ExecutionStatus",
    "Goal",
    "GoalStatus",
    "Plan",
    "PlanProposal",
    "PlanValidation",
    "PlanningContext",
    "TaskOutcome",
    "TaskRunStatus",
    "TaskSpec",
    "PlanningEngine",
    "PlanningRequest",
    "PlanningStrategy",
    "GoalRunResult",
    "GoalRunner",
    "DeterministicPlanningStrategy",
    "ScriptedPlanningStrategy",
]
