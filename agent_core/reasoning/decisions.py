"""Constraint-aware decision records with bounded in-memory history."""

from __future__ import annotations

import threading
import uuid
from collections import deque
from collections.abc import Sequence

from agent_core.errors import PlanningError, ValidationError
from agent_core.reasoning._validators import validate_identifier, validate_input
from agent_core.reasoning.config import ReasoningConfig
from agent_core.reasoning.models import (
    DecisionRecord,
    Goal,
    PlanningContext,
    PlanProposal,
    PlanValidation,
)


class DecisionEngine:
    """Selects among validated options and records rationale/confidence metadata."""

    def __init__(self, config: ReasoningConfig | None = None) -> None:
        self.config = config if config is not None else ReasoningConfig()
        if not isinstance(self.config, ReasoningConfig):
            raise ValidationError("config must be a ReasoningConfig")
        self._lock = threading.Lock()
        self._history: deque[DecisionRecord] = deque(maxlen=self.config.max_decisions)

    def choose_plan(
        self,
        goal: Goal,
        candidates: Sequence[tuple[PlanProposal, PlanValidation]],
        context: PlanningContext,
    ) -> tuple[int, DecisionRecord]:
        feasible = [
            (index, proposal, validation)
            for index, (proposal, validation) in enumerate(candidates)
            if validation.valid
        ]
        if not feasible:
            raise PlanningError("decision engine received no valid plan candidates")
        scores = {
            index: (
                validation.estimated_seconds,
                len(proposal.tasks),
                sum(sum(task.resources.values()) for task in proposal.tasks),
                -sum(task.priority for task in proposal.tasks),
            )
            for index, proposal, validation in feasible
        }
        selected_index, selected_proposal, selected_validation = min(
            feasible,
            key=lambda item: (scores[item[0]], item[0]),
        )
        ordered = sorted(scores.values())
        if len(ordered) == 1:
            confidence = 1.0
        elif ordered[0] == ordered[1]:
            confidence = 0.5
        else:
            confidence = min(
                0.99,
                0.5 + (ordered[1][0] - ordered[0][0]) / (2 * max(ordered[1][0], 1.0)),
            )
        options = tuple(
            f"{proposal.strategy_id}: {len(proposal.tasks)} tasks, "
            f"~{validation.estimated_seconds:.3f}s"
            for proposal, validation in candidates
            if validation.valid
        )
        rationale = (
            f"Selected {selected_proposal.strategy_id} from {len(feasible)} feasible option(s); "
            "all candidates were checked against dependencies, prerequisites, "
            "resources, and deadline. "
            "Ranking minimizes estimated critical-path duration, then task count "
            "and resource demand; "
            "remaining ties prefer higher aggregate task priority."
        )
        record = self.record(
            goal_id=goal.id,
            decision_type="plan_selection",
            chosen_option=selected_proposal.strategy_id,
            rationale=rationale,
            confidence=confidence,
            constraints={
                "max_parallel_tasks": str(context.max_parallel_tasks),
                "resource_capacities": self._bounded_constraint(
                    sorted(context.resource_capacities.items())
                ),
                "available_prerequisites": self._bounded_constraint(
                    sorted(context.available_prerequisites)
                ),
                "estimated_seconds": f"{selected_validation.estimated_seconds:.6f}",
                "goal_priority": str(goal.priority),
            },
            considered_options=options,
        )
        return selected_index, record

    def record(
        self,
        *,
        goal_id: str,
        decision_type: str,
        chosen_option: str,
        rationale: str,
        confidence: float,
        constraints: dict[str, str] | None = None,
        considered_options: Sequence[str] = (),
    ) -> DecisionRecord:
        validate_identifier(goal_id, field="goal_id")
        validate_identifier(decision_type, field="decision_type")
        validate_identifier(chosen_option, field="chosen_option")
        validate_input(rationale, field="decision rationale", max_len=4096)
        record = DecisionRecord(
            id=f"decision-{uuid.uuid4().hex[:12]}",
            goal_id=goal_id,
            decision_type=decision_type,
            chosen_option=chosen_option,
            rationale=rationale,
            confidence=confidence,
            constraints=constraints or {},
            considered_options=tuple(considered_options),
        )
        with self._lock:
            self._history.append(record)
        return record

    @staticmethod
    def _bounded_constraint(value: object) -> str:
        text = str(value)
        return text if len(text) <= 1024 else text[:1008] + "...[truncated]"

    def history(self, *, goal_id: str | None = None) -> list[DecisionRecord]:
        if goal_id is not None:
            validate_identifier(goal_id, field="goal_id")
        with self._lock:
            records = list(self._history)
        return [record for record in records if goal_id is None or record.goal_id == goal_id]
