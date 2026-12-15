"""Typed workflow specifications, conditions, compensations, and plan compilation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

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


@dataclass(frozen=True, slots=True)
class WorkflowSpec:
    workflow_id: str
    version: str = "1.0.0"
    steps: tuple[WorkflowStep, ...] = ()
    deadline_s: float | None = None

    def __post_init__(self) -> None:
        if not self.workflow_id or not self.workflow_id.strip():
            raise ValidationError("workflow_id must be non-empty")
        seen: set[str] = set()
        for step in self.steps:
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
