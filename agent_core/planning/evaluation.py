"""Structured, deterministic evaluation of plan outcomes.

Evaluation is deliberately independent from the planner and from model
self-assessment: every success criterion is evaluated by deterministic code
against persisted step outcomes and checkpointed outputs.  A criterion can be

* ``step_succeeded`` — a named step is in ``succeeded``/``preserved`` state;
* ``output_path`` — a deterministic expectation (``expect`` operator) over a
  step output, using the canonical gate evaluator;
* ``all_steps`` — every step in the revision reached a successful terminal
  state.

Unknown/malformed criteria fail closed: they are reported as failed rather
than silently ignored.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..clock import format_iso, parse_iso
from ..models import StepStatus, TaskStep
from ..tasks.step_gates import evaluate_expectations, parse_expectations
from .spec import PlanRecord, PlanStepRun, StepRunStatus


@dataclass(frozen=True, slots=True)
class EvaluationCheck:
    name: str
    passed: bool
    detail: str
    step_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "detail": self.detail,
            "step_id": self.step_id,
        }


@dataclass(frozen=True, slots=True)
class PlanEvaluation:
    plan_id: str
    revision: int
    evaluated_at: datetime
    passed: bool
    score: float
    checks: tuple[EvaluationCheck, ...] = field(default_factory=tuple)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "revision": self.revision,
            "evaluated_at": format_iso(self.evaluated_at),
            "passed": self.passed,
            "score": round(self.score, 4),
            "checks": [check.to_dict() for check in self.checks],
            "summary": self.summary,
        }


def _check_step_succeeded(step_id: str, runs: Mapping[str, PlanStepRun]) -> EvaluationCheck:
    run = runs.get(step_id)
    if run is None:
        return EvaluationCheck(
            name=f"step:{step_id}:succeeded",
            passed=False,
            detail="step is not part of this revision",
            step_id=step_id,
        )
    ok = run.status is StepRunStatus.SUCCEEDED
    return EvaluationCheck(
        name=f"step:{step_id}:succeeded",
        passed=ok,
        detail=f"status={run.status.value}",
        step_id=step_id,
    )


def evaluate_plan(
    plan: PlanRecord,
    runs: Sequence[PlanStepRun],
    *,
    evaluated_at: datetime,
    criteria: Sequence[Mapping[str, Any]] | None = None,
) -> PlanEvaluation:
    """Evaluate a revision from persisted runs and caller-supplied criteria."""
    by_step = {run.step_id: run for run in runs}
    checks: list[EvaluationCheck] = []
    selected = list(criteria or ())
    if not selected:
        selected = [{"type": "all_steps"}]
    for index, raw in enumerate(selected):
        if not isinstance(raw, Mapping):
            checks.append(
                EvaluationCheck(
                    name=f"criterion_{index}",
                    passed=False,
                    detail="criterion must be an object",
                )
            )
            continue
        kind = str(raw.get("type") or "").strip()
        if kind == "all_steps":
            failed = [
                step.id
                for step in plan.steps
                if by_step.get(step.id) is None
                or by_step[step.id].status not in (StepRunStatus.SUCCEEDED, StepRunStatus.SKIPPED)
            ]
            checks.append(
                EvaluationCheck(
                    name="all_steps",
                    passed=not failed,
                    detail="all steps succeeded"
                    if not failed
                    else "non-successful steps: " + ", ".join(failed),
                )
            )
        elif kind == "step_succeeded":
            step_id = str(raw.get("step_id") or "")
            if not step_id:
                checks.append(
                    EvaluationCheck(
                        name=f"criterion_{index}",
                        passed=False,
                        detail="step_succeeded requires step_id",
                    )
                )
            else:
                checks.append(_check_step_succeeded(step_id, by_step))
        elif kind == "output_path":
            step_id = str(raw.get("step_id") or "")
            run = by_step.get(step_id)
            if run is None or run.output is None:
                checks.append(
                    EvaluationCheck(
                        name=f"step:{step_id}:output",
                        passed=False,
                        detail="step has no checkpointed output",
                        step_id=step_id or None,
                    )
                )
                continue
            try:
                conditions = parse_expectations(raw.get("expect"))
                violation = evaluate_expectations(conditions, run.output)
            except Exception as exc:  # malformed criterion: fail closed
                checks.append(
                    EvaluationCheck(
                        name=f"step:{step_id}:output",
                        passed=False,
                        detail=f"invalid criterion: {exc}",
                        step_id=step_id or None,
                    )
                )
                continue
            checks.append(
                EvaluationCheck(
                    name=f"step:{step_id}:output",
                    passed=violation is None,
                    detail="output satisfied expectations"
                    if violation is None
                    else str(violation.to_error().get("message", "expectation failed")),
                    step_id=step_id or None,
                )
            )
        else:
            checks.append(
                EvaluationCheck(
                    name=f"criterion_{index}",
                    passed=False,
                    detail=f"unknown criterion type {kind!r}",
                )
            )
    passed_count = sum(1 for check in checks if check.passed)
    score = passed_count / len(checks) if checks else 0.0
    passed = bool(checks) and passed_count == len(checks)
    return PlanEvaluation(
        plan_id=plan.id,
        revision=plan.revision,
        evaluated_at=evaluated_at,
        passed=passed,
        score=score,
        checks=tuple(checks),
        summary=(
            "all success criteria passed"
            if passed
            else f"{len(checks) - passed_count}/{len(checks)} criteria failed"
        ),
    )


def evaluate_task_steps(
    plan: PlanRecord,
    steps: Sequence[TaskStep | Mapping[str, Any]],
    *,
    evaluated_at: datetime,
    criteria: Sequence[Mapping[str, Any]] | None = None,
) -> PlanEvaluation:
    """Apply plan criteria to canonical sequential-task step checkpoints."""
    status_map = {
        StepStatus.PENDING: StepRunStatus.PENDING,
        StepStatus.RUNNING: StepRunStatus.RUNNING,
        StepStatus.AWAITING_APPROVAL: StepRunStatus.WAITING_APPROVAL,
        StepStatus.SUCCEEDED: StepRunStatus.SUCCEEDED,
        StepStatus.FAILED: StepRunStatus.FAILED,
        StepStatus.CANCELLED: StepRunStatus.CANCELLED,
    }
    normalized: list[TaskStep] = []
    for position, raw in enumerate(steps):
        if isinstance(raw, TaskStep):
            step = raw
        elif isinstance(raw, Mapping):
            try:
                step = TaskStep(
                    id=str(raw["id"]),
                    task_id=str(raw.get("task_id") or plan.task_id or ""),
                    position=int(raw.get("position", position)),
                    step_id=str(raw["step_id"]) if raw.get("step_id") is not None else None,
                    tool=str(raw.get("tool") or ""),
                    arguments=dict(raw.get("arguments") or {}),
                    depends_on=tuple(raw.get("depends_on") or ()),
                    status=StepStatus(str(raw["status"])),
                    updated_at=(
                        parse_iso(str(raw["updated_at"])) if raw.get("updated_at") else evaluated_at
                    ),
                    attempt=int(raw.get("attempt") or 0),
                    approval_id=raw.get("approval_id"),
                    execution_id=raw.get("execution_id"),
                    output=raw.get("output") if isinstance(raw.get("output"), dict) else None,
                    error=raw.get("error") if isinstance(raw.get("error"), dict) else None,
                    started_at=parse_iso(str(raw["started_at"])) if raw.get("started_at") else None,
                    ended_at=parse_iso(str(raw["ended_at"])) if raw.get("ended_at") else None,
                )
            except (KeyError, TypeError, ValueError):
                continue
        else:
            continue
        normalized.append(step)
    runs = [
        PlanStepRun(
            plan_id=plan.id,
            revision=plan.revision,
            step_id=step.step_id or plan.steps[step.position].id,
            status=status_map[step.status],
            updated_at=step.updated_at,
            task_id=plan.task_id,
            approval_id=step.approval_id,
            output=step.output,
            error=step.error,
            attempts=step.attempt,
            started_at=step.started_at,
            ended_at=step.ended_at,
        )
        for step in normalized
        if 0 <= step.position < len(plan.steps)
    ]
    return evaluate_plan(plan, runs, evaluated_at=evaluated_at, criteria=criteria)


__all__ = ["EvaluationCheck", "PlanEvaluation", "evaluate_plan", "evaluate_task_steps"]
