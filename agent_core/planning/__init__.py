"""Multi-step planning engine: verified DAG plans executed on the task runtime.

A plan is a bounded list of tool steps with dependencies and programmatic
post-condition gates, produced by a deterministic planner or a model, checked
by a deterministic verifier, persisted in SQLite (migration v8, ``plans``) and
executed by compiling it 1:1 to the canonical tool-plan task contract.  The
step gates (:mod:`agent_core.tasks.step_gates`) are evaluated by the runtime
after each step succeeds and before the step is checkpointed.

Modules
-------

* :mod:`agent_core.planning.spec` — contracts: ``PlanStep``, ``PlanRecord``,
  ``PlanStatus``, verification report/issues, step-array parsing, limits;
* :mod:`agent_core.planning.verifier` — deterministic ``PlanVerifier``;
* :mod:`agent_core.planning.planner` — ``DeterministicPlanner``,
  ``ModelPlanner`` and the bounded verification/repair loop;
* :mod:`agent_core.planning.store` — ``SqlitePlanStore``;
* :mod:`agent_core.planning.execution` — ``PlanExecutor`` (task materialization
  and runtime execution);
* :mod:`agent_core.planning.service` — ``PlanningService`` (the entry point).

No new environment variables: the limits are constants in
:mod:`agent_core.planning.spec`.
"""

from __future__ import annotations

from agent_core.planning.budget import (
    BudgetUsage,
    PlanBudget,
    budget_from_record,
    usage_from_invocations,
    usage_from_model_usage,
)
from agent_core.planning.dag_executor import DagPlanExecutor, step_task_id
from agent_core.planning.evaluation import (
    EvaluationCheck,
    PlanEvaluation,
    evaluate_plan,
    evaluate_task_steps,
)
from agent_core.planning.execution import PlanExecutor, plan_task_id
from agent_core.planning.goal import GoalAssessment, GoalSpec, assess_goal, understand_goal
from agent_core.planning.graph import CriticalPath, PlanGraph, analyze_steps
from agent_core.planning.limits import PlanningLimits
from agent_core.planning.planner import (
    DeterministicPlanner,
    ModelPlanner,
    PlanProposal,
    plan_with_repair,
)
from agent_core.planning.replanning import PlanReplanner, ReplanGenerator
from agent_core.planning.service import (
    STRATEGY_AUTO,
    STRATEGY_DETERMINISTIC,
    STRATEGY_MODEL,
    PlanningService,
)
from agent_core.planning.spec import (
    ACTIVE_PLAN_STATUSES,
    MAX_PLAN_REVISIONS,
    MAX_PLAN_STEPS,
    MAX_REPAIR_ATTEMPTS,
    TERMINAL_PLAN_STATUSES,
    VALID_STRATEGIES,
    PlanRecord,
    PlanRevisionSummary,
    PlanStatus,
    PlanStep,
    VerificationIssue,
    VerificationReport,
    parse_plan_steps,
)
from agent_core.planning.store import SqlitePlanStore
from agent_core.planning.verifier import PlanVerifier

__all__ = [
    "ACTIVE_PLAN_STATUSES",
    "MAX_PLAN_REVISIONS",
    "MAX_PLAN_STEPS",
    "MAX_REPAIR_ATTEMPTS",
    "STRATEGY_AUTO",
    "STRATEGY_DETERMINISTIC",
    "STRATEGY_MODEL",
    "TERMINAL_PLAN_STATUSES",
    "VALID_STRATEGIES",
    "BudgetUsage",
    "CriticalPath",
    "DagPlanExecutor",
    "DeterministicPlanner",
    "EvaluationCheck",
    "GoalAssessment",
    "GoalSpec",
    "ModelPlanner",
    "PlanBudget",
    "PlanEvaluation",
    "PlanExecutor",
    "PlanGraph",
    "PlanProposal",
    "PlanRecord",
    "PlanReplanner",
    "PlanRevisionSummary",
    "PlanStatus",
    "PlanStep",
    "PlanVerifier",
    "PlanningLimits",
    "PlanningService",
    "ReplanGenerator",
    "SqlitePlanStore",
    "VerificationIssue",
    "VerificationReport",
    "analyze_steps",
    "assess_goal",
    "budget_from_record",
    "evaluate_plan",
    "evaluate_task_steps",
    "parse_plan_steps",
    "plan_task_id",
    "plan_with_repair",
    "step_task_id",
    "understand_goal",
    "usage_from_invocations",
    "usage_from_model_usage",
]
