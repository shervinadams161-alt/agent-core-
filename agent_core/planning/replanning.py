"""Bounded, feedback-driven replanning.

A new revision is produced only after a failed execution, only when the plan
opted in, and only within two independent bounds: the configured replanning
iteration limit and the existing plan revision limit.  Successful steps and
their checkpointed outputs are carried forward unchanged; only the failed or
blocked part of the graph (and its descendants) is replaced.  Independent
branches that have not run yet are also carried forward, so a failure never
silently deletes unrelated work.  Deterministic verification remains
authoritative after every model/deterministic proposal.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from ..clock import Clock, SystemClock
from ..errors import ConflictError, PlanInvalidError, ValidationError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from .budget import BudgetUsage
from .limits import PlanningLimits
from .planner import PlanProposal
from .spec import (
    MAX_PLAN_REVISIONS,
    MAX_REPAIR_ATTEMPTS,
    PlanRecord,
    PlanRevisionSummary,
    PlanStatus,
    PlanStep,
    PlanStepRun,
    StepRunStatus,
    VerificationIssue,
)
from .store import SqlitePlanStore
from .verifier import PlanVerifier

ReplanGenerator = Callable[
    [Sequence[PlanStep], Sequence[VerificationIssue], str | None],
    PlanProposal,
]
VerifySteps = Callable[[Sequence[PlanStep]], Any]

_FAILED_RUN_STATUSES = frozenset(
    {
        StepRunStatus.FAILED,
        StepRunStatus.BLOCKED,
        StepRunStatus.CANCELLED,
        StepRunStatus.SKIPPED,
    }
)


def _descendants(steps: Sequence[PlanStep], roots: set[str]) -> set[str]:
    """Transitive dependents of ``roots`` in the current plan graph."""
    children: dict[str, list[str]] = {step.id: [] for step in steps}
    for step in steps:
        for dependency in step.depends_on:
            if dependency in children:
                children[dependency].append(step.id)
    found: set[str] = set()
    stack = list(roots)
    while stack:
        current = stack.pop()
        for child in children.get(current, ()):
            if child not in found:
                found.add(child)
                stack.append(child)
    return found


class PlanReplanner:
    """Create a new revision while preserving successful and unrelated work."""

    def __init__(
        self,
        *,
        store: SqlitePlanStore,
        verifier: PlanVerifier,
        generator: ReplanGenerator,
        limits: PlanningLimits | None = None,
        events: EventBus | None = None,
        clock: Clock | None = None,
        verify_steps: VerifySteps | None = None,
        max_revisions: int = MAX_PLAN_REVISIONS,
    ) -> None:
        self._store = store
        self._verifier = verifier
        self._generator = generator
        self._limits = limits or PlanningLimits()
        self._events = events
        self._clock = clock or SystemClock()
        self._verify_steps = verify_steps
        self._max_revisions = max(0, int(max_revisions))

    def can_replan(self, plan: PlanRecord, *, force: bool = False) -> bool:
        if not plan.auto_replan and not force:
            return False
        if plan.replanning_count >= self._limits.max_replanning_iterations:
            return False
        if plan.revision - 1 >= self._max_revisions:
            return False
        if plan.execution_mode != "dag":
            # Sequential execution re-runs its materialized task; replaying
            # preserved successful steps would repeat their external effects.
            return False
        return plan.status not in (PlanStatus.COMPLETED, PlanStatus.CANCELLED)

    def _verify(
        self,
        steps: Sequence[PlanStep],
        *,
        agent: Any | None,
    ) -> Any:
        if self._verify_steps is not None:
            return self._verify_steps(steps)
        return self._verifier.verify(steps, agent=agent, allow_forward_dependencies=True)

    def replan(
        self,
        plan: PlanRecord,
        *,
        feedback: str | None = None,
        agent: Any | None = None,
        trace_id: str | None = None,
        force: bool = False,
        allow_delegation: bool | None = None,
    ) -> PlanRecord:
        if not self.can_replan(plan, force=force):
            raise ConflictError(
                "plan has reached its replanning or revision bound",
                details={
                    "plan_id": plan.id,
                    "replanning_count": plan.replanning_count,
                    "max_replanning_iterations": self._limits.max_replanning_iterations,
                    "revision": plan.revision,
                    "max_revisions": self._max_revisions,
                },
            )
        runs = {run.step_id: run for run in self._store.list_step_runs(plan.id, plan.revision)}
        failed = {step_id for step_id, run in runs.items() if run.status in _FAILED_RUN_STATUSES}
        if not failed:
            raise ValidationError("replanning requires a failed or blocked step")

        # Replace the failed subgraph, including descendants that are still
        # pending and would be blocked by the failure.  Steps outside that
        # blast radius (successful, pending, or waiting for approval) are
        # carried forward unchanged; a branch failure must not erase unrelated
        # work.  A step that already succeeded is never replaced, even if a
        # later manual state edit makes it look like a descendant.
        successful = {
            step_id for step_id, run in runs.items() if run.status is StepRunStatus.SUCCEEDED
        }
        affected = (failed | _descendants(plan.steps, failed)) - successful
        preserved_steps = tuple(step for step in plan.steps if step.id not in affected)
        preserved_ids = {step.id for step in preserved_steps}
        affected_steps = tuple(step for step in plan.steps if step.id in affected)
        if not affected_steps:
            raise ValidationError("replanning requires a failed or blocked step")
        feedback_text = (feedback or "").strip() or None

        issues: Sequence[VerificationIssue] = ()
        previous: Sequence[PlanStep] | None = affected_steps
        proposal: PlanProposal | None = None
        merged: tuple[PlanStep, ...] = ()
        report = None
        for _attempt in range(MAX_REPAIR_ATTEMPTS + 1):
            proposal = self._generator(previous or affected_steps, issues, feedback_text)
            collision = sorted(preserved_ids.intersection(step.id for step in proposal.steps))
            if collision:
                issues = (
                    VerificationIssue(
                        code="preserved_step_modified",
                        message=(
                            "replanning may not replace successful or unaffected steps: "
                            + ", ".join(collision)
                        ),
                    ),
                )
                previous = proposal.steps
                continue
            merged = (*preserved_steps, *proposal.steps)
            report = self._verify(merged, agent=agent)
            if report.ok:
                break
            issues = report.issues
            previous = proposal.steps
        if proposal is None or report is None or not report.ok:
            raise PlanInvalidError(
                "the replanned revision did not pass deterministic verification",
                issues=tuple(issues),
                attempts=MAX_REPAIR_ATTEMPTS,
                transcript=(
                    {
                        "attempt": MAX_REPAIR_ATTEMPTS,
                        "stage": "replan_verify",
                        "ok": False,
                        "issues": [issue.to_dict() for issue in issues],
                    },
                ),
            )

        now = self._clock.now()
        revision = plan.revision + 1
        raw_usage = plan.budget.get("usage") if isinstance(plan.budget, dict) else None
        previous_tokens = int(raw_usage.get("tokens") or 0) if isinstance(raw_usage, dict) else 0
        previous_cost = (
            float(raw_usage.get("cost_usd") or 0.0) if isinstance(raw_usage, dict) else 0.0
        )
        replanned_budget = dict(plan.budget)
        revision_base = BudgetUsage(
            tokens=previous_tokens + proposal.usage.tokens,
            cost_usd=previous_cost + proposal.usage.cost_usd,
        )
        replanned_budget["usage"] = revision_base.to_dict()
        replanned_budget["revision_base_usage"] = revision_base.to_dict()
        history_entry = PlanRevisionSummary(
            revision=revision,
            created_at=now,
            strategy=proposal.strategy,
            rationale=proposal.rationale,
            step_count=len(merged),
            verified=True,
            feedback=feedback_text,
            provider=proposal.provider,
            model=proposal.model,
            repair_attempts=proposal.repair_attempts,
        )
        updated = replace(
            plan,
            status=PlanStatus.READY,
            revision=revision,
            strategy=proposal.strategy,
            steps=merged,
            verification=report,
            history=(*plan.history, history_entry),
            task_id=None,
            pending_approval_id=None,
            error=None,
            result=None,
            evaluation=None,
            replanning_count=plan.replanning_count + 1,
            budget=replanned_budget,
            updated_at=now,
        )
        runs_out: list[PlanStepRun] = []
        for step in merged:
            previous_run = runs.get(step.id)
            if step.id in preserved_ids and previous_run is not None:
                was_successful = previous_run.status is StepRunStatus.SUCCEEDED
                runs_out.append(
                    replace(
                        previous_run,
                        revision=revision,
                        preserved=was_successful or previous_run.preserved,
                        updated_at=now,
                    )
                )
            else:
                runs_out.append(
                    PlanStepRun(
                        plan_id=plan.id,
                        revision=revision,
                        step_id=step.id,
                        status=StepRunStatus.PENDING,
                        updated_at=now,
                    )
                )
        # The revision and its preserved checkpoints are one atomic write:
        # a crash cannot expose a new revision with missing step state.
        if not self._store.save_with_step_runs(
            updated,
            runs_out,
            expected_revision=plan.revision,
            expected_updated_at=plan.updated_at,
        ):
            raise ConflictError(
                f"plan {plan.id} changed concurrently", details={"plan_id": plan.id}
            )
        if self._events is not None:
            self._events.emit(
                Event(
                    event_type=EventType.PLAN_REPLANNED,
                    aggregate_type="plan",
                    aggregate_id=plan.id,
                    payload={
                        "plan_id": plan.id,
                        "revision": revision,
                        "from_revision": plan.revision,
                        "replanning_count": updated.replanning_count,
                        "preserved_steps": sorted(
                            step_id
                            for step_id in preserved_ids
                            if runs.get(step_id) is not None
                            and runs[step_id].status is StepRunStatus.SUCCEEDED
                        ),
                        "carried_steps": sorted(preserved_ids),
                        "replaced_steps": [step.id for step in proposal.steps],
                        "affected_steps": sorted(affected),
                        "feedback": (feedback_text or "")[:500] or None,
                        "delegation_allowed": (
                            plan.delegation_allowed
                            if allow_delegation is None
                            else bool(allow_delegation)
                        ),
                    },
                    trace_id=trace_id,
                    occurred_at=now,
                )
            )
        return updated


__all__ = ["PlanReplanner", "ReplanGenerator", "VerifySteps"]
