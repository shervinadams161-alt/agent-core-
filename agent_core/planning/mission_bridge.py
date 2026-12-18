"""Mission-backed plan execution (``execution_mode="mission"``).

A plan in this mode runs as one durable mission through :class:`MissionService`. The mission
is the only authority for advancement. The MissionScheduler advances it, and workers execute
its steps. This bridge only does three things:

* creates the mission for a plan revision (once; duplicate execution returns the same mission);
* mirrors the mission's state into the plan's per-step runs and plan status;
* requests cancellation through the mission.

Nothing here runs a step, polls on its own, or keeps a second state machine. The mirror is a
read model: it is recomputed from the mission row each time the mission changes, so it is
safe to run again. It writes only through the plan store's compare-and-set methods.

Each step keeps its tool, arguments, capability, dependencies, and tool grant. Steps that
use a tool with ``requires_approval`` are gated by the existing mission approval gate.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any

from ..clock import Clock, format_iso
from ..errors import ConflictError, NotFoundError, ValidationError
from ..multi_agent.contracts import DelegatedStep, DelegationState
from ..multi_agent.decision import DecisionPolicy
from ..multi_agent.durable import MissionStatus
from ..multi_agent.review import ReviewPolicy
from .spec import PlanRecord, PlanStatus, PlanStep, PlanStepRun, StepRunStatus

MISSION_MODE = "mission"

#: Delegation states that are final outcomes. Anything else is still in progress.
_TERMINAL_FAILURE_STATES = frozenset(
    {
        DelegationState.FAILED.value,
        DelegationState.CANCELLED.value,
        DelegationState.EXPIRED.value,
        DelegationState.REJECTED.value,
    }
)


class MissionPlanBridge:
    def __init__(
        self,
        *,
        db: Any,
        store: Any,
        missions: Any,
        tools: Any,
        clock: Clock,
    ) -> None:
        self._db = db
        self._store = store
        self._missions = missions
        self._tools = tools
        self._clock = clock

    # ------------------------------------------------------------------ links
    def mission_id(self, plan_id: str, revision: int) -> str | None:
        row = self._db.query_one(
            "SELECT mission_id FROM plan_missions WHERE plan_id = ? AND revision = ?",
            (plan_id, revision),
        )
        return None if row is None else str(row["mission_id"])

    def plan_for_mission(self, mission_id: str) -> tuple[str, int] | None:
        row = self._db.query_one(
            "SELECT plan_id, revision FROM plan_missions WHERE mission_id = ?", (mission_id,)
        )
        return None if row is None else (str(row["plan_id"]), int(row["revision"]))

    # ------------------------------------------------------------- eligibility
    @staticmethod
    def validate(plan: PlanRecord) -> None:
        if not plan.steps:
            raise ValidationError("a mission-backed plan needs at least one step")
        undelegated = [step.id for step in plan.steps if not step.capability]
        if undelegated:
            raise ValidationError(
                "mission-backed plans must delegate every step (set a capability on each step)",
                details={"step_ids": undelegated, "execution_mode": MISSION_MODE},
            )

    def _delegated(self, plan: PlanRecord) -> list[DelegatedStep]:
        steps: list[DelegatedStep] = []
        for step in plan.steps:
            requires_approval = self._requires_approval(step)
            steps.append(
                DelegatedStep(
                    step_id=step.id,
                    required_capability=step.capability or "",
                    payload={"tool": step.tool, "arguments": dict(step.arguments)},
                    required_tool=step.tool or None,
                    depends_on=tuple(step.depends_on),
                    # Fail closed by default: a non-idempotent step is never re-dispatched
                    # after a worker has started it, because the external effect may already
                    # have happened.  Callers must explicitly declare safe idempotency.
                    idempotent=step.idempotent,
                    requires_approval=requires_approval,
                    target_agent_id=step.agent_id,
                )
            )
        return steps

    def _requires_approval(self, step: PlanStep) -> bool:
        if not step.tool:
            return False
        try:
            return bool(self._tools.spec(step.tool).requires_approval)
        except Exception as exc:  # unknown tool: refuse rather than guess its risk
            raise ValidationError(
                f"step {step.id!r} uses an unknown tool",
                details={"step_id": step.id, "tool": step.tool},
            ) from exc

    # ------------------------------------------------------------------ start
    def start(self, plan: PlanRecord, *, trace_id: str | None) -> PlanRecord:
        """Create the plan's mission once, advance it, and return the mirrored plan.

        The check, the mission creation, and the link insert run in one ``BEGIN IMMEDIATE``
        transaction. That write lock also serialises threads in this process, so concurrent
        starts for one revision cannot each create a mission. The mission service joins the
        same transaction (it is re-entrant), so a failure rolls the whole unit back and leaves
        no orphan mission.
        """
        self.validate(plan)
        with self._db.transaction():
            mission_id = self.mission_id(plan.id, plan.revision)
            if mission_id is None:
                self._seed_step_runs(plan)
                raw_decision = plan.goal_spec.get("decision_policy")
                raw_review = plan.goal_spec.get("review_policy")
                decision_policy = (
                    DecisionPolicy.from_dict(raw_decision)
                    if isinstance(raw_decision, dict)
                    else None
                )
                review_policy = (
                    ReviewPolicy.from_dict(raw_review) if isinstance(raw_review, dict) else None
                )
                mission_id = self._missions.create(
                    self._delegated(plan),
                    trace_id=trace_id or f"plan:{plan.id}",
                    decision_policy=decision_policy,
                    review_policy=review_policy,
                    deadline_seconds=self._remaining_seconds(plan),
                )
                self._db.execute(
                    "INSERT INTO plan_missions (plan_id, revision, mission_id, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (plan.id, plan.revision, mission_id, _stamp(self._clock.now())),
                )
        self._missions.run(mission_id)  # the first advance; the scheduler continues it
        return self.sync(plan.id)

    def _remaining_seconds(self, plan: PlanRecord) -> float | None:
        """The plan's time limit as a mission deadline (None when the plan has none).

        The plan's ``deadline_at`` is absolute; the mission takes seconds from now. A limit
        that has already passed is refused rather than creating a mission that fails at once.
        """
        if plan.deadline_at is None:
            return None
        remaining = (plan.deadline_at - self._clock.now()).total_seconds()
        if remaining <= 0:
            raise ConflictError(
                f"plan {plan.id} is past its deadline and cannot start",
                details={"plan_id": plan.id, "deadline_at": format_iso(plan.deadline_at)},
            )
        return remaining

    def _seed_step_runs(self, plan: PlanRecord) -> None:
        """One PENDING row per step, created only where missing (idempotent after a crash)."""
        existing = {run.step_id for run in self._store.list_step_runs(plan.id, plan.revision)}
        if all(step.id in existing for step in plan.steps):
            return
        now = self._clock.now()
        runs = [
            PlanStepRun(
                plan_id=plan.id,
                revision=plan.revision,
                step_id=step.id,
                status=StepRunStatus.PENDING,
                updated_at=now,
            )
            for step in plan.steps
            if step.id not in existing
        ]
        self._store.replace_step_runs(plan.id, plan.revision, runs)

    # ------------------------------------------------------------------- mirror
    def on_mission_changed(self, mission_id: str) -> None:
        """Mission observer: mirror the change into the plan, if the mission belongs to one."""
        link = self.plan_for_mission(mission_id)
        if link is None:
            return
        self.sync(link[0])

    def sync(self, plan_id: str) -> PlanRecord:
        """Recompute the plan's step runs and status from its current mission."""
        plan = self._store.get(plan_id)
        if plan is None:
            raise NotFoundError("plan not found", details={"plan_id": plan_id})
        mission_id = self.mission_id(plan.id, plan.revision)
        if mission_id is None:
            return plan
        mission = self._missions.mission(mission_id)
        info = self._missions.get(mission_id)
        assignments = {row["step_id"]: row for row in info["steps"]}
        results: dict[str, Any] = dict(mission.state.get("results", {}))
        now = self._clock.now()

        existing = {run.step_id: run for run in self._store.list_step_runs(plan.id, plan.revision)}
        derived: dict[str, PlanStepRun] = {}
        for step in plan.steps:
            current = existing.get(step.id)
            base = current or PlanStepRun(
                plan_id=plan.id,
                revision=plan.revision,
                step_id=step.id,
                status=StepRunStatus.PENDING,
                updated_at=now,
            )
            new = self._derive_run(step, base, results.get(step.id), assignments, mission_id, now)
            if (
                mission.status in MissionStatus.TERMINAL
                and new.status not in _TERMINAL_RUN_STATUSES
            ):
                # The mission has ended, so a step with no recorded outcome cannot still be
                # running. Close it to match the mission. Never invent a success here.
                closed = (
                    StepRunStatus.CANCELLED
                    if mission.status == MissionStatus.CANCELLED
                    else StepRunStatus.FAILED
                )
                new = replace(
                    new,
                    status=closed,
                    error=new.error
                    or {"code": f"mission_{mission.status}", "message": "mission ended"},
                    ended_at=new.ended_at or now,
                    updated_at=now,
                )
            derived[step.id] = new
            # The executor creates one row per step before the mission starts; the mirror only
            # updates those rows, through the store's compare-and-set.
            if current is not None and _changed(current, new):
                self._store.update_step_run(new, expected_status=current.status.value)

        status, error = _plan_state(mission.status, derived.values(), mission.state)
        decision = mission.state.get("decision")
        resolution = mission.state.get("resolution")
        result = dict(plan.result or {})
        if isinstance(decision, dict):
            result["decision"] = decision
            result["consensus_accepted"] = decision.get("consensus_accepted")
            review = decision.get("review")
            result["review_status"] = review.get("status") if isinstance(review, dict) else None
            result["resolution_rounds"] = (
                review.get("resolution_rounds") if isinstance(review, dict) else None
            )
        if isinstance(resolution, dict):
            result["resolution"] = resolution
        if result:
            result["mission_id"] = mission_id
        if status != plan.status or error != plan.error or result != (plan.result or {}):
            updated = replace(
                plan,
                status=status,
                error=error,
                result=result or None,
                updated_at=now,
            )
            if not self._store.save(
                updated, expected_revision=plan.revision, expected_updated_at=plan.updated_at
            ):
                raise ConflictError(
                    f"plan {plan.id} changed concurrently", details={"plan_id": plan.id}
                )
        stored: PlanRecord | None = self._store.get(plan.id)
        assert stored is not None
        return stored

    def _derive_run(
        self,
        step: PlanStep,
        base: PlanStepRun,
        result: Any,
        assignments: dict[str, Any],
        mission_id: str,
        now: datetime,
    ) -> PlanStepRun:
        """Map one step's mission state to its plan step run.

        A mission result is final only when its ``state`` is a terminal delegation state.
        A result written while the step is still ``waiting`` or ``assigned`` is not an
        outcome and must not be read as one (that was a bug the mirror test caught).
        """
        state = str(result.get("state", "")) if result is not None else ""
        if state == DelegationState.SUCCEEDED.value and result.get("succeeded") is True:
            return replace(
                base,
                status=StepRunStatus.SUCCEEDED,
                output=result.get("output"),
                error=None,
                ended_at=now,
                updated_at=now,
                attempts=int(result.get("attempts", 1)),
            )
        if state in _TERMINAL_FAILURE_STATES:
            status = (
                StepRunStatus.CANCELLED
                if state in (DelegationState.CANCELLED.value,)
                else StepRunStatus.FAILED
            )
            code = str(result.get("error_code") or state)
            return replace(
                base,
                status=status,
                error={"code": code, "message": str(result.get("error") or "")[:500]},
                ended_at=now,
                updated_at=now,
            )
        assignment = assignments.get(step.id) or {}
        if assignment.get("assignment_state") == "open":
            return replace(
                base,
                status=StepRunStatus.RUNNING,
                agent_id=assignment.get("agent_id"),
                started_at=base.started_at or now,
                updated_at=now,
            )
        if step.tool and self._missions.approval_pending(mission_id, _delegated_step(step)):
            return replace(base, status=StepRunStatus.WAITING_APPROVAL, updated_at=now)
        return base

    # ------------------------------------------------------------------- cancel
    def cancel(self, plan: PlanRecord, *, actor: str) -> bool:
        """Cancel the plan's mission. Returns False when it has no non-terminal mission."""
        mission_id = self.mission_id(plan.id, plan.revision)
        if mission_id is None:
            return False
        if self._missions.mission(mission_id).status in MissionStatus.TERMINAL:
            return False
        self._missions.cancel(mission_id, actor=actor)  # publishes, so the plan is mirrored
        return True


_TERMINAL_RUN_STATUSES = frozenset(
    {
        StepRunStatus.SUCCEEDED,
        StepRunStatus.FAILED,
        StepRunStatus.CANCELLED,
        StepRunStatus.SKIPPED,
    }
)


def _stamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _changed(current: PlanStepRun, new: PlanStepRun) -> bool:
    return (
        current.status != new.status
        or current.output != new.output
        or current.error != new.error
        or current.agent_id != new.agent_id
    )


def _plan_state(
    mission_status: str,
    runs: Any,
    mission_state: dict[str, Any],
) -> tuple[PlanStatus, dict[str, Any] | None]:
    if mission_status == MissionStatus.COMPLETED:
        # The mission is normally the authority and only completes after an accepted
        # decision.  Keep this mirror fail-closed as well: a legacy/inconsistent row can
        # never turn a rejected, disputed, or unreviewed policy-backed plan into success.
        decision = mission_state.get("decision")
        resolution = mission_state.get("resolution")
        review_policy = resolution.get("review_policy") if isinstance(resolution, dict) else None
        gated = isinstance(mission_state.get("decision_policy"), dict) or bool(review_policy)
        if gated:
            accepted = isinstance(decision, dict) and decision.get("accepted") is True
            consensus = isinstance(decision, dict) and decision.get("consensus_accepted") is True
            review = decision.get("review") if isinstance(decision, dict) else None
            review_ok = not review_policy or (
                isinstance(review, dict) and review.get("status") == "approved"
            )
            if not accepted or not consensus or not review_ok:
                reasons = decision.get("reasons", ()) if isinstance(decision, dict) else ()
                verdict = (
                    decision.get("verdict", "missing_decision")
                    if isinstance(decision, dict)
                    else "missing_decision"
                )
                return PlanStatus.FAILED, {
                    "code": "decision_not_accepted",
                    "message": "; ".join(str(item) for item in reasons) or str(verdict),
                    "verdict": str(verdict),
                }
        return PlanStatus.COMPLETED, None
    if mission_status == MissionStatus.CANCELLED:
        return PlanStatus.CANCELLED, None
    if mission_status == MissionStatus.FAILED:
        decision = mission_state.get("decision")
        resolution = mission_state.get("resolution")
        review_policy = resolution.get("review_policy") if isinstance(resolution, dict) else None
        gated = isinstance(mission_state.get("decision_policy"), dict) or bool(review_policy)
        if gated and isinstance(decision, dict):
            review = decision.get("review")
            review_ok = not review_policy or (
                isinstance(review, dict) and review.get("status") == "approved"
            )
            if (
                decision.get("accepted") is not True
                or decision.get("consensus_accepted") is not True
                or not review_ok
            ):
                reasons = decision.get("reasons", ())
                verdict = str(decision.get("verdict") or "missing_decision")
                return PlanStatus.FAILED, {
                    "code": "decision_not_accepted",
                    "message": "; ".join(str(item) for item in reasons) or verdict,
                    "verdict": verdict,
                }
        failed = [run for run in runs if run.status is StepRunStatus.FAILED]
        code = (
            failed[0].error.get("code", "delegation_failed")
            if failed and failed[0].error
            else "mission_failed"
        )
        return PlanStatus.FAILED, {"code": str(code), "message": "mission failed"}
    if mission_status == MissionStatus.NEEDS_RECONCILIATION:
        return PlanStatus.EXECUTING, {
            "code": "needs_reconciliation",
            "message": "reconcile the mission",
        }
    if any(run.status is StepRunStatus.WAITING_APPROVAL for run in runs):
        return PlanStatus.WAITING_APPROVAL, None
    return PlanStatus.EXECUTING, None


def _delegated_step(step: PlanStep) -> DelegatedStep:
    return DelegatedStep(step_id=step.id, required_capability=step.capability or "")
