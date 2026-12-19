"""The planning service: propose → verify → persist → execute → revise.

:class:`PlanningService` is the single entry point for multi-step plans.  It
owns the plan lifecycle and never bypasses deterministic verification:

* :meth:`propose` turns a goal into a verified :class:`PlanProposal`
  (deterministic decomposition, an explicit step list, or a model-generated
  JSON plan repaired within a bounded budget — see :mod:`.planner`);
* :meth:`create_plan` persists revision 1 of a verified plan and emits
  ``plan.created``;
* :meth:`revise_plan` produces a new revision after feedback or a failed
  execution, bounded by ``MAX_PLAN_REVISIONS``;
* :meth:`execute_plan` hands the plan to :class:`~.execution.PlanExecutor`
  (canonical task + runtime);
* :meth:`cancel_plan` cancels an active plan and its task.

Authorization, ownership and HTTP mapping are the API layer's job; the
service raises typed domain errors (:class:`~agent_core.errors.ValidationError`,
:class:`~agent_core.errors.NotFoundError`, :class:`~agent_core.errors.ConflictError`,
:class:`~agent_core.errors.PlanInvalidError`, :class:`~agent_core.errors.ConfigurationError`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import timedelta as _timedelta
from typing import Any

from ..agents.service import AgentService
from ..clock import Clock, SystemClock
from ..errors import (
    AgentCoreError,
    ConfigurationError,
    ConflictError,
    NoCompatibleProviderError,
    NotFoundError,
    PlanInvalidError,
    ProviderError,
    ValidationError,
)
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..ids import plan_id as new_plan_id
from ..models import Agent, AgentStatus, TaskStatus
from ..multi_agent.decision import DecisionPolicy
from ..multi_agent.durable import MissionStatus
from ..multi_agent.review import ReviewPolicy
from ..observability.logging import JsonLogger, get_logger
from ..providers.router import ModelRouter
from ..runtime.base import ExecutionReport
from ..tools.registry import ToolRegistry
from .budget import BudgetUsage, usage_from_invocations
from .dag_executor import step_task_id
from .execution import PlanExecutor, plan_task_id
from .goal import understand_goal
from .graph import PlanGraph
from .limits import PlanningLimits
from .planner import (
    DeterministicPlanner,
    ModelPlanner,
    PlanProposal,
    plan_with_repair,
)
from .replanning import PlanReplanner, ReplanGenerator
from .spec import (
    DAG_EXECUTION_MODES,
    EXECUTION_MODES,
    MAX_FEEDBACK_LENGTH,
    MAX_GOAL_LENGTH,
    MAX_PLAN_REVISIONS,
    MAX_REPAIR_ATTEMPTS,
    TERMINAL_PLAN_STATUSES,
    TERMINAL_STEP_RUN_STATUSES,
    VALID_STRATEGIES,
    PlanRecord,
    PlanRevisionSummary,
    PlanStatus,
    PlanStep,
    StepRunStatus,
    VerificationIssue,
    VerificationReport,
)
from .store import SqlitePlanStore
from .verifier import PlanVerifier

STRATEGY_AUTO = "auto"
STRATEGY_DETERMINISTIC = "deterministic"
STRATEGY_MODEL = "model"


class PlanningService:
    """Create, revise, execute and cancel verified multi-step plans."""

    def __init__(
        self,
        *,
        store: SqlitePlanStore,
        registry: ToolRegistry,
        events: EventBus,
        router: ModelRouter | None = None,
        agents: AgentService | None = None,
        executor: PlanExecutor | None = None,
        clock: Clock | None = None,
        logger: JsonLogger | None = None,
        max_repair_attempts: int = MAX_REPAIR_ATTEMPTS,
        max_revisions: int = MAX_PLAN_REVISIONS,
        model_max_output_tokens: int = 2048,
        model_timeout_seconds: float | None = None,
        limits: PlanningLimits | None = None,
        budget_ledger: Any | None = None,
        model_invocations: Any | None = None,
    ) -> None:
        self._store = store
        self._registry = registry
        self._events = events
        self._router = router
        self._agents = agents
        self._executor = executor
        self._clock = clock or SystemClock()
        self._log = logger or get_logger("agent_core.planning")
        self._max_repair_attempts = max(0, int(max_repair_attempts))
        self._max_revisions = max(0, int(max_revisions))
        self._model_max_output_tokens = int(model_max_output_tokens)
        self._model_timeout_seconds = model_timeout_seconds
        self._limits = limits or PlanningLimits()
        self._budget_ledger = budget_ledger
        self._model_invocations = model_invocations

    # -- wiring ----------------------------------------------------------------

    def set_executor(self, executor: PlanExecutor) -> None:
        self._executor = executor

    @property
    def store(self) -> SqlitePlanStore:
        return self._store

    @property
    def verifier(self) -> PlanVerifier:
        return PlanVerifier.from_registry(self._registry)

    # -- planning --------------------------------------------------------------

    def _agent_for(self, agent_id: str | None) -> Agent | None:
        if agent_id is None or self._agents is None:
            return None
        return self._agents.get(agent_id)

    def _deterministic(
        self,
        goal: str,
        *,
        steps: Sequence[Mapping[str, Any]] | None,
        rationale: str | None,
    ) -> PlanProposal:
        planner = DeterministicPlanner()
        proposal = planner.propose(goal, steps=steps, rationale=rationale)
        return proposal

    def _model(
        self,
        goal: str,
        *,
        agent: Agent | None,
        feedback: str | None,
        prior_steps: tuple[PlanStep, ...] | None,
        provider: str | None,
        model: str | None,
        allow_delegation: bool = False,
        execution_mode: str = "sequential",
        owner_agent_id: str | None = None,
        goal_context: str | None = None,
    ) -> PlanProposal:
        if self._router is None:
            raise ConfigurationError("model router is not configured")
        planner = ModelPlanner(
            self._router,
            self._registry,
            provider=provider,
            model=model,
            max_output_tokens=self._model_max_output_tokens,
            timeout_seconds=self._model_timeout_seconds,
        )
        allowed = agent.allowed_tools if agent is not None else None
        if allow_delegation and self._agents is not None:
            # The planner may propose a worker step, but only with an explicit
            # capability/agent target that target-aware verification proves.
            allowed = None
        goal_text = goal
        if goal_context:
            goal_text = f"{goal_text}\n\nStructured goal context:\n{goal_context}"
        if feedback:
            goal_text = f"{goal_text}\n\nFeedback for this revision:\n{feedback}"
        delegation_context: str | None = None
        if allow_delegation and self._agents is not None:
            import json

            targets = [
                {
                    "agent_id": candidate.id,
                    "name": candidate.name,
                    "capabilities": sorted(candidate.capabilities),
                    "tools": sorted(candidate.allowed_tools),
                }
                for candidate in self._agents.list(limit=500)
                if candidate.status
                not in (AgentStatus.ARCHIVED, AgentStatus.SUSPENDED, AgentStatus.FAILED)
            ]
            if targets:
                delegation_context = (
                    "Delegation targets (choose capability OR agent_id on a step "
                    "when the primary agent cannot run the tool):\n"
                    + json.dumps(targets, sort_keys=True)
                )

        def generator(
            issues: Sequence[Any], previous: Sequence[PlanStep] | None
        ) -> tuple[tuple[PlanStep, ...], str, dict[str, Any]]:
            return planner.generate(
                goal_text,
                agent_allowed=allowed,
                prior_issues=issues,
                prior_steps=previous if previous is not None else prior_steps,
                delegation_context=delegation_context,
            )

        return plan_with_repair(
            goal=goal,
            generator=generator,
            verifier=PlanVerifier.from_registry(self._registry),
            agent=agent,
            max_repair_attempts=self._max_repair_attempts,
            strategy=STRATEGY_MODEL,
            verify_steps=lambda steps: self._verify_targets_report(
                steps,
                agent=agent,
                execution_mode=execution_mode,
                allow_delegation=allow_delegation,
                owner_agent_id=owner_agent_id,
            ),
        )

    @staticmethod
    def _goal_context(understanding: Any, criteria: Sequence[Mapping[str, Any]] | None) -> str:
        """Compact structured context appended to model planning prompts."""
        import json

        payload = {
            "constraints": list(understanding.constraints),
            "success_criteria": list(understanding.success_criteria),
            "assumptions": list(understanding.assumptions),
            "context": dict(understanding.context),
            "assessment": (
                understanding.assessment.to_dict() if understanding.assessment is not None else None
            ),
        }
        if criteria:
            payload["success_criteria_checks"] = [dict(item) for item in criteria]
        return json.dumps(payload, sort_keys=True, default=str)

    @staticmethod
    def _stored_goal_context(plan: PlanRecord) -> str:
        import json

        spec = plan.goal_spec or {}
        payload = {
            key: spec.get(key)
            for key in (
                "constraints",
                "success_criteria",
                "assumptions",
                "context",
                "assessment",
                "success_criteria_checks",
            )
            if spec.get(key)
        }
        return json.dumps(payload, sort_keys=True, default=str)

    def _verify(
        self,
        steps: tuple[PlanStep, ...],
        *,
        agent: Agent | None,
        execution_mode: str = "sequential",
    ) -> VerificationReport:
        return PlanVerifier.from_registry(self._registry).verify(
            steps,
            agent=agent,
            allow_forward_dependencies=execution_mode in DAG_EXECUTION_MODES,
        )

    def _verify_targets(
        self,
        steps: tuple[PlanStep, ...],
        *,
        agent: Agent | None,
        execution_mode: str,
        allow_delegation: bool,
        owner_agent_id: str | None,
    ) -> VerificationReport:
        """Verify target-agent grants and the caller's delegation boundary.

        A step can name an explicit ``agent_id`` or a ``capability``.  Explicit
        agents are verified for their actual grants.  A capability is checked
        against live agents that both advertise it and are granted the tool,
        which prevents a plan from being accepted and then failing only when
        the supervisor tries to place it.
        """
        if execution_mode not in DAG_EXECUTION_MODES:
            delegated = [
                step.id
                for step in steps
                if step.capability is not None or step.agent_id is not None
            ]
            if delegated:
                # Reject the authority-shape problem before target discovery:
                # sequential execution has exactly one bound agent, so an
                # unrelated missing worker must not mask the real error.
                raise ValidationError(
                    "step delegation requires execution_mode='dag'",
                    details={"step_ids": delegated, "execution_mode": execution_mode},
                )
        overrides: dict[str, Agent] = {}
        unscoped: set[str] = set()
        target_issues: list[VerificationIssue] = []
        available_agents: list[Agent] | None = None
        for step in steps:
            if step.agent_id and step.capability:
                raise ValidationError(
                    "a plan step must target either agent_id or capability, not both",
                    details={"step_id": step.id, "fields": ["agent_id", "capability"]},
                )
            if step.capability and not allow_delegation:
                raise ValidationError(
                    "agent tokens cannot delegate plan steps to other agents",
                    details={"step_id": step.id, "field": "capability"},
                )
            if step.agent_id:
                if not allow_delegation and step.agent_id != owner_agent_id:
                    raise ValidationError(
                        "agent tokens cannot delegate plan steps to another agent",
                        details={"step_id": step.id, "agent_id": step.agent_id},
                    )
                target = self._agent_for(step.agent_id)
                if target is None:
                    raise NotFoundError(
                        f"agent not found: {step.agent_id}",
                        details={"agent_id": step.agent_id, "step_id": step.id},
                    )
                if target.status in (
                    AgentStatus.ARCHIVED,
                    AgentStatus.SUSPENDED,
                    AgentStatus.FAILED,
                ):
                    target_issues.append(
                        VerificationIssue(
                            code="target_agent_unavailable",
                            message=(
                                f"step {step.id}: target agent {target.id!r} is "
                                f"{target.status.value}"
                            ),
                            step_id=step.id,
                        )
                    )
                overrides[step.id] = target
            elif step.capability:
                unscoped.add(step.id)
                if self._agents is not None:
                    if available_agents is None:
                        available_agents = self._agents.list(limit=500)
                    eligible = [
                        candidate
                        for candidate in available_agents
                        if candidate.status
                        not in (
                            AgentStatus.ARCHIVED,
                            AgentStatus.SUSPENDED,
                            AgentStatus.FAILED,
                        )
                        and step.capability in candidate.capabilities
                        and step.tool in candidate.allowed_tools
                    ]
                    if not eligible:
                        target_issues.append(
                            VerificationIssue(
                                code="no_capable_agent",
                                message=(
                                    f"step {step.id}: no active agent provides capability "
                                    f"{step.capability!r} and is granted tool {step.tool!r}"
                                ),
                                step_id=step.id,
                                tool=step.tool,
                            )
                        )
        report = PlanVerifier.from_registry(self._registry).verify(
            steps,
            agent=agent,
            agent_by_step=overrides,
            skip_agent_check=frozenset(unscoped),
            allow_forward_dependencies=execution_mode in DAG_EXECUTION_MODES,
        )
        if not target_issues:
            return report
        return VerificationReport(
            ok=False,
            issues=(*report.issues, *target_issues),
            normalized_order=report.normalized_order,
        )

    def _verify_targets_report(
        self,
        steps: Sequence[PlanStep],
        *,
        agent: Agent | None,
        execution_mode: str,
        allow_delegation: bool,
        owner_agent_id: str | None,
    ) -> VerificationReport:
        """Target-aware verification that turns target errors into issues."""
        try:
            return self._verify_targets(
                tuple(steps),
                agent=agent,
                execution_mode=execution_mode,
                allow_delegation=allow_delegation,
                owner_agent_id=owner_agent_id,
            )
        except AgentCoreError as exc:
            details = exc.details or {}
            return VerificationReport(
                ok=False,
                issues=(
                    VerificationIssue(
                        code=exc.code,
                        message=exc.message,
                        step_id=details.get("step_id"),
                        tool=details.get("tool"),
                    ),
                ),
            )

    def _verify_targets_for_replan(
        self, plan: PlanRecord, steps: Sequence[PlanStep]
    ) -> VerificationReport:
        """Target-aware verifier used by the bounded replanning loop."""
        return self._verify_targets_report(
            steps,
            agent=self._agent_for(plan.agent_id),
            execution_mode=plan.execution_mode,
            allow_delegation=plan.delegation_allowed,
            owner_agent_id=plan.owner_agent_id,
        )

    def _enforce_step_limit(
        self, proposal: PlanProposal, *, execution_mode: str = "sequential"
    ) -> PlanProposal:
        if len(proposal.steps) > self._limits.max_steps:
            raise ValidationError(
                "the plan exceeds the configured planning.max_steps limit",
                details={
                    "field": "steps",
                    "max_steps": self._limits.max_steps,
                    "step_count": len(proposal.steps),
                },
            )
        if execution_mode not in DAG_EXECUTION_MODES:
            delegated = [
                step.id
                for step in proposal.steps
                if step.capability is not None or step.agent_id is not None
            ]
            if delegated:
                raise ValidationError(
                    "step delegation requires execution_mode='dag'",
                    details={"step_ids": delegated, "execution_mode": execution_mode},
                )
        return proposal

    def propose(
        self,
        goal: str,
        *,
        steps: Sequence[Mapping[str, Any]] | None = None,
        strategy: str = STRATEGY_AUTO,
        rationale: str | None = None,
        agent_id: str | None = None,
        feedback: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        prior_steps: tuple[PlanStep, ...] | None = None,
        execution_mode: str = "sequential",
        allow_delegation: bool = True,
        owner_agent_id: str | None = None,
        goal_context: str | None = None,
    ) -> PlanProposal:
        """Produce a verified plan proposal for ``goal``.

        ``strategy``:

        * ``deterministic`` — explicit ``steps`` are parsed and verified; without
          ``steps`` the goal is split on explicit separators into ``echo`` steps;
        * ``model`` — a model-generated JSON plan, repaired within the bounded
          budget, with a typed :class:`PlanInvalidError` when it cannot be
          verified (never a silent fallback);
        * ``auto`` — the model when a router is configured, falling back to the
          deterministic planner **only** when the model cannot be used at all
          (provider unavailable, or its candidate remains invalid).  The
          returned proposal's ``strategy`` and ``rationale`` always say which
          path produced it.
        """
        self._validate_goal(goal)
        if strategy not in VALID_STRATEGIES:
            raise ValidationError(
                f"unknown planning strategy: {strategy}",
                details={"field": "strategy", "allowed": sorted(VALID_STRATEGIES)},
            )
        if feedback is not None:
            if not isinstance(feedback, str):
                raise ValidationError("feedback must be a string", details={"field": "feedback"})
            if len(feedback) > MAX_FEEDBACK_LENGTH:
                raise ValidationError(
                    f"feedback supports at most {MAX_FEEDBACK_LENGTH} characters",
                    details={"field": "feedback", "max_length": MAX_FEEDBACK_LENGTH},
                )
        agent = self._agent_for(agent_id)
        if agent_id is not None and agent is None and self._agents is not None:
            raise NotFoundError(f"agent not found: {agent_id}", details={"agent_id": agent_id})

        if strategy == STRATEGY_DETERMINISTIC or steps is not None:
            proposal = self._deterministic(goal, steps=steps, rationale=rationale)
            report = self._verify_targets(
                proposal.steps,
                agent=agent,
                execution_mode=execution_mode,
                allow_delegation=allow_delegation,
                owner_agent_id=owner_agent_id,
            )
            if not report.ok:
                raise PlanInvalidError(
                    "the supplied steps failed deterministic verification",
                    issues=report.issues,
                    attempts=1,
                    transcript=(
                        {
                            "attempt": 1,
                            "stage": "verify",
                            "ok": False,
                            "issues": [issue.to_dict() for issue in report.issues],
                        },
                    ),
                )
            return self._enforce_step_limit(proposal, execution_mode=execution_mode)

        if strategy == STRATEGY_MODEL:
            return self._enforce_step_limit(
                self._model(
                    goal,
                    agent=agent,
                    feedback=feedback,
                    prior_steps=prior_steps,
                    provider=provider,
                    model=model,
                    allow_delegation=allow_delegation,
                    execution_mode=execution_mode,
                    owner_agent_id=owner_agent_id,
                    goal_context=goal_context,
                ),
                execution_mode=execution_mode,
            )

        # auto: prefer the model, fall back deterministically only when the
        # model cannot be used; the fallback is recorded on the proposal.
        if self._router is None:
            proposal = self._deterministic(goal, steps=None, rationale=rationale)
            report = self._verify_targets(
                proposal.steps,
                agent=agent,
                execution_mode=execution_mode,
                allow_delegation=allow_delegation,
                owner_agent_id=owner_agent_id,
            )
            if not report.ok:
                raise PlanInvalidError(
                    "the deterministic fallback plan failed verification",
                    issues=report.issues,
                    attempts=1,
                    transcript=(),
                )
            return self._enforce_step_limit(proposal, execution_mode=execution_mode)
        model_error: AgentCoreError | None = None
        try:
            return self._enforce_step_limit(
                self._model(
                    goal,
                    agent=agent,
                    feedback=feedback,
                    prior_steps=prior_steps,
                    provider=provider,
                    model=model,
                    allow_delegation=allow_delegation,
                    execution_mode=execution_mode,
                    owner_agent_id=owner_agent_id,
                    goal_context=goal_context,
                ),
                execution_mode=execution_mode,
            )
        except (NoCompatibleProviderError, ProviderError, PlanInvalidError) as exc:
            model_error = exc
        fallback = self._deterministic(goal, steps=None, rationale=rationale)
        report = self._verify_targets_report(
            fallback.steps,
            agent=agent,
            execution_mode=execution_mode,
            allow_delegation=allow_delegation,
            owner_agent_id=owner_agent_id,
        )
        if report.ok:
            reason = (
                "model planning was unavailable, so the deterministic planner was used: "
                f"{model_error.code}"
                if model_error is not None
                else "deterministic planner used"
            )
            spent = getattr(model_error, "usage", None)
            return self._enforce_step_limit(
                PlanProposal(
                    steps=fallback.steps,
                    strategy=STRATEGY_DETERMINISTIC,
                    rationale=f"{fallback.rationale} ({reason})",
                    usage=spent if isinstance(spent, BudgetUsage) else BudgetUsage(),
                ),
                execution_mode=execution_mode,
            )
        if model_error is not None:
            raise model_error
        raise PlanInvalidError(
            "no planner produced a verified plan",
            issues=report.issues,
            attempts=1,
            transcript=(
                {
                    "attempt": 1,
                    "stage": "verify",
                    "ok": False,
                    "issues": [issue.to_dict() for issue in report.issues],
                },
            ),
        )

    # -- persistence -----------------------------------------------------------

    def _validate_goal(self, goal: Any) -> str:
        if not isinstance(goal, str) or not goal.strip():
            raise ValidationError("goal must be a non-empty string", details={"field": "goal"})
        if len(goal) > MAX_GOAL_LENGTH:
            raise ValidationError(
                f"goal supports at most {MAX_GOAL_LENGTH} characters",
                details={"field": "goal", "max_length": MAX_GOAL_LENGTH},
            )
        return goal.strip()

    def _emit(
        self,
        event_type: str,
        plan: PlanRecord,
        *,
        trace_id: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "plan_id": plan.id,
            "revision": plan.revision,
            "status": plan.status.value,
            "strategy": plan.strategy,
            "step_count": len(plan.steps),
            "task_id": plan.task_id,
        }
        if extra:
            payload.update(extra)
        self._events.emit(
            Event(
                event_type=event_type,
                aggregate_type="plan",
                aggregate_id=plan.id,
                payload=payload,
                trace_id=trace_id,
                occurred_at=self._clock.now(),
            )
        )

    def _history_entry(
        self,
        *,
        revision: int,
        strategy: str,
        rationale: str,
        steps: tuple[PlanStep, ...],
        feedback: str | None,
        provider: str | None,
        model: str | None,
        repair_attempts: int,
    ) -> PlanRevisionSummary:
        return PlanRevisionSummary(
            revision=revision,
            strategy=strategy,
            rationale=rationale,
            step_count=len(steps),
            verified=True,
            created_at=self._clock.now(),
            feedback=feedback,
            provider=provider,
            model=model,
            repair_attempts=repair_attempts,
        )

    def create_plan(
        self,
        goal: str,
        *,
        steps: Sequence[Mapping[str, Any]] | None = None,
        strategy: str = STRATEGY_AUTO,
        rationale: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        owner_agent_id: str | None = None,
        feedback: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        trace_id: str | None = None,
        execution_mode: str = "sequential",
        max_concurrent: int | None = None,
        auto_replan: bool = False,
        max_plan_tokens: int | None = None,
        max_plan_cost_usd: float | None = None,
        max_plan_seconds: float | None = None,
        goal_spec: Mapping[str, Any] | None = None,
        success_criteria_checks: Sequence[Mapping[str, Any]] | None = None,
        allow_delegation: bool = True,
        require_clarification: bool = False,
        decision_policy: DecisionPolicy | None = None,
        review_policy: ReviewPolicy | None = None,
    ) -> PlanRecord:
        goal = self._validate_goal(goal)
        if review_policy is not None and decision_policy is None:
            raise ValidationError(
                "review_policy requires a decision_policy", details={"field": "review_policy"}
            )
        if (
            decision_policy is not None
            and decision_policy.research_capability is not None
            and review_policy is None
        ):
            # Decision-only plans retain the historical refusal.  A review-enabled
            # plan can resolve missing evidence through the supervisor's bounded
            # research lifecycle; its generated steps use the canonical task runtime.
            raise ValidationError(
                "decision_policy.research_capability requires review_policy on plans",
                details={"field": "decision_policy.research_capability"},
            )
        if goal_spec is not None and not isinstance(goal_spec, Mapping):
            raise ValidationError("goal_spec must be an object", details={"field": "goal_spec"})
        if execution_mode not in EXECUTION_MODES:
            raise ValidationError(
                f"unknown execution_mode: {execution_mode}",
                details={"field": "execution_mode", "allowed": sorted(EXECUTION_MODES)},
            )
        if max_concurrent is None:
            max_concurrent = (
                1 if execution_mode == "sequential" else self._limits.max_concurrent_tasks
            )
        if (
            isinstance(max_concurrent, bool)
            or not isinstance(max_concurrent, int)
            or not (1 <= max_concurrent <= self._limits.max_concurrent_tasks)
        ):
            raise ValidationError(
                "max_concurrent exceeds the configured planning limit",
                details={
                    "field": "max_concurrent",
                    "max": self._limits.max_concurrent_tasks,
                },
            )
        if agent_id is not None and session_id is not None and self._agents is not None:
            agent = self._agent_for(agent_id)
            if agent is None:
                raise NotFoundError(f"agent not found: {agent_id}", details={"agent_id": agent_id})
        understanding = understand_goal(
            goal,
            goal_spec=dict(goal_spec) if goal_spec is not None else None,
            explicit_steps=steps is not None,
        )
        if require_clarification and understanding.needs_clarification:
            raise ValidationError(
                "the goal needs clarification before it can be planned",
                details={
                    "code": "clarification_required",
                    "questions": list(understanding.clarifications),
                },
            )
        if understanding.decomposition_depth > self._limits.max_decomposition_depth:
            raise ValidationError(
                "goal decomposition depth exceeds the configured planning limit",
                details={
                    "field": "goal_spec.decomposition_depth",
                    "max": self._limits.max_decomposition_depth,
                },
            )
        proposal = self.propose(
            goal,
            steps=steps,
            strategy=strategy,
            rationale=rationale,
            agent_id=agent_id,
            feedback=feedback,
            provider=provider,
            model=model,
            execution_mode=execution_mode,
            allow_delegation=allow_delegation,
            owner_agent_id=owner_agent_id,
            goal_context=self._goal_context(understanding, success_criteria_checks),
        )
        agent = self._agent_for(agent_id)
        report = self._verify_targets(
            proposal.steps,
            agent=agent,
            execution_mode=execution_mode,
            allow_delegation=allow_delegation,
            owner_agent_id=owner_agent_id,
        )
        if not report.ok:
            raise PlanInvalidError(
                "the plan failed verification",
                issues=report.issues,
                attempts=1,
                transcript=(
                    {
                        "attempt": 1,
                        "stage": "verify_targets",
                        "ok": False,
                        "issues": [issue.to_dict() for issue in report.issues],
                    },
                ),
            )
        now = self._clock.now()
        token_limit = self._limits.max_plan_tokens if max_plan_tokens is None else max_plan_tokens
        if (
            isinstance(token_limit, bool)
            or not isinstance(token_limit, int)
            or not (0 <= token_limit <= 1_000_000_000)
        ):
            raise ValidationError(
                "max_plan_tokens must be in [0, 1000000000]",
                details={"field": "max_plan_tokens"},
            )
        cost_limit = (
            self._limits.max_plan_cost_usd if max_plan_cost_usd is None else max_plan_cost_usd
        )
        if cost_limit is not None and (
            isinstance(cost_limit, bool)
            or not isinstance(cost_limit, int | float)
            or not (0 <= float(cost_limit) <= 1_000_000)
        ):
            raise ValidationError(
                "max_plan_cost_usd must be in [0, 1000000]",
                details={"field": "max_plan_cost_usd"},
            )
        seconds = self._limits.max_plan_seconds if max_plan_seconds is None else max_plan_seconds
        if seconds is not None and (
            isinstance(seconds, bool)
            or not isinstance(seconds, int | float)
            or not (0 < float(seconds) <= 7 * 24 * 3600)
        ):
            raise ValidationError(
                "max_plan_seconds must be in (0, 604800]",
                details={"field": "max_plan_seconds"},
            )
        if decision_policy is not None and not any(
            step.capability or (execution_mode == "dag" and step.agent_id)
            for step in proposal.steps
        ):
            # Evidence and consensus compare specialist outputs; with no delegated step
            # there is nothing to decide, so refuse rather than report a fake decision.
            # DAG explicit-agent targets are delegated steps too. Mission mode retains
            # its capability-only contract and is rejected by MissionPlanBridge.
            raise ValidationError(
                "decision_policy needs at least one delegated step "
                "(a capability, or agent_id on a DAG plan)",
                details={"field": "decision_policy"},
            )
        goal_document = understanding.to_dict()
        if decision_policy is not None:
            # Persisted with the plan's goal document so every run and resume uses it.
            goal_document["decision_policy"] = decision_policy.to_dict()
        if review_policy is not None:
            # Mission-backed plans and direct DAG execution both read this same durable
            # policy; a resume cannot silently bypass independent review.
            goal_document["review_policy"] = review_policy.to_dict()
        if success_criteria_checks is not None:
            if not isinstance(success_criteria_checks, Sequence) or isinstance(
                success_criteria_checks, str | bytes
            ):
                raise ValidationError("success_criteria must be an array")
            if len(success_criteria_checks) > 20:
                raise ValidationError("success_criteria supports at most 20 entries")
            if not all(isinstance(item, Mapping) for item in success_criteria_checks):
                raise ValidationError(
                    "success_criteria entries must be objects",
                    details={"field": "success_criteria"},
                )
            goal_document["success_criteria_checks"] = [
                dict(item) for item in success_criteria_checks
            ]
        plan = PlanRecord(
            id=new_plan_id(),
            goal=goal,
            status=PlanStatus.READY,
            revision=1,
            strategy=proposal.strategy,
            steps=proposal.steps,
            verification=report,
            history=(
                self._history_entry(
                    revision=1,
                    strategy=proposal.strategy,
                    rationale=proposal.rationale,
                    steps=proposal.steps,
                    feedback=None,
                    provider=proposal.provider,
                    model=proposal.model,
                    repair_attempts=proposal.repair_attempts,
                ),
            ),
            created_at=now,
            updated_at=now,
            owner_agent_id=owner_agent_id if owner_agent_id is not None else agent_id,
            agent_id=agent_id,
            session_id=session_id,
            execution_mode=execution_mode,
            max_concurrent=max_concurrent,
            auto_replan=bool(auto_replan),
            budget={
                "max_tokens": token_limit,
                "max_cost_usd": float(cost_limit) if cost_limit is not None else None,
                # Planning/repair model calls are part of the plan's cost,
                # not invisible overhead.  ``revision_base_usage`` is the
                # durable baseline the executor adds current-revision task
                # usage to, so a crash cannot lose or double-count it.
                "usage": proposal.usage.to_dict(),
                "revision_base_usage": proposal.usage.to_dict(),
            },
            deadline_at=(now + _timedelta(seconds=float(seconds)) if seconds is not None else None),
            goal_spec=goal_document,
            delegation_allowed=bool(allow_delegation),
        )
        self._store.add(plan)
        self._emit(
            EventType.PLAN_CREATED,
            plan,
            trace_id=trace_id,
            extra={
                "goal": goal[:200],
                "step_ids": [step.id for step in plan.steps],
                "execution_mode": execution_mode,
                "auto_replan": bool(auto_replan),
            },
        )
        self._log.info(
            "planning.created",
            plan_id=plan.id,
            revision=plan.revision,
            strategy=plan.strategy,
            step_count=len(plan.steps),
            execution_mode=execution_mode,
            trace_id=trace_id,
        )
        return plan

    def get_plan(self, plan_id: str) -> PlanRecord:
        plan = self._store.get(plan_id)
        if plan is None:
            raise NotFoundError(f"plan not found: {plan_id}", details={"plan_id": plan_id})
        return plan

    def list_plans(
        self,
        *,
        status: str | None = None,
        owner_agent_id: str | None = None,
        agent_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[PlanRecord]:
        if status is not None and status not in {item.value for item in PlanStatus}:
            raise ValidationError(
                f"unknown plan status: {status}",
                details={"field": "status", "allowed": sorted(item.value for item in PlanStatus)},
            )
        return self._store.list(
            status=status,
            owner_agent_id=owner_agent_id,
            agent_id=agent_id,
            limit=limit,
            offset=offset,
        )

    # -- revision --------------------------------------------------------------

    def _usage_with_current_tasks(self, plan: PlanRecord) -> BudgetUsage:
        """Reconstruct total plan usage from the durable revision baseline.

        The plan row may lag behind canonical model-invocation records when a
        process died between the provider call and the budget write.  New
        revisions must start from the reconstructed total so that spend is
        neither lost nor counted twice.
        """
        raw_base = plan.budget.get("revision_base_usage") if isinstance(plan.budget, dict) else None
        raw_usage = plan.budget.get("usage") if isinstance(plan.budget, dict) else None
        stored = BudgetUsage(
            tokens=int(raw_usage.get("tokens") or 0) if isinstance(raw_usage, dict) else 0,
            cost_usd=float(raw_usage.get("cost_usd") or 0.0)
            if isinstance(raw_usage, dict)
            else 0.0,
        )
        if not isinstance(raw_base, dict) or self._model_invocations is None:
            # Legacy rows have no unambiguous baseline; their last persisted
            # total is the only safe value available without double-counting.
            return stored
        baseline = BudgetUsage(
            tokens=int(raw_base.get("tokens") or 0),
            cost_usd=float(raw_base.get("cost_usd") or 0.0),
        )
        if plan.execution_mode == "dag":
            task_ids = {step_task_id(plan, step) for step in plan.steps}
        else:
            task_ids = {plan_task_id(plan)}
        invocations: list[Any] = []
        for task_id in sorted(task_ids):
            invocations.extend(self._model_invocations.list(task_id=task_id))
        current = usage_from_invocations(invocations)
        return BudgetUsage(
            tokens=baseline.tokens + current.tokens,
            cost_usd=baseline.cost_usd + current.cost_usd,
        )

    def _budget_with_current_usage(self, plan: PlanRecord) -> dict[str, Any]:
        data = dict(plan.budget)
        data["usage"] = self._usage_with_current_tasks(plan).to_dict()
        return data

    def revise_plan(
        self,
        plan_id: str,
        *,
        feedback: str | None = None,
        steps: Sequence[Mapping[str, Any]] | None = None,
        strategy: str | None = None,
        rationale: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        trace_id: str | None = None,
        allow_delegation: bool = True,
    ) -> PlanRecord:
        plan = self.get_plan(plan_id)
        if plan.status in (
            PlanStatus.EXECUTING,
            PlanStatus.WAITING_APPROVAL,
            PlanStatus.RETRY_SCHEDULED,
        ):
            raise ConflictError(
                f"plan {plan.id} is {plan.status.value}; cancel it before revising",
                details={"plan_id": plan.id, "status": plan.status.value},
            )
        if plan.status is PlanStatus.COMPLETED:
            raise ConflictError(
                f"plan {plan.id} already completed; create a new plan instead of revising it",
                details={"plan_id": plan.id, "status": plan.status.value},
            )
        revisions_used = plan.revision - 1
        if revisions_used >= self._max_revisions:
            raise ConflictError(
                f"plan {plan.id} reached its revision limit ({self._max_revisions})",
                details={
                    "plan_id": plan.id,
                    "revision": plan.revision,
                    "max_revisions": self._max_revisions,
                    "code": "revision_limit",
                },
            )
        if feedback is not None:
            if not isinstance(feedback, str):
                raise ValidationError("feedback must be a string", details={"field": "feedback"})
            if len(feedback) > MAX_FEEDBACK_LENGTH:
                raise ValidationError(
                    f"feedback supports at most {MAX_FEEDBACK_LENGTH} characters",
                    details={"field": "feedback", "max_length": MAX_FEEDBACK_LENGTH},
                )
        chosen = strategy or plan.strategy
        if chosen not in VALID_STRATEGIES:
            raise ValidationError(
                f"unknown planning strategy: {chosen}",
                details={"field": "strategy", "allowed": sorted(VALID_STRATEGIES)},
            )
        agent = self._agent_for(plan.agent_id)
        # A revision cannot broaden the authority captured when the plan was
        # created.  A caller may narrow it, but even an operator revision of
        # an agent-created plan must not add cross-agent delegation.
        effective_allow_delegation = bool(allow_delegation and plan.delegation_allowed)
        proposal = self.propose(
            plan.goal,
            steps=steps,
            strategy=chosen,
            rationale=rationale,
            agent_id=plan.agent_id,
            feedback=feedback,
            provider=provider,
            model=model,
            prior_steps=plan.steps,
            execution_mode=plan.execution_mode,
            allow_delegation=effective_allow_delegation,
            owner_agent_id=plan.owner_agent_id,
            goal_context=self._stored_goal_context(plan),
        )
        report = self._verify_targets(
            proposal.steps,
            agent=agent,
            execution_mode=plan.execution_mode,
            allow_delegation=effective_allow_delegation,
            owner_agent_id=plan.owner_agent_id,
        )
        if not report.ok:
            raise PlanInvalidError(
                "the revised plan failed verification",
                issues=report.issues,
                attempts=1,
                transcript=(),
            )
        now = self._clock.now()
        revision = plan.revision + 1
        previous_usage = self._usage_with_current_tasks(plan)
        revised_budget = dict(plan.budget)
        revision_base = BudgetUsage(
            tokens=previous_usage.tokens + proposal.usage.tokens,
            cost_usd=previous_usage.cost_usd + proposal.usage.cost_usd,
        )
        revised_budget["usage"] = revision_base.to_dict()
        revised_budget["revision_base_usage"] = revision_base.to_dict()
        updated = replace(
            plan,
            status=PlanStatus.READY,
            revision=revision,
            strategy=proposal.strategy,
            steps=proposal.steps,
            verification=report,
            history=(
                *plan.history,
                self._history_entry(
                    revision=revision,
                    strategy=proposal.strategy,
                    rationale=proposal.rationale,
                    steps=proposal.steps,
                    feedback=feedback,
                    provider=proposal.provider,
                    model=proposal.model,
                    repair_attempts=proposal.repair_attempts,
                ),
            ),
            updated_at=now,
            task_id=None,
            pending_approval_id=None,
            error=None,
            result=None,
            evaluation=None,
            budget=revised_budget,
        )
        if not self._store.save(
            updated,
            expected_revision=plan.revision,
            expected_updated_at=plan.updated_at,
        ):
            raise ConflictError(
                f"plan {plan.id} changed concurrently", details={"plan_id": plan.id}
            )
        self._emit(
            EventType.PLAN_REVISED,
            updated,
            trace_id=trace_id,
            extra={
                "from_revision": plan.revision,
                "feedback": (feedback or "")[:500] or None,
            },
        )
        self._log.info(
            "planning.revised",
            plan_id=updated.id,
            revision=updated.revision,
            strategy=updated.strategy,
            step_count=len(updated.steps),
            trace_id=trace_id,
        )
        return updated

    # -- execution / cancellation -----------------------------------------------

    def execute_plan(
        self,
        plan_id: str,
        *,
        agent_id: str | None = None,
        session_id: str | None = None,
        trace_id: str | None = None,
        actor: str = "operator",
    ) -> tuple[PlanRecord, ExecutionReport | None]:
        if self._executor is None:
            raise ConfigurationError("plan executor is not configured")
        plan = self.get_plan(plan_id)
        return self._executor.execute(
            plan,
            agent_id=agent_id,
            session_id=session_id,
            trace_id=trace_id,
            actor=actor,
            replan_callback=self._replan_for_execution,
        )

    # -- DAG introspection / replanning / recovery ------------------------------

    def plan_graph(self, plan_id: str) -> dict[str, Any]:
        """Validated scheduling view (topological order, batches, critical path)."""
        plan = self.get_plan(plan_id)
        return PlanGraph(plan.steps).analysis(max_parallel=plan.max_concurrent)

    def step_runs(self, plan_id: str, *, revision: int | None = None) -> list[dict[str, Any]]:
        plan = self.get_plan(plan_id)
        selected = plan.revision if revision is None else revision
        return [run.to_dict() for run in self._store.list_step_runs(plan.id, selected)]

    def _replan_generator(self, plan: PlanRecord) -> ReplanGenerator:
        # The model needs the primary agent's grants to build tool-valid
        # steps; target-aware verification later proves any delegation.  When
        # the plan is allowed to delegate, expose the tool catalogue even if
        # the worker (not the primary) holds the grant.
        agent = self._agent_for(plan.agent_id)
        latest = plan.history[-1] if plan.history else None

        def generate(
            previous: Sequence[PlanStep],
            issues: Sequence[Any],
            feedback: str | None,
        ) -> PlanProposal:
            if plan.strategy == STRATEGY_MODEL:
                return self._model(
                    plan.goal,
                    agent=agent,
                    feedback=feedback,
                    prior_steps=tuple(previous),
                    provider=latest.provider if latest else None,
                    model=latest.model if latest else None,
                    allow_delegation=plan.delegation_allowed,
                    execution_mode=plan.execution_mode,
                    owner_agent_id=plan.owner_agent_id,
                    goal_context=self._stored_goal_context(plan),
                )
            # Deterministic replanning is intentionally conservative: keep
            # the failed subgraph's contract and retry it.  It cannot invent
            # new tools or silently change arguments.
            return PlanProposal(
                steps=tuple(previous),
                strategy=STRATEGY_DETERMINISTIC,
                rationale="rescheduled the failed or blocked steps for a bounded retry",
            )

        return generate

    def _replanner(self, plan: PlanRecord) -> PlanReplanner:
        return PlanReplanner(
            store=self._store,
            verifier=PlanVerifier.from_registry(self._registry),
            generator=self._replan_generator(plan),
            limits=self._limits,
            events=self._events,
            clock=self._clock,
            verify_steps=lambda steps: self._verify_targets_for_replan(plan, steps),
            max_revisions=self._max_revisions,
        )

    def _replan_for_execution(self, plan: PlanRecord) -> PlanRecord | None:
        replanner = self._replanner(plan)
        if not replanner.can_replan(plan):
            return None
        runs = self._store.list_step_runs(plan.id, plan.revision)
        failures = [
            f"{run.step_id}: {(run.error or {}).get('code', 'failed')}"
            for run in runs
            if run.status.value in {"failed", "blocked", "cancelled", "skipped"}
        ]
        feedback = "automatic replanning after step failure"
        if failures:
            feedback += " (" + ", ".join(sorted(failures))[:400] + ")"
        try:
            return replanner.replan(
                plan,
                feedback=feedback,
                agent=self._agent_for(plan.agent_id),
                allow_delegation=plan.delegation_allowed,
            )
        except AgentCoreError as exc:
            # Replanning is best-effort during execution (the model provider
            # may be unavailable, the replacement may not verify, or the
            # revision bound may be reached).  The original revision's
            # terminal state remains authoritative and visible.
            self._log.warning(
                "planning.auto_replan_failed",
                plan_id=plan.id,
                revision=plan.revision,
                error_code=exc.code,
            )
            return None
        except Exception as exc:  # a planner defect must not strand execution
            self._log.error(
                "planning.auto_replan_unexpected_error",
                plan_id=plan.id,
                revision=plan.revision,
                error_type=type(exc).__name__,
            )
            return None

    def replan_plan(
        self,
        plan_id: str,
        *,
        feedback: str | None = None,
        trace_id: str | None = None,
        allow_when_disabled: bool = True,
    ) -> PlanRecord:
        """Operator/manual replanning; same bounds and preservation rules."""
        if feedback is not None:
            if not isinstance(feedback, str):
                raise ValidationError("feedback must be a string", details={"field": "feedback"})
            if len(feedback) > MAX_FEEDBACK_LENGTH:
                raise ValidationError(
                    f"feedback supports at most {MAX_FEEDBACK_LENGTH} characters",
                    details={"field": "feedback", "max_length": MAX_FEEDBACK_LENGTH},
                )
        plan = self.get_plan(plan_id)
        if plan.execution_mode != "dag":
            raise ValidationError(
                "dynamic replanning requires execution_mode='dag'; "
                "use revise for a sequential plan (mission plans cannot be replanned)",
                details={"plan_id": plan.id, "execution_mode": plan.execution_mode},
            )
        # Make the replanner's baseline include invocations that may have
        # landed after the plan's last budget write.  Keep the same CAS token
        # so the revision and this reconstructed baseline commit atomically.
        plan = replace(plan, budget=self._budget_with_current_usage(plan))
        replanner = self._replanner(plan)
        if not replanner.can_replan(plan, force=allow_when_disabled):
            raise ConflictError(
                "plan has reached its replanning or revision bound",
                details={
                    "plan_id": plan.id,
                    "replanning_count": plan.replanning_count,
                    "max_replanning_iterations": self._limits.max_replanning_iterations,
                    "revision": plan.revision,
                    "max_revisions": self._max_revisions,
                    "code": "revision_limit",
                },
            )
        return replanner.replan(
            plan,
            feedback=feedback,
            agent=self._agent_for(plan.agent_id),
            trace_id=trace_id,
            force=allow_when_disabled,
        )

    def recover_plan(
        self,
        plan_id: str,
        *,
        trace_id: str | None = None,
        actor: str = "operator",
    ) -> tuple[PlanRecord, ExecutionReport | None, int]:
        """Recover interrupted step tasks, then resume the plan if active."""
        if self._executor is None:
            raise ConfigurationError("plan executor is not configured")
        plan = self.get_plan(plan_id)
        task_ids = {
            run.task_id
            for run in self._store.list_step_runs(plan.id, plan.revision)
            if run.task_id is not None
        }
        if plan.execution_mode == "dag":
            # Deterministic task identity also recovers a task created just
            # before a crash, when its id may not yet be on the step row.
            task_ids.update(step_task_id(plan, step) for step in plan.steps)
        else:
            task_ids.add(plan_task_id(plan))
        recovered = self._executor.tasks.recover_interrupted_tasks(
            trace_id=trace_id, task_ids=tuple(sorted(task_ids))
        )
        should_resume = plan.status in (
            PlanStatus.EXECUTING,
            PlanStatus.RETRY_SCHEDULED,
        )
        if not should_resume and plan.status is PlanStatus.READY and plan.task_id is None:
            # A sequential crash between deterministic task creation and the
            # plan linkage leaves the plan READY while the task may already
            # have run.  Resume only when that deterministic task exists, so
            # recovering a brand-new plan does not execute it by surprise.
            try:
                self._executor.tasks.get(plan_task_id(plan))
            except NotFoundError:
                pass
            else:
                should_resume = True
        if should_resume:
            updated, report = self.execute_plan(plan.id, trace_id=trace_id, actor=actor)
            return updated, report, len(recovered)
        return self.get_plan(plan_id), None, len(recovered)

    def cancel_plan(
        self,
        plan_id: str,
        *,
        reason: str | None = None,
        actor: str = "operator",
        trace_id: str | None = None,
    ) -> PlanRecord:
        plan = self.get_plan(plan_id)
        if plan.status in TERMINAL_PLAN_STATUSES:
            raise ConflictError(
                f"plan {plan.id} is already terminal ({plan.status.value})",
                details={"plan_id": plan.id, "status": plan.status.value},
            )
        if self._executor is None:
            raise ConfigurationError("plan executor is not configured")
        if plan.execution_mode == "mission":
            # The mission is the authority for a mission-backed plan: cancel it through
            # MissionService, and the mission observer mirrors the terminal state back.
            bridge = self._executor.mission_bridge
            if bridge is not None:
                bridge.cancel(plan, actor=actor)
            refreshed = self._store.get(plan.id)
            if refreshed is None:
                raise NotFoundError("plan not found", details={"plan_id": plan.id})
            return refreshed
        if plan.execution_mode == "dag" and plan.goal_spec.get("review_policy") is not None:
            # A DAG review mission owns generated review/revision/research tasks.  Cancel
            # it through MissionService so those tasks and approvals are closed too.
            dag = getattr(self._executor, "_dag", None)
            missions = getattr(dag, "_mission_service", None)
            if missions is not None:
                from .dag_review import DagReviewCoordinator

                review_id = DagReviewCoordinator.coordination_id(plan)
                try:
                    mission = missions.mission(review_id)
                except NotFoundError:
                    mission = None
                if mission is not None:
                    if mission.status not in MissionStatus.TERMINAL:
                        missions.cancel(review_id, actor=actor)
                    else:
                        missions.reconcile_dag(review_id)
                    refreshed = self._store.get(plan.id)
                    if refreshed is not None and refreshed.status in TERMINAL_PLAN_STATUSES:
                        return refreshed
        task_updated = self._executor.cancel_task(
            plan, reason=reason, actor=actor, trace_id=trace_id
        )
        now = self._clock.now()
        # DAG steps are separate canonical tasks; cancel every non-terminal
        # one so cancellation is complete, and mirror the terminal state into
        # the durable per-step rows.
        for run in self._store.list_step_runs(plan.id, plan.revision):
            if run.status in TERMINAL_STEP_RUN_STATUSES:
                continue
            if run.task_id is not None:
                try:
                    task = self._executor.tasks.get(run.task_id)
                except Exception:
                    task = None
                if task is not None and task.status not in (
                    TaskStatus.SUCCEEDED,
                    TaskStatus.FAILED,
                    TaskStatus.CANCELLED,
                    TaskStatus.TIMED_OUT,
                ):
                    try:
                        self._executor.tasks.cancel(
                            task.id,
                            reason=reason or f"plan {plan.id} cancelled",
                            actor=actor,
                            trace_id=trace_id,
                        )
                        task_updated = True
                    except Exception as exc:
                        self._log.warning(
                            "planning.cancel_task_error",
                            plan_id=plan.id,
                            task_id=task.id,
                            error_type=type(exc).__name__,
                        )
            cancelled_run = replace(
                run,
                status=StepRunStatus.CANCELLED,
                error={
                    "code": "plan_cancelled",
                    "message": reason or f"plan {plan.id} cancelled",
                },
                ended_at=now,
                updated_at=now,
            )
            try:
                self._store.update_step_run(cancelled_run, expected_status=run.status.value)
            except Exception:
                # A concurrent executor may have finished the step first.
                continue
        updated = replace(
            plan,
            status=PlanStatus.CANCELLED,
            updated_at=now,
            pending_approval_id=None,
            error=None,
            result=None,
        )
        if not self._store.save(
            updated,
            expected_revision=plan.revision,
            expected_updated_at=plan.updated_at,
        ):
            raise ConflictError(
                f"plan {plan.id} changed concurrently", details={"plan_id": plan.id}
            )
        self._emit(
            EventType.PLAN_CANCELLED,
            updated,
            trace_id=trace_id,
            extra={"reason": reason, "task_cancelled": task_updated},
        )
        self._log.info(
            "planning.cancelled",
            plan_id=updated.id,
            revision=updated.revision,
            task_cancelled=task_updated,
            trace_id=trace_id,
        )
        return updated


__all__ = ["STRATEGY_AUTO", "STRATEGY_DETERMINISTIC", "STRATEGY_MODEL", "PlanningService"]
