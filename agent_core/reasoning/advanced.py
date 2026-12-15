"""Advanced reasoning extensions: hierarchical planning, confidence tracking,
and model-backed strategies."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

from ..ids import model_request_id as new_model_request_id
from ..providers.base import ModelMessage, ModelRequest
from ..providers.router import ModelRouter
from .goals import GoalManager
from .models import (
    Goal,
    PlanProposal,
    TaskSpec,
)
from .planning import PlanningRequest, PlanningStrategy


@dataclass(frozen=True, slots=True)
class ResourceBudget:
    max_steps: int = 16
    max_tokens: int = 8192
    max_duration_s: float = 60.0


@dataclass(frozen=True, slots=True)
class ConfidenceAssessment:
    confidence: float
    uncertainty: float
    rationale: str
    should_replan: bool


class ConfidenceTracker:
    """Tracks confidence and uncertainty across planning revisions and outcomes."""

    def __init__(self, *, replan_threshold: float = 0.55) -> None:
        self.replan_threshold = replan_threshold
        self._history: list[ConfidenceAssessment] = []

    def assess(
        self,
        *,
        succeeded_steps: int,
        failed_steps: int,
        total_steps: int,
        evaluation_score: float | None = None,
    ) -> ConfidenceAssessment:
        if total_steps <= 0:
            conf = 0.5
        else:
            completion_ratio = succeeded_steps / total_steps
            penalty = (failed_steps / total_steps) * 0.5
            conf = max(0.0, min(1.0, completion_ratio - penalty))
        if evaluation_score is not None:
            conf = max(0.0, min(1.0, 0.5 * conf + 0.5 * evaluation_score))
        uncertainty = round(1.0 - conf, 4)
        conf = round(conf, 4)
        assessment = ConfidenceAssessment(
            confidence=conf,
            uncertainty=uncertainty,
            rationale=f"succeeded={succeeded_steps}/{total_steps}, failed={failed_steps}",
            should_replan=conf < self.replan_threshold and failed_steps > 0,
        )
        self._history.append(assessment)
        return assessment

    @property
    def history(self) -> tuple[ConfidenceAssessment, ...]:
        return tuple(self._history)


class HierarchicalGoalPlanner:
    """Decomposes a parent goal into hierarchical sub-goals and resource-bounded TaskSpecs."""

    def __init__(self, goals: GoalManager) -> None:
        self._goals = goals

    def decompose(
        self,
        parent_goal: Goal,
        subgoal_specs: Sequence[tuple[str, str]],
        *,
        budget: ResourceBudget | None = None,
    ) -> tuple[Goal, ...]:
        effective_budget = budget or ResourceBudget()
        if len(subgoal_specs) > effective_budget.max_steps:
            raise ValueError(
                f"Subgoal count {len(subgoal_specs)} exceeds resource budget "
                f"max_steps={effective_budget.max_steps}"
            )
        created: list[Goal] = []
        for title, description in subgoal_specs:
            child = self._goals.create(
                f"{title}: {description}",
                parent_id=parent_goal.id,
                criteria=parent_goal.criteria,
            )
            created.append(child)
        return tuple(created)


class ModelBackedPlanningStrategy(PlanningStrategy):
    """PlanningStrategy backed by ModelRouter with deterministic fallback."""

    def __init__(
        self,
        router: ModelRouter,
        *,
        model: str = "mock-fast",
        fallback: PlanningStrategy | None = None,
    ) -> None:
        self._router = router
        self._model = model
        self._fallback = fallback

    def propose(self, request: PlanningRequest) -> Sequence[PlanProposal]:
        prompt = (
            f"Goal: {request.goal.description}\n"
            f"Description: {request.goal.description}\n"
            f"Revision: {request.revision}\n"
            "Return JSON list of steps with keys: task_id, title, description, depends_on."
        )
        try:
            res = self._router.generate(
                ModelRequest(
                    request_id=new_model_request_id(),
                    model=self._model,
                    messages=(ModelMessage(role="user", content=prompt),),
                    max_output_tokens=512,
                )
            )
            parsed = json.loads(res.response.content)
            if isinstance(parsed, list) and parsed:
                tasks = tuple(
                    TaskSpec(
                        id=str(item.get("task_id") or f"step_{i}"),
                        description=str(
                            item.get("description") or item.get("title") or f"Step {i}"
                        ),
                        dependencies=tuple(item.get("depends_on") or ()),
                    )
                    for i, item in enumerate(parsed, start=1)
                )
                return (
                    PlanProposal(
                        strategy_id="model_backed_primary",
                        tasks=tasks,
                        rationale=f"Model-generated plan for {request.goal.description}",
                    ),
                )
        except Exception:
            pass
        if self._fallback is not None:
            return self._fallback.propose(request)
        # Deterministic single-step + verification fallback
        return (
            PlanProposal(
                strategy_id="deterministic_fallback",
                tasks=(
                    TaskSpec(
                        id="execute",
                        description=request.goal.description,
                        dependencies=(),
                    ),
                    TaskSpec(
                        id="verify",
                        description="Verify completion criteria",
                        dependencies=("execute",),
                    ),
                ),
                rationale=f"Execute and verify: {request.goal.description}",
            ),
        )
