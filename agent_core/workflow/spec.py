"""Typed workflow specifications, conditions, compensations, and plan compilation."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ..errors import ValidationError
from ..reasoning.models import Plan


@dataclass(frozen=True, slots=True)
class Condition:
    """Predicate evaluated against completed step outputs before running a step."""

    predicate: Callable[[Mapping[str, Any]], bool]
    description: str = ""

    def evaluate(self, outputs: Mapping[str, Any]) -> bool:
        return bool(self.predicate(outputs))


@dataclass(frozen=True, slots=True)
class Compensation:
    """Rollback handler invoked if a downstream step fails."""

    handler: Callable[[Mapping[str, Any]], Any]
    description: str = ""


@dataclass(frozen=True, slots=True)
class WorkflowStep:
    step_id: str
    action: Callable[[Mapping[str, Any]], Any]
    depends_on: tuple[str, ...] = ()
    priority: int = 0
    max_retries: int = 0
    timeout_s: float | None = None
    condition: Condition | None = None
    compensation: Compensation | None = None
    idempotency_key: str | None = None
    canonical_task_id: str | None = None
    on_cancel: Callable[[], None] | None = None
    on_timeout: Callable[[], None] | None = None
    recover: Callable[[], tuple[str, Any]] | None = None


def _validate_positive_seconds(field: str, value: object) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValidationError(f"{field} must be a finite positive number")
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite or value <= 0:
        raise ValidationError(f"{field} must be a finite positive number")


@dataclass(frozen=True, slots=True)
class WorkflowSpec:
    workflow_id: str
    version: str = "1.0.0"
    steps: tuple[WorkflowStep, ...] = ()
    deadline_s: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.workflow_id, str) or not self.workflow_id.strip():
            raise ValidationError("workflow_id must be non-empty")
        if not isinstance(self.version, str) or not self.version.strip():
            raise ValidationError("workflow version must be non-empty")
        _validate_positive_seconds("deadline_s", self.deadline_s)
        seen: set[str] = set()
        for step in self.steps:
            if not isinstance(step.step_id, str) or not step.step_id.strip():
                raise ValidationError("step_id must be non-empty")
            if step.step_id == "__meta__":
                raise ValidationError("Step id '__meta__' is reserved for workflow metadata")
            if not callable(step.action):
                raise ValidationError(f"Step {step.step_id!r} action must be callable")
            if step.canonical_task_id is not None and (
                not isinstance(step.canonical_task_id, str) or not step.canonical_task_id.strip()
            ):
                raise ValidationError(f"Step {step.step_id!r} canonical_task_id must be non-empty")
            if step.on_cancel is not None and not callable(step.on_cancel):
                raise ValidationError(f"Step {step.step_id!r} on_cancel must be callable")
            if step.on_timeout is not None and not callable(step.on_timeout):
                raise ValidationError(f"Step {step.step_id!r} on_timeout must be callable")
            if step.recover is not None and not callable(step.recover):
                raise ValidationError(f"Step {step.step_id!r} recover must be callable")
            if (
                isinstance(step.max_retries, bool)
                or not isinstance(step.max_retries, int)
                or step.max_retries < 0
            ):
                raise ValidationError(
                    f"Step {step.step_id!r} max_retries must be a non-negative integer"
                )
            _validate_positive_seconds(f"Step {step.step_id!r} timeout_s", step.timeout_s)
            if step.step_id in seen:
                raise ValidationError(f"Duplicate workflow step_id: {step.step_id!r}")
            seen.add(step.step_id)
        for step in self.steps:
            for dep in step.depends_on:
                if dep not in seen:
                    raise ValidationError(f"Step {step.step_id!r} depends on unknown step {dep!r}")
        # Cycle check via Kahn's algorithm
        in_deg = {s.step_id: len(s.depends_on) for s in self.steps}
        adj: dict[str, list[str]] = {s.step_id: [] for s in self.steps}
        for s in self.steps:
            for dep in s.depends_on:
                adj[dep].append(s.step_id)
        queue = [sid for sid, d in in_deg.items() if d == 0]
        visited = 0
        while queue:
            cur = queue.pop()
            visited += 1
            for nxt in adj[cur]:
                in_deg[nxt] -= 1
                if in_deg[nxt] == 0:
                    queue.append(nxt)
        if visited != len(self.steps):
            raise ValidationError("WorkflowSpec contains a dependency cycle")


def plan_to_workflow(
    plan: Plan,
    step_action_factory: Callable[[str, str], Callable[[Mapping[str, Any]], Any]],
    *,
    version: str = "1.0.0",
) -> WorkflowSpec:
    """Compile a validated Reasoning Plan into an executable WorkflowSpec."""
    steps = tuple(
        WorkflowStep(
            step_id=t.id,
            action=step_action_factory(t.id, t.description),
            depends_on=t.dependencies,
            idempotency_key=f"{plan.id}:{t.id}",
        )
        for t in plan.tasks
    )
    return WorkflowSpec(workflow_id=f"wf_{plan.id}", version=version, steps=steps)
