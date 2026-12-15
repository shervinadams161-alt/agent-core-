"""Goal-oriented orchestration loop combining planning, execution and evaluation."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Protocol

from agent_core.errors import PlanningError, ValidationError
from agent_core.reasoning._validators import SecretRedactor
from agent_core.reasoning.bridge import PlanOrchestrator, ThreadPoolPlanOrchestrator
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
from agent_core.reasoning.models import (
    DecisionRecord,
    EvaluationResult,
    ExecutionStatus,
    Goal,
    GoalStatus,
    Plan,
    PlanningContext,
    TaskOutcome,
    TaskSpec,
)
from agent_core.reasoning.planning import PlanningEngine, PlanningStrategy
from agent_core.reasoning.strategies import DeterministicPlanningStrategy


@dataclass(frozen=True)
class GoalRunResult:
    goal_id: str
    status: GoalStatus
    output: str
    plan_history: tuple[Plan, ...]
    task_outcomes: Mapping[str, TaskOutcome]
    task_history: tuple[TaskOutcome, ...]
    evaluations: tuple[EvaluationResult, ...]
    decisions: tuple[DecisionRecord, ...]
    revisions: int
    evaluation_rounds: int
    error: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "plan_history", tuple(self.plan_history))
        object.__setattr__(self, "task_outcomes", MappingProxyType(dict(self.task_outcomes)))
        object.__setattr__(self, "task_history", tuple(self.task_history))
        object.__setattr__(self, "evaluations", tuple(self.evaluations))
        object.__setattr__(self, "decisions", tuple(self.decisions))


class _AgentConfigProto(Protocol):
    default_timeout: float


class _RunnableAgent(Protocol):
    config: _AgentConfigProto

    def run(self, prompt: str, *, timeout: float) -> str: ...


class GoalRunner:
    """Runs a goal through separate planning, execution, and evaluation layers."""

    def __init__(
        self,
        goals: GoalManager,
        orchestrator: PlanOrchestrator | None = None,
        *,
        config: ReasoningConfig | None = None,
        planning_engine: PlanningEngine | None = None,
        evaluator: Evaluator | None = None,
        default_handler: TaskHandler | None = None,
        agent: _RunnableAgent | None = None,
        clock: Callable[[], float] = time.time,
    ):
        if not isinstance(goals, GoalManager):
            raise ValidationError("goals must be a GoalManager")
        if orchestrator is None:
            orchestrator = ThreadPoolPlanOrchestrator()
        if not isinstance(orchestrator, PlanOrchestrator):
            raise ValidationError("orchestrator must implement PlanOrchestrator")
        self.config = config if config is not None else ReasoningConfig()
        if not isinstance(self.config, ReasoningConfig):
            raise ValidationError("config must be a ReasoningConfig")
        self.goals = goals
        self.orchestrator = orchestrator
        self.planning_engine = (
            planning_engine
            if planning_engine is not None
            else PlanningEngine(self.config, clock=clock)
        )
        if not isinstance(self.planning_engine, PlanningEngine):
            raise ValidationError("planning_engine must be a PlanningEngine")
        self.evaluator = evaluator if evaluator is not None else SelfEvaluator()
        if not callable(getattr(self.evaluator, "evaluate", None)):
            raise ValidationError("evaluator must implement evaluate(output, criteria)")
        if agent is not None:
            if not callable(getattr(agent, "run", None)):
                raise ValidationError("agent must implement run(prompt, timeout=...)")
            agent_config = getattr(agent, "config", None)
            agent_timeout = getattr(agent_config, "default_timeout", None)
            if (
                isinstance(agent_timeout, bool)
                or not isinstance(agent_timeout, int | float)
                or not math.isfinite(float(agent_timeout))
                or agent_timeout <= 0
            ):
                raise ValidationError(
                    "agent.config.default_timeout must be a finite positive number"
                )
        self.default_handler = default_handler
        self.agent: _RunnableAgent | None = agent
        self.clock = clock
        self.decisions: DecisionEngine = self.planning_engine.decisions
        self.executor = PlanExecutor(orchestrator, self.config, clock=clock)

    def run_goal(
        self,
        goal_id: str,
        *,
        strategy: PlanningStrategy | None = None,
        handler: TaskHandler | None = None,
        context: PlanningContext | Callable[[], PlanningContext] | None = None,
        additional_evidence: Sequence[str] = (),
        evidence_provider: Callable[[PlanExecutionResult], Sequence[str]] | None = None,
    ) -> GoalRunResult:
        """Plan and execute a goal, revising only within configured bounds.

        ``context`` may be a snapshot or a provider called before each plan;
        the latter supports externally changed resource/prerequisite constraints.
        ``evidence_provider`` may return genuinely new evidence after a plan
        execution; without new evidence, failed strategy IDs are excluded.
        """
        goal = self.goals.get(goal_id)
        self.goals.expire_due(now=self._now())
        goal = self.goals.get(goal_id)
        if goal.status != GoalStatus.ACTIVE:
            return self._empty_result(goal, error=goal.error)
        unfinished_children = [
            child for child in self.goals.children(goal_id) if child.status != GoalStatus.COMPLETED
        ]
        if unfinished_children:
            raise ValidationError("child goals must complete before running their parent goal")

        chosen_strategy = strategy if strategy is not None else DeterministicPlanningStrategy()
        chosen_handler = handler
        if chosen_handler is None:
            if self.default_handler is not None:
                chosen_handler = self.default_handler
            elif self.agent is not None:
                chosen_handler = self._agent_handler
            else:
                raise ValidationError("provide a TaskHandler, default_handler, or agent")
        if not callable(getattr(chosen_strategy, "propose", None)):
            raise ValidationError("strategy must implement propose(request)")
        if evidence_provider is not None and not callable(evidence_provider):
            raise ValidationError("evidence_provider must be callable")

        cancellation = self.goals.cancellation_event(goal_id)
        plans: list[Plan] = []
        task_outcomes: dict[str, TaskOutcome] = {}
        task_history: list[TaskOutcome] = []
        all_outputs: dict[str, str] = {}
        known_specs: dict[str, TaskSpec] = {}
        evaluations: list[EvaluationResult] = []
        decisions: list[DecisionRecord] = []
        revisions = 0
        evaluation_rounds = 0

        try:
            initial_evidence = additional_evidence
            active_context = self._context_for(goal, context)
            plan = self.planning_engine.plan(
                goal,
                chosen_strategy,
                active_context,
                additional_evidence=initial_evidence,
            )
            while True:
                plans.append(plan)
                known_specs.update({task.id: task for task in plan.tasks})
                if plan.decision is not None:
                    decisions.append(plan.decision)
                execution = self.executor.execute(
                    plan,
                    chosen_handler,
                    cancellation_event=cancellation,
                )
                all_outputs.update(execution.outputs)
                task_outcomes.update(execution.outcomes)
                task_history.extend(execution.outcomes.values())

                self.goals.expire_due(now=self._now())
                latest_goal = self.goals.get(goal_id)
                if latest_goal.status == GoalStatus.CANCELLED:
                    return self._result(
                        goal_id,
                        GoalStatus.CANCELLED,
                        plans,
                        task_outcomes,
                        task_history,
                        evaluations,
                        decisions,
                        revisions,
                        evaluation_rounds,
                        latest_goal.error or execution.error,
                    )
                if latest_goal.status == GoalStatus.EXPIRED:
                    return self._result(
                        goal_id,
                        GoalStatus.EXPIRED,
                        plans,
                        task_outcomes,
                        task_history,
                        evaluations,
                        decisions,
                        revisions,
                        evaluation_rounds,
                        latest_goal.error,
                    )
                if execution.status == ExecutionStatus.CANCELLED:
                    if latest_goal.status == GoalStatus.ACTIVE:
                        self.goals.cancel(goal_id)
                        latest_goal = self.goals.get(goal_id)
                    return self._result(
                        goal_id,
                        latest_goal.status,
                        plans,
                        task_outcomes,
                        task_history,
                        evaluations,
                        decisions,
                        revisions,
                        evaluation_rounds,
                        latest_goal.error or execution.error,
                    )

                if execution.status != ExecutionStatus.SUCCEEDED:
                    if revisions >= self.config.max_plan_revisions:
                        return self._fail(
                            goal_id,
                            execution.error or execution.status.value,
                            plans,
                            task_outcomes,
                            task_history,
                            evaluations,
                            decisions,
                            revisions,
                            evaluation_rounds,
                        )
                    evidence = evidence_provider(execution) if evidence_provider is not None else ()
                    active_context = self._context_for(goal, context)
                    try:
                        plan = self.planning_engine.revise(
                            goal,
                            plan,
                            chosen_strategy,
                            active_context,
                            outcomes=tuple(execution.outcomes.values()),
                            completed_results=all_outputs,
                            additional_evidence=evidence,
                        )
                    except PlanningError as exc:
                        return self._fail(
                            goal_id,
                            str(exc),
                            plans,
                            task_outcomes,
                            task_history,
                            evaluations,
                            decisions,
                            revisions,
                            evaluation_rounds,
                        )
                    revisions += 1
                    continue

                output = self._aggregate_output(known_specs, all_outputs)
                try:
                    evaluation = self.evaluator.evaluate(output, goal.criteria)
                except Exception as exc:
                    return self._fail(
                        goal_id,
                        f"evaluation failed: {type(exc).__name__}",
                        plans,
                        task_outcomes,
                        task_history,
                        evaluations,
                        decisions,
                        revisions,
                        evaluation_rounds,
                    )
                if not isinstance(evaluation, EvaluationResult):
                    return self._fail(
                        goal_id,
                        "evaluator returned an invalid result",
                        plans,
                        task_outcomes,
                        task_history,
                        evaluations,
                        decisions,
                        revisions,
                        evaluation_rounds,
                    )
                evaluations.append(evaluation)
                can_continue = (
                    evaluation.additional_work_justified
                    and evaluation_rounds < self.config.max_evaluation_rounds
                    and revisions < self.config.max_plan_revisions
                )
                eval_decision = self.decisions.record(
                    goal_id=goal_id,
                    decision_type="self_evaluation",
                    chosen_option="complete"
                    if evaluation.passed
                    else ("request_additional_work" if can_continue else "stop"),
                    rationale=(
                        "All explicit acceptance criteria passed."
                        if evaluation.passed
                        else (
                            "At least one explicit criterion is incomplete; "
                            "a bounded follow-up is justified."
                            if can_continue
                            else "Evaluation failed and no configured follow-up remains."
                        )
                    ),
                    confidence=evaluation.confidence,
                    constraints={
                        "passed": str(evaluation.passed),
                        "missing": "; ".join(evaluation.missing)[:1024],
                        "evaluation_rounds": str(evaluation_rounds),
                        "max_evaluation_rounds": str(self.config.max_evaluation_rounds),
                    },
                    considered_options=("complete", "request_additional_work", "stop"),
                )
                decisions.append(eval_decision)
                if evaluation.passed:
                    self.goals.expire_due(now=self._now())
                    latest_goal = self.goals.get(goal_id)
                    if latest_goal.status != GoalStatus.ACTIVE:
                        return self._result(
                            goal_id,
                            latest_goal.status,
                            plans,
                            task_outcomes,
                            task_history,
                            evaluations,
                            decisions,
                            revisions,
                            evaluation_rounds,
                            latest_goal.error,
                        )
                    try:
                        completed_goal = self.goals.complete(
                            goal_id, result=output, evaluation=evaluation
                        )
                    except ValidationError:
                        latest_goal = self.goals.get(goal_id)
                        if latest_goal.status != GoalStatus.ACTIVE:
                            return self._result(
                                goal_id,
                                latest_goal.status,
                                plans,
                                task_outcomes,
                                task_history,
                                evaluations,
                                decisions,
                                revisions,
                                evaluation_rounds,
                                latest_goal.error,
                            )
                        raise
                    return self._result(
                        goal_id,
                        completed_goal.status,
                        plans,
                        task_outcomes,
                        task_history,
                        evaluations,
                        decisions,
                        revisions,
                        evaluation_rounds,
                        completed_goal.error,
                    )
                if not can_continue:
                    reason = "evaluation incomplete: " + ", ".join(evaluation.missing[:10])
                    return self._fail(
                        goal_id,
                        reason,
                        plans,
                        task_outcomes,
                        task_history,
                        evaluations,
                        decisions,
                        revisions,
                        evaluation_rounds,
                    )

                evidence = evidence_provider(execution) if evidence_provider is not None else ()
                active_context = self._context_for(goal, context)
                try:
                    plan = self.planning_engine.revise(
                        goal,
                        plan,
                        chosen_strategy,
                        active_context,
                        outcomes=tuple(execution.outcomes.values()),
                        completed_results=all_outputs,
                        evaluation=evaluation,
                        additional_evidence=evidence,
                    )
                except PlanningError as exc:
                    return self._fail(
                        goal_id,
                        str(exc),
                        plans,
                        task_outcomes,
                        task_history,
                        evaluations,
                        decisions,
                        revisions,
                        evaluation_rounds,
                    )
                revisions += 1
                evaluation_rounds += 1
        except PlanningError as exc:
            return self._fail(
                goal_id,
                str(exc),
                plans,
                task_outcomes,
                task_history,
                evaluations,
                decisions,
                revisions,
                evaluation_rounds,
            )

    def _agent_handler(self, task: TaskSpec, context: TaskContext) -> str:
        assert self.agent is not None
        pieces = [f"Action: {task.action}", f"Task: {task.description}"]
        if context.dependency_results:
            pieces.append("Results from declared prerequisites:")
            pieces.extend(f"{key}: {value}" for key, value in context.dependency_results.items())
        prompt = "\n".join(pieces)
        if len(prompt) > 100_000:
            prompt = prompt[:99_980] + "...[truncated]"
        return self.agent.run(
            prompt, timeout=min(context.timeout, self.agent.config.default_timeout)
        )

    def _context_for(
        self,
        goal: Goal,
        source: PlanningContext | Callable[[], PlanningContext] | None,
    ) -> PlanningContext:
        current: PlanningContext | None
        current = source() if callable(source) else source
        if current is None:
            max_parallel = min(self.config.max_parallel_tasks, self.orchestrator.config.max_workers)
            return PlanningContext(
                resource_capacities={"cpu": max_parallel},
                max_parallel_tasks=max_parallel,
                deadline_at=goal.deadline_at,
                now=self._now(),
            )
        if not isinstance(current, PlanningContext):
            raise ValidationError("context must be PlanningContext or a context provider")
        max_parallel = min(
            current.max_parallel_tasks,
            self.config.max_parallel_tasks,
            self.orchestrator.config.max_workers,
        )
        deadline_values = [
            value for value in (goal.deadline_at, current.deadline_at) if value is not None
        ]
        return replace(
            current,
            max_parallel_tasks=max_parallel,
            deadline_at=min(deadline_values) if deadline_values else None,
            now=self._now(),
        )

    def _now(self) -> float:
        return float(self.goals.now())

    @staticmethod
    def _aggregate_output(specs: Mapping[str, TaskSpec], outputs: Mapping[str, str]) -> str:
        depended_on = {dependency for task in specs.values() for dependency in task.dependencies}
        sinks = [task_id for task_id in specs if task_id not in depended_on]
        selected = [outputs[task_id] for task_id in sinks if task_id in outputs]
        if not selected:
            selected = list(outputs.values())
        output = "\n".join(selected)
        if len(output) > 100_000:
            return output[:99_980] + "...[truncated]"
        return output

    def _fail(
        self,
        goal_id: str,
        error: str,
        plans: Sequence[Plan],
        outcomes: Mapping[str, TaskOutcome],
        history: Sequence[TaskOutcome],
        evaluations: Sequence[EvaluationResult],
        decisions: Sequence[DecisionRecord],
        revisions: int,
        evaluation_rounds: int,
    ) -> GoalRunResult:
        self.goals.expire_due(now=self._now())
        goal = self.goals.get(goal_id)
        if goal.status == GoalStatus.ACTIVE:
            goal = self.goals.fail(goal_id, SecretRedactor.redact(error))
        return self._result(
            goal_id,
            goal.status,
            plans,
            outcomes,
            history,
            evaluations,
            decisions,
            revisions,
            evaluation_rounds,
            goal.error,
        )

    def _empty_result(self, goal: Goal, *, error: str | None = None) -> GoalRunResult:
        return self._result(goal.id, goal.status, (), {}, (), (), (), 0, 0, error)

    def _result(
        self,
        goal_id: str,
        status: GoalStatus,
        plans: Sequence[Plan],
        outcomes: Mapping[str, TaskOutcome],
        history: Sequence[TaskOutcome],
        evaluations: Sequence[EvaluationResult],
        decisions: Sequence[DecisionRecord],
        revisions: int,
        evaluation_rounds: int,
        error: str | None = None,
    ) -> GoalRunResult:
        return GoalRunResult(
            goal_id=goal_id,
            status=status,
            output=self._aggregate_output(
                {task.id: task for plan in plans for task in plan.tasks},
                {
                    key: outcome.result
                    for key, outcome in outcomes.items()
                    if outcome.result is not None
                },
            ),
            plan_history=tuple(plans),
            task_outcomes=outcomes,
            task_history=tuple(history),
            evaluations=tuple(evaluations),
            decisions=tuple(decisions),
            revisions=revisions,
            evaluation_rounds=evaluation_rounds,
            error=SecretRedactor.redact(error) if error else None,
        )
