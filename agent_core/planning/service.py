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
from ..models import Agent
from ..observability.logging import JsonLogger, get_logger
from ..providers.router import ModelRouter
from ..runtime.base import ExecutionReport
from ..tools.registry import ToolRegistry
from .execution import PlanExecutor
from .planner import (
    DeterministicPlanner,
    ModelPlanner,
    PlanProposal,
    plan_with_repair,
)
from .spec import (
    MAX_FEEDBACK_LENGTH,
    MAX_GOAL_LENGTH,
    MAX_PLAN_REVISIONS,
    MAX_REPAIR_ATTEMPTS,
    TERMINAL_PLAN_STATUSES,
    VALID_STRATEGIES,
    PlanRecord,
    PlanRevisionSummary,
    PlanStatus,
    PlanStep,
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
        goal_text = goal
        if feedback:
            goal_text = f"{goal}\n\nFeedback for this revision:\n{feedback}"

        def generator(
            issues: Sequence[Any], previous: Sequence[PlanStep] | None
        ) -> tuple[tuple[PlanStep, ...], str, dict[str, Any]]:
            return planner.generate(
                goal_text,
                agent_allowed=allowed,
                prior_issues=issues,
                prior_steps=previous if previous is not None else prior_steps,
            )

        return plan_with_repair(
            goal=goal,
            generator=generator,
            verifier=PlanVerifier.from_registry(self._registry),
            agent=agent,
            max_repair_attempts=self._max_repair_attempts,
            strategy=STRATEGY_MODEL,
        )

    def _verify(self, steps: tuple[PlanStep, ...], *, agent: Agent | None) -> VerificationReport:
        return PlanVerifier.from_registry(self._registry).verify(steps, agent=agent)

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
            report = self._verify(proposal.steps, agent=agent)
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
            return proposal

        if strategy == STRATEGY_MODEL:
            return self._model(
                goal,
                agent=agent,
                feedback=feedback,
                prior_steps=prior_steps,
                provider=provider,
                model=model,
            )

        # auto: prefer the model, fall back deterministically only when the
        # model cannot be used; the fallback is recorded on the proposal.
        if self._router is None:
            proposal = self._deterministic(goal, steps=None, rationale=rationale)
            report = self._verify(proposal.steps, agent=agent)
            if not report.ok:
                raise PlanInvalidError(
                    "the deterministic fallback plan failed verification",
                    issues=report.issues,
                    attempts=1,
                    transcript=(),
                )
            return proposal
        model_error: AgentCoreError | None = None
        try:
            return self._model(
                goal,
                agent=agent,
                feedback=feedback,
                prior_steps=prior_steps,
                provider=provider,
                model=model,
            )
        except (NoCompatibleProviderError, ProviderError, PlanInvalidError) as exc:
            model_error = exc
        fallback = self._deterministic(goal, steps=None, rationale=rationale)
        report = self._verify(fallback.steps, agent=agent)
        if report.ok:
            reason = (
                "model planning was unavailable, so the deterministic planner was used: "
                f"{model_error.code}"
                if model_error is not None
                else "deterministic planner used"
            )
            return PlanProposal(
                steps=fallback.steps,
                strategy=STRATEGY_DETERMINISTIC,
                rationale=f"{fallback.rationale} ({reason})",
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
    ) -> PlanRecord:
        goal = self._validate_goal(goal)
        if agent_id is not None and session_id is not None and self._agents is not None:
            agent = self._agent_for(agent_id)
            if agent is None:
                raise NotFoundError(f"agent not found: {agent_id}", details={"agent_id": agent_id})
        proposal = self.propose(
            goal,
            steps=steps,
            strategy=strategy,
            rationale=rationale,
            agent_id=agent_id,
            feedback=feedback,
            provider=provider,
            model=model,
        )
        agent = self._agent_for(agent_id)
        report = self._verify(proposal.steps, agent=agent)
        if not report.ok:  # pragma: no cover - propose already verified
            raise PlanInvalidError("the plan failed verification", issues=report.issues, attempts=1)
        now = self._clock.now()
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
        )
        self._store.add(plan)
        self._emit(
            EventType.PLAN_CREATED,
            plan,
            trace_id=trace_id,
            extra={"goal": goal[:200], "step_ids": [step.id for step in plan.steps]},
        )
        self._log.info(
            "planning.created",
            plan_id=plan.id,
            revision=plan.revision,
            strategy=plan.strategy,
            step_count=len(plan.steps),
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
        )
        report = self._verify(proposal.steps, agent=agent)
        if not report.ok:  # pragma: no cover - propose already verified
            raise PlanInvalidError(
                "the revised plan failed verification", issues=report.issues, attempts=1
            )
        now = self._clock.now()
        revision = plan.revision + 1
        updated = PlanRecord(
            id=plan.id,
            goal=plan.goal,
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
            created_at=plan.created_at,
            updated_at=now,
            owner_agent_id=plan.owner_agent_id,
            agent_id=plan.agent_id,
            session_id=plan.session_id,
            task_id=None,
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
        )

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
        task_updated = self._executor.cancel_task(
            plan, reason=reason, actor=actor, trace_id=trace_id
        )
        now = self._clock.now()
        updated = PlanRecord(
            id=plan.id,
            goal=plan.goal,
            status=PlanStatus.CANCELLED,
            revision=plan.revision,
            strategy=plan.strategy,
            steps=plan.steps,
            verification=plan.verification,
            history=plan.history,
            created_at=plan.created_at,
            updated_at=now,
            owner_agent_id=plan.owner_agent_id,
            agent_id=plan.agent_id,
            session_id=plan.session_id,
            task_id=plan.task_id,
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
