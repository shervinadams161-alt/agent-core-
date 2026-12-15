"""Pluggable planning contracts and validation/selection engine."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from agent_core.errors import PlanningError, ValidationError
from agent_core.reasoning._validators import validate_identifier, validate_input
from agent_core.reasoning.config import ReasoningConfig
from agent_core.reasoning.decisions import DecisionEngine
from agent_core.reasoning.graph import DependencyGraph
from agent_core.reasoning.models import (
    EvaluationResult,
    Goal,
    Plan,
    PlanningContext,
    PlanProposal,
    PlanValidation,
    TaskOutcome,
    TaskRunStatus,
    TaskSpec,
)


@dataclass(frozen=True)
class PlanningRequest:
    goal: Goal
    context: PlanningContext
    revision: int = 0
    previous_plan: Plan | None = None
    completed_results: Mapping[str, str] = field(default_factory=dict)
    failures: tuple[TaskOutcome, ...] = ()
    evaluation: EvaluationResult | None = None
    additional_evidence: tuple[str, ...] = ()
    excluded_strategy_ids: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.goal, Goal) or not isinstance(self.context, PlanningContext):
            raise ValidationError("PlanningRequest requires a Goal and PlanningContext")
        if (
            isinstance(self.revision, bool)
            or not isinstance(self.revision, int)
            or self.revision < 0
        ):
            raise ValidationError("revision must be a non-negative integer")
        if self.previous_plan is not None and not isinstance(self.previous_plan, Plan):
            raise ValidationError("previous_plan must be Plan or None")
        if not isinstance(self.completed_results, Mapping):
            raise ValidationError("completed_results must be a mapping")
        completed = {}
        for task_id, result in self.completed_results.items():
            validate_identifier(task_id, field="completed task id")
            validate_input(result, field="completed task result", max_len=100_000)
            completed[task_id] = result
        object.__setattr__(self, "completed_results", MappingProxyType(completed))
        object.__setattr__(self, "failures", tuple(self.failures))
        if any(not isinstance(item, TaskOutcome) for item in self.failures):
            raise ValidationError("failures must contain TaskOutcome values")
        if self.evaluation is not None and not isinstance(self.evaluation, EvaluationResult):
            raise ValidationError("evaluation must be EvaluationResult or None")
        if isinstance(self.additional_evidence, str | bytes) or not isinstance(
            self.additional_evidence, Sequence
        ):
            raise ValidationError("additional_evidence must be a sequence of strings")
        evidence = tuple(self.additional_evidence)
        if len(evidence) > 1000:
            raise ValidationError("additional_evidence has too many entries")
        for item in evidence:
            validate_input(item, field="additional evidence", max_len=4096)
            if not item.strip():
                raise ValidationError("additional evidence entries must not be empty")
        object.__setattr__(self, "additional_evidence", evidence)
        excluded = frozenset(self.excluded_strategy_ids)
        for strategy_id in excluded:
            validate_identifier(strategy_id, field="excluded strategy")
        object.__setattr__(self, "excluded_strategy_ids", excluded)


@runtime_checkable
class PlanningStrategy(Protocol):
    """Provider-agnostic strategy contract: return candidates, never execute them."""

    def propose(self, request: PlanningRequest) -> Sequence[PlanProposal]:
        """Return zero or more candidate plans; execution is handled elsewhere."""
        ...


@dataclass(frozen=True)
class _Candidate:
    proposal: PlanProposal
    validation: PlanValidation
    tasks: tuple[TaskSpec, ...]


class PlanningEngine:
    def __init__(
        self,
        config: ReasoningConfig | None = None,
        *,
        decisions: DecisionEngine | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config if config is not None else ReasoningConfig()
        if not isinstance(self.config, ReasoningConfig):
            raise ValidationError("config must be a ReasoningConfig")
        self.decisions = decisions if decisions is not None else DecisionEngine(self.config)
        if not isinstance(self.decisions, DecisionEngine):
            raise ValidationError("decisions must be a DecisionEngine")
        if not callable(clock):
            raise ValidationError("clock must be callable")
        self._clock = clock

    def validate(
        self,
        goal: Goal,
        proposal: PlanProposal,
        context: PlanningContext,
        *,
        completed_results: Mapping[str, str] | None = None,
    ) -> PlanValidation:
        if (
            not isinstance(goal, Goal)
            or not isinstance(proposal, PlanProposal)
            or not isinstance(context, PlanningContext)
        ):
            raise ValidationError("validate requires Goal, PlanProposal, and PlanningContext")
        completed = dict(completed_results or {})
        prepared = self._prepare_tasks(proposal, completed)
        issues: list[str] = []
        if len(prepared) > self.config.max_tasks_per_plan:
            return PlanValidation(
                valid=False,
                issues=(
                    f"plan has {len(prepared)} tasks; limit is {self.config.max_tasks_per_plan}",
                ),
            )
        if not prepared:
            issues.append("candidate contains no new executable tasks")
        graph = None
        try:
            graph = DependencyGraph(prepared, completed_ids=completed)
            for task_id, missing in graph.missing_dependencies.items():
                if missing:
                    issues.append(f"task {task_id!r} references missing dependencies {missing}")
            if graph.cycles:
                issues.append(f"cyclic dependencies: {graph.cycles}")
            missing_prerequisites = graph.missing_prerequisites(context.available_prerequisites)
            if missing_prerequisites:
                issues.append(f"missing prerequisites: {missing_prerequisites}")
        except (PlanningError, ValidationError) as exc:
            issues.append(str(exc))
            missing_prerequisites = {}

        batches: tuple[tuple[str, ...], ...] = ()
        estimated = 0.0
        if graph is not None and graph.valid:
            try:
                batches = graph.schedule(
                    resource_capacities=context.resource_capacities,
                    max_parallel_tasks=min(
                        context.max_parallel_tasks, self.config.max_parallel_tasks
                    ),
                )
                by_id = {task.id: task for task in prepared}
                estimated = sum(
                    max((by_id[task_id].estimated_seconds for task_id in batch), default=0.0)
                    for batch in batches
                )
            except PlanningError as exc:
                issues.append(str(exc))
        deadline = self._effective_deadline(goal, context)
        if deadline is not None:
            remaining = deadline - context.now
            if remaining <= 0:
                issues.append("goal deadline has expired")
            elif estimated > remaining:
                issues.append(
                    f"estimated critical path {estimated:.3f}s exceeds "
                    f"remaining deadline {remaining:.3f}s"
                )
        return PlanValidation(
            valid=not issues,
            issues=self._bounded_issues(issues),
            missing_prerequisites=missing_prerequisites,
            cycles=graph.cycles if graph is not None else (),
            batches=batches,
            estimated_seconds=estimated,
        )

    def plan(
        self,
        goal: Goal,
        strategy: PlanningStrategy,
        context: PlanningContext | None = None,
        *,
        additional_evidence: Sequence[str] = (),
    ) -> Plan:
        context = context if context is not None else PlanningContext(now=self._clock())
        evidence = self._validate_evidence(additional_evidence)
        return self._make_plan(
            goal,
            strategy,
            PlanningRequest(
                goal=goal,
                context=context,
                additional_evidence=evidence,
            ),
        )

    def revise(
        self,
        goal: Goal,
        previous_plan: Plan,
        strategy: PlanningStrategy,
        context: PlanningContext,
        *,
        outcomes: Sequence[TaskOutcome] = (),
        completed_results: Mapping[str, str] | None = None,
        evaluation: EvaluationResult | None = None,
        additional_evidence: Sequence[str] = (),
    ) -> Plan:
        if previous_plan.goal_id != goal.id:
            raise ValidationError("previous plan belongs to another goal")
        if previous_plan.revision >= self.config.max_plan_revisions:
            raise PlanningError("maximum plan revisions reached")
        all_results = dict(previous_plan.completed_results)
        all_results.update(completed_results or {})
        evidence = self._validate_evidence(additional_evidence)
        newly_observed = set(evidence) - set(previous_plan.evidence)
        constraints_changed = context.constraint_signature != previous_plan.constraint_signature
        failed_strategies = {
            outcome.task.strategy_id or previous_plan.strategy_id
            for outcome in outcomes
            if outcome.status in (TaskRunStatus.FAILED, TaskRunStatus.TIMED_OUT)
        }
        if evaluation is not None and not evaluation.passed:
            failed_strategies.add(previous_plan.strategy_id)
        excluded = set(previous_plan.excluded_strategies)
        if newly_observed or constraints_changed:
            excluded.clear()
        else:
            excluded.update(failed_strategies)
        # Explicit new evidence or a changed constraint snapshot allows the
        # planner to reconsider an earlier strategy, but revision caps remain.
        combined_evidence = list(previous_plan.evidence)
        for item in evidence:
            if item not in combined_evidence:
                combined_evidence.append(item)
        request = PlanningRequest(
            goal=goal,
            context=context,
            revision=previous_plan.revision + 1,
            previous_plan=previous_plan,
            completed_results=all_results,
            failures=tuple(outcomes),
            evaluation=evaluation,
            additional_evidence=tuple(evidence),
            excluded_strategy_ids=frozenset(excluded),
        )
        return self._make_plan(
            goal,
            strategy,
            request,
            excluded=frozenset(excluded),
            evidence=tuple(combined_evidence),
            parent_plan_id=previous_plan.id,
        )

    def _make_plan(
        self,
        goal: Goal,
        strategy: PlanningStrategy,
        request: PlanningRequest,
        *,
        excluded: frozenset[str] = frozenset(),
        evidence: tuple[str, ...] = (),
        parent_plan_id: str | None = None,
    ) -> Plan:
        if not isinstance(goal, Goal):
            raise ValidationError("goal must be a Goal")
        if not callable(getattr(strategy, "propose", None)):
            raise ValidationError("strategy must implement propose(request)")
        try:
            proposed = strategy.propose(request)
        except Exception as exc:
            raise PlanningError(f"planning strategy raised {type(exc).__name__}") from exc
        if isinstance(proposed, str | bytes) or not isinstance(proposed, Sequence):
            raise PlanningError(
                "planning strategy must return a finite sequence of candidate plans"
            )
        if len(proposed) > 100:
            raise PlanningError("planning strategy returned too many candidates")
        proposals = tuple(proposed)
        if not proposals:
            raise PlanningError("planning strategy returned no candidate plans")

        completed = dict(request.completed_results)
        candidates: list[_Candidate] = []
        candidate_pairs: list[tuple[PlanProposal, PlanValidation]] = []
        invalid_details = []
        for proposal in proposals:
            if not isinstance(proposal, PlanProposal):
                raise PlanningError("planning strategy must return PlanProposal values")
            if proposal.strategy_id in request.excluded_strategy_ids:
                invalid_details.append(f"excluded strategy {proposal.strategy_id}")
                continue
            tasks = self._prepare_tasks(proposal, completed)
            normalized = PlanProposal(proposal.strategy_id, tasks, proposal.rationale)
            validation = self.validate(
                goal, normalized, request.context, completed_results=completed
            )
            candidate_pairs.append((normalized, validation))
            if validation.valid:
                candidates.append(_Candidate(normalized, validation, tasks))
            else:
                invalid_details.extend(validation.issues)
        if not candidates:
            details = "; ".join(invalid_details[:5]) or "no constraint-satisfying candidate"
            raise PlanningError(f"no valid plan available: {details}")

        effective_context = replace(
            request.context,
            max_parallel_tasks=min(
                request.context.max_parallel_tasks, self.config.max_parallel_tasks
            ),
        )
        selected_index, decision = self.decisions.choose_plan(
            goal, candidate_pairs, effective_context
        )
        selected_proposal, selected_validation = candidate_pairs[selected_index]
        if not selected_validation.valid:
            raise PlanningError("decision engine selected an invalid plan")
        selected = _Candidate(selected_proposal, selected_validation, selected_proposal.tasks)
        return Plan(
            id=f"plan-{uuid.uuid4().hex[:12]}",
            goal_id=goal.id,
            strategy_id=selected.proposal.strategy_id,
            revision=request.revision,
            tasks=selected.tasks,
            batches=selected.validation.batches,
            estimated_seconds=selected.validation.estimated_seconds,
            max_parallel_tasks=effective_context.max_parallel_tasks,
            resource_capacities=effective_context.resource_capacities,
            deadline_at=self._effective_deadline(goal, request.context),
            completed_results=completed,
            excluded_strategies=excluded,
            evidence=evidence or request.additional_evidence,
            constraint_signature=request.context.constraint_signature,
            parent_plan_id=parent_plan_id,
            rationale=selected.proposal.rationale,
            decision=decision,
            created_at=self._clock(),
        )

    @staticmethod
    def _prepare_tasks(
        proposal: PlanProposal, completed: Mapping[str, str]
    ) -> tuple[TaskSpec, ...]:
        prepared = []
        for task in proposal.tasks:
            if task.id in completed:
                continue  # preserve successful work; never re-run its task ID
            if not task.strategy_id:
                from dataclasses import replace

                task = replace(task, strategy_id=proposal.strategy_id)
            prepared.append(task)
        return tuple(prepared)

    @staticmethod
    def _bounded_issue(issue: str) -> str:
        return issue if len(issue) <= 4096 else issue[:4078] + "...[truncated]"

    @classmethod
    def _bounded_issues(cls, issues: Sequence[str]) -> tuple[str, ...]:
        bounded = [cls._bounded_issue(issue) for issue in issues[:9999]]
        if len(issues) > 9999:
            bounded.append(f"{len(issues) - 9999} additional issue(s) omitted")
        return tuple(bounded)

    @staticmethod
    def _effective_deadline(goal: Goal, context: PlanningContext) -> float | None:
        values = [value for value in (goal.deadline_at, context.deadline_at) if value is not None]
        return min(values) if values else None

    @staticmethod
    def _validate_evidence(evidence: Sequence[str]) -> tuple[str, ...]:
        if (
            isinstance(evidence, str | bytes)
            or not isinstance(evidence, Sequence)
            or len(evidence) > 1000
        ):
            raise ValidationError("additional_evidence must be a sequence of at most 1000 strings")
        unique = []
        for item in evidence:
            validate_input(item, field="additional evidence", max_len=4096)
            if not item.strip():
                raise ValidationError("additional evidence entries must not be empty")
            if item not in unique:
                unique.append(item)
        return tuple(unique)
