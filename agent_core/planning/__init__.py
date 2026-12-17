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

from agent_core.planning.execution import PlanExecutor
from agent_core.planning.planner import (
    DeterministicPlanner,
    ModelPlanner,
    PlanProposal,
    plan_with_repair,
)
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
    "DeterministicPlanner",
    "ModelPlanner",
    "PlanExecutor",
    "PlanProposal",
    "PlanRecord",
    "PlanRevisionSummary",
    "PlanStatus",
    "PlanStep",
    "PlanVerifier",
    "PlanningService",
    "SqlitePlanStore",
    "VerificationIssue",
    "VerificationReport",
    "parse_plan_steps",
    "plan_with_repair",
]
