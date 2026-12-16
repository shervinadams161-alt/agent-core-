"""Deterministic planning strategies; no provider/model dependency."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import replace

from agent_core.errors import ValidationError
from agent_core.reasoning._validators import validate_input
from agent_core.reasoning.models import PlanProposal, TaskOutcome, TaskRunStatus, TaskSpec
from agent_core.reasoning.planning import PlanningRequest


class DeterministicPlanningStrategy:
    """Small predictable default planner for explicit/simple text requests.

    Initial decomposition splits only on newlines, semicolons, or the
    explicit connector ``then``. This deliberately avoids pretending to
    understand arbitrary natural language. Applications can inject a richer
    ``PlanningStrategy`` without changing execution or provider abstractions.
    """

    strategy_id = "deterministic-linear-v1"

    def __init__(self, alternatives: Sequence[PlanProposal] = ()) -> None:
        self.alternatives = tuple(alternatives)
        if any(not isinstance(item, PlanProposal) for item in self.alternatives):
            raise ValidationError("alternatives must contain PlanProposal instances")

    def propose(self, request: PlanningRequest) -> tuple[PlanProposal, ...]:
        if request.previous_plan is None:
            return (self._initial_proposal(request), *self.alternatives)
        if request.evaluation is not None and not request.evaluation.passed:
            return (self._evaluation_followup(request),)
        failures = [
            outcome
            for outcome in request.failures
            if outcome.status in (TaskRunStatus.FAILED, TaskRunStatus.TIMED_OUT)
        ]
        if failures:
            return (self._failure_recovery(request, failures),)
        return ()

    def _initial_proposal(self, request: PlanningRequest) -> PlanProposal:
        parts = [
            item.strip()
            for item in re.split(
                r"\n+|;\s*|\s+then\s+", request.goal.description, flags=re.IGNORECASE
            )
            if item.strip()
        ]
        if not parts:
            parts = [request.goal.description.strip()]
        tasks: list[TaskSpec] = []
        previous: tuple[str, ...] = ()
        for index, part in enumerate(parts, start=1):
            task_id = f"step-{index}"
            tasks.append(
                TaskSpec(
                    id=task_id,
                    description=part,
                    action="complete",
                    dependencies=previous,
                    priority=request.goal.priority,
                    strategy_id=self.strategy_id,
                )
            )
            previous = (task_id,)
        return PlanProposal(
            strategy_id=self.strategy_id,
            tasks=tuple(tasks),
            rationale="Split explicit separators into a deterministic sequential plan.",
        )

    @staticmethod
    def _failure_recovery(
        request: PlanningRequest, failures: Sequence[TaskOutcome]
    ) -> PlanProposal:
        previous_plan = request.previous_plan
        if previous_plan is None:
            raise ValidationError("failure recovery requires a previous plan")
        failed_ids = {outcome.task.id for outcome in failures}
        recovered: list[TaskSpec] = []
        for task in previous_plan.tasks:
            if task.id in request.completed_results:
                continue
            if task.id in failed_ids:
                outcome = next(item for item in failures if item.task.id == task.id)
                failure_text = outcome.error or outcome.status.value
                description = (
                    f"Use a different approach for the unfinished objective: {task.description}. "
                    f"The earlier approach failed ({failure_text})."
                )
                validate_input(description, field="recovery description", max_len=100_000)
                recovered.append(
                    replace(
                        task,
                        description=description,
                        action="recover",
                        strategy_id="fallback-recovery-v1",
                    )
                )
            else:
                # Pending/skipped nodes have not yet failed; preserve their
                # original action and dependencies after failed prerequisites recover.
                recovered.append(task)
        return PlanProposal(
            strategy_id="fallback-recovery-v1",
            tasks=tuple(recovered),
            rationale=(
                "Replace failed steps with an explicit recovery action and "
                "preserve unfinished dependants."
            ),
        )

    @staticmethod
    def _evaluation_followup(request: PlanningRequest) -> PlanProposal:
        result = request.evaluation
        assert result is not None
        missing = "; ".join(
            result.missing + tuple(f"forbidden: {item}" for item in result.forbidden_matches)
        )
        task_id = f"evaluation-followup-{request.revision}"
        dependencies = tuple(request.completed_results)
        evidence = "; ".join(request.additional_evidence)
        description = f"Improve the completed result to satisfy these explicit criteria: {missing}."
        if evidence:
            description += f" Additional evidence: {evidence}."
        return PlanProposal(
            strategy_id="evaluation-followup-v1",
            tasks=(
                TaskSpec(
                    id=task_id,
                    description=description,
                    action="improve",
                    dependencies=dependencies,
                    priority=request.goal.priority,
                    strategy_id="evaluation-followup-v1",
                ),
            ),
            rationale=(
                "An explicit evaluation criterion was unmet; request one bounded " "follow-up task."
            ),
        )


class ScriptedPlanningStrategy:
    """Deterministic test/example strategy returning configured candidates by revision."""

    def __init__(self, proposals_by_revision: Mapping[int, Sequence[PlanProposal]]) -> None:
        copied = {}
        for revision, proposals in proposals_by_revision.items():
            if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
                raise ValidationError("revision keys must be non-negative integers")
            values = tuple(proposals)
            if any(not isinstance(proposal, PlanProposal) for proposal in values):
                raise ValidationError("scripted proposals must be PlanProposal instances")
            copied[revision] = values
        self._proposals = copied

    def propose(self, request: PlanningRequest) -> tuple[PlanProposal, ...]:
        return self._proposals.get(request.revision, ())
