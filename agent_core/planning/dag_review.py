"""Durable decision/review adaptation for an already-executed DAG plan.

The DAG executor owns the original canonical tasks.  This module does not execute
those tasks again: it converts their durable ``plan_steps`` outcomes into the
supervisor's ``DelegationResult`` checkpoint and resumes the supervisor's normal
coordination/review lifecycle.  Only supervisor-generated review, revision and
research steps are executed, through the DAG executor's canonical task helper.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from ..errors import BudgetExceededError, ConflictError, NotFoundError, ValidationError
from ..events.contracts import EventType
from ..models import TaskStatus
from ..multi_agent.contracts import DelegationResult, DelegationState
from ..multi_agent.decision import (
    DecisionPolicy,
    DecisionRecord,
    parse_report,
)
from ..multi_agent.durable import MissionStatus
from ..multi_agent.review import ReviewPolicy, parse_review
from ..multi_agent.supervisor import (
    AwaitingWorker,
    DelegatedStep,
    PreExecutionError,
    TerminalDelegationError,
)
from ..tasks.step_gates import evaluate_expectations
from .budget import budget_from_record
from .dag_executor import _PreflightError, step_task_id
from .spec import PlanRecord, PlanStatus, PlanStep, PlanStepRun, StepRunStatus


@dataclass(slots=True)
class DagReviewOutcome:
    """A durable review result mirrored into the plan read model."""

    mission_id: str
    decision: DecisionRecord | None
    resolution: dict[str, Any]
    waiting: bool
    pending_approval_id: str | None = None
    error: dict[str, Any] | None = None


class DagReviewCoordinator:
    """Adapt checkpointed DAG outputs to the existing supervisor lifecycle."""

    def __init__(self, executor: Any) -> None:
        self._executor = executor

    @staticmethod
    def coordination_id(plan: PlanRecord) -> str:
        return f"plan-review-{plan.id}-r{plan.revision}"

    @staticmethod
    def _text(value: Any) -> str:
        if isinstance(value, str):
            return value
        return json.dumps(value, sort_keys=True)

    @staticmethod
    def _revision_original_id(step_id: str, original_ids: set[str]) -> str | None:
        if not step_id.startswith("revise-r"):
            return None
        parts = step_id.split("-", 2)
        if len(parts) != 3 or not parts[1].startswith("r"):
            return None
        candidate = parts[2]
        return candidate if candidate in original_ids else None

    def _original_steps(
        self, plan: PlanRecord, runs: dict[str, PlanStepRun]
    ) -> tuple[list[DelegatedStep], dict[str, DelegationResult]]:
        """Build a supervisor graph and preload every original durable outcome."""
        delegated = [step for step in plan.steps if step.capability or step.agent_id is not None]
        if not delegated:
            raise ValidationError("review_policy needs at least one delegated DAG step")
        ids = {step.id for step in delegated}
        steps: list[DelegatedStep] = []
        results: dict[str, DelegationResult] = {}
        for step in delegated:
            run = runs.get(step.id)
            if run is None:
                raise ConflictError(
                    f"DAG step {step.id!r} has no durable run",
                    details={"plan_id": plan.id, "step_id": step.id},
                )
            agent_id = run.agent_id or step.agent_id or f"unassigned:{step.id}"
            succeeded = run.status is StepRunStatus.SUCCEEDED
            error = dict(run.error or {})
            if succeeded:
                violation = evaluate_expectations(step.expect, run.output)
                if violation is not None:
                    succeeded = False
                    error = violation.to_error()
            report = parse_report(run.output) if succeeded else None
            if succeeded:
                state = DelegationState.SUCCEEDED
            elif run.status is StepRunStatus.CANCELLED:
                state = DelegationState.CANCELLED
            else:
                state = DelegationState.FAILED
            results[step.id] = DelegationResult(
                step_id=step.id,
                agent_id=agent_id,
                succeeded=succeeded,
                output=self._text(run.output) if run.output is not None else "",
                verified=succeeded,
                error=str(error.get("message") or "") if error else None,
                attempts=max(1, run.attempts),
                state=state,
                error_code=(str(error.get("code")) if error.get("code") else None),
                side_effects_possible=error.get("code") == "unknown_outcome",
                report=report,
            )
            steps.append(
                DelegatedStep(
                    step_id=step.id,
                    # Explicit-agent DAG steps have no separate capability. The tool
                    # grant is unioned into the synced agent profile, so the tool name
                    # is a valid routing capability for a pinned revision.
                    required_capability=step.capability or step.tool,
                    payload={"tool": step.tool, "arguments": dict(step.arguments)},
                    required_tool=step.tool,
                    depends_on=tuple(dep for dep in step.depends_on if dep in ids),
                    # The original task has already run.  This flag controls whether a
                    # later revision may repeat it, not whether this checkpoint is replayed.
                    idempotent=step.idempotent,
                    # Canonical task approval, rather than the external-mission gate,
                    # owns approval for generated work in this adapter.
                    requires_approval=False,
                    target_agent_id=run.agent_id or step.agent_id,
                )
            )
        return steps, results

    def _generated_step(
        self,
        plan: PlanRecord,
        step_id: str,
        payload: Mapping[str, Any],
        *,
        profile: Any,
        decision_policy: DecisionPolicy,
        review_policy: ReviewPolicy,
        originals: dict[str, PlanStep],
    ) -> PlanStep:
        """Compile one generated supervisor definition to a one-step canonical task."""
        original_id = self._revision_original_id(step_id, set(originals))
        original = originals.get(original_id) if original_id is not None else None
        raw_tool = payload.get("tool")
        tool = str(raw_tool) if isinstance(raw_tool, str) and raw_tool else ""
        raw_arguments = payload.get("arguments")
        arguments = dict(raw_arguments) if isinstance(raw_arguments, Mapping) else None
        if original is not None:
            tool = tool or original.tool
            if arguments is None:
                arguments = dict(original.arguments)
            capability = original.capability
            expect = original.expect
        elif step_id.startswith("review-"):
            tool = tool or review_policy.review_tool or ""
            if arguments is None:
                review = payload.get("review")
                arguments = {"review": review} if review is not None else {}
            capability = review_policy.reviewer_capability
            expect = ()
        elif step_id.startswith("research-"):
            tool = tool or decision_policy.research_tool or ""
            if arguments is None:
                arguments = {
                    "question": payload.get("question", ""),
                    "round": payload.get("round", 0),
                }
            capability = decision_policy.research_capability
            expect = ()
        else:
            capability = None
            expect = ()
        if not tool:
            raise TerminalDelegationError(
                f"generated step {step_id!r} has no canonical tool", code="step_invalid"
            )
        if arguments is None:
            arguments = {}
        return PlanStep(
            id=step_id,
            tool=tool,
            arguments=arguments,
            expect=expect,
            capability=capability or None,
            agent_id=profile.agent_id,
        )

    def _pending_approval(self, plan: PlanRecord) -> str | None:
        """Find a generated canonical task waiting for an operator decision."""
        for task in self._executor._tasks.list():
            metadata = task.metadata if isinstance(task.metadata, dict) else {}
            if (
                metadata.get("plan_id") == plan.id
                and metadata.get("plan_revision") == plan.revision
                and task.status is TaskStatus.WAITING_APPROVAL
            ):
                approval = self._executor._approvals.pending_for_task(task.id)
                if approval is not None:
                    return approval.id
        return None

    @staticmethod
    def _trail_waiting(resolution: Mapping[str, Any]) -> bool:
        trail = resolution.get("trail")
        if not isinstance(trail, list):
            return False
        for entry in trail:
            if not isinstance(entry, Mapping):
                continue
            for field in ("results", "revisions", "research"):
                rows = entry.get(field)
                if not isinstance(rows, Mapping):
                    continue
                for result in rows.values():
                    if isinstance(result, Mapping) and result.get("state") == "waiting":
                        return True
        return False

    @staticmethod
    def _review_error(resolution: Mapping[str, Any]) -> dict[str, Any] | None:
        """Preserve a terminal generated-work failure instead of hiding it as no quorum."""
        trail = resolution.get("trail")
        if not isinstance(trail, list):
            return None
        for entry in trail:
            if not isinstance(entry, Mapping):
                continue
            for field in ("results", "revisions", "research"):
                rows = entry.get(field)
                if not isinstance(rows, Mapping):
                    continue
                for result in rows.values():
                    if not isinstance(result, Mapping):
                        continue
                    if result.get("error_code") == "budget_exhausted":
                        return {
                            "code": "budget_exhausted",
                            "message": str(result.get("error") or "plan budget exhausted"),
                        }
        return None

    def _from_mission(self, plan: PlanRecord, mission: Any) -> DagReviewOutcome:
        raw = mission.state.get("decision")
        if not isinstance(raw, Mapping):
            raise ConflictError(
                "review mission finished without a durable decision",
                details={"mission_id": mission.mission_id},
            )
        resolution = mission.state.get("resolution")
        resolution = dict(resolution) if isinstance(resolution, Mapping) else {}
        return DagReviewOutcome(
            mission_id=mission.mission_id,
            decision=DecisionRecord.from_dict(raw),
            resolution=resolution,
            waiting=False,
            pending_approval_id=self._pending_approval(plan),
            error=self._review_error(resolution),
        )

    def _record_revision(
        self,
        plan: PlanRecord,
        runs: dict[str, PlanStepRun],
        step_id: str,
        output: Any,
        *,
        agent_id: str,
    ) -> None:
        """Mirror a structured revision without replacing evidence by plain text."""
        if parse_report(output) is None:
            return
        original_id = self._revision_original_id(step_id, set(runs))
        if original_id is None:
            return
        prior = runs[original_id]
        if prior.output == output:
            return
        updated = replace(
            prior,
            output=output,
            error=None,
            agent_id=agent_id,
            updated_at=self._executor._clock.now(),
        )
        try:
            self._executor._store.update_step_run(updated, expected_status=prior.status.value)
        except ConflictError:
            # The supervisor trail is authoritative if another writer won the CAS.
            # Never overwrite a newer plan run with a stale revision.
            return
        runs[original_id] = updated

    def _generated_executor(
        self,
        plan: PlanRecord,
        runs: dict[str, PlanStepRun],
        *,
        budget: Any,
        trace_id: str | None,
        actor: str,
        decision_policy: DecisionPolicy,
        review_policy: ReviewPolicy,
        originals: dict[str, PlanStep],
    ) -> Any:
        executor = self._executor

        def run_generated(profile: Any, step_id: str, payload: Mapping[str, Any]) -> Any:
            synthetic = self._generated_step(
                plan,
                step_id,
                payload,
                profile=profile,
                decision_policy=decision_policy,
                review_policy=review_policy,
                originals=originals,
            )
            agent = executor._agents.get(profile.agent_id)
            session = executor._sessions.create(
                agent_id=agent.id,
                title=f"plan {plan.id} review {step_id}"[:200],
                metadata={
                    "plan_id": plan.id,
                    "plan_revision": plan.revision,
                    "plan_step_id": step_id,
                    "generated_review": True,
                },
                trace_id=trace_id,
            )
            now = executor._clock.now()
            generated_run = PlanStepRun(
                plan_id=plan.id,
                revision=plan.revision,
                step_id=step_id,
                status=StepRunStatus.PENDING,
                task_id=step_task_id(plan, synthetic),
                updated_at=now,
            )
            try:
                outcome = executor._execute_on_agent(
                    plan,
                    synthetic,
                    generated_run,
                    agent=agent,
                    session=session,
                    budget=budget,
                    trace_id=trace_id,
                    actor=actor,
                    persist_run=False,
                )
                if outcome.run.status is StepRunStatus.WAITING_APPROVAL:
                    task_id = outcome.run.task_id
                    if task_id is None or executor._approvals.pending_for_task(task_id) is not None:
                        raise AwaitingWorker(profile.agent_id, "approval_pending")
                    outcome = executor._resume_step(
                        plan,
                        synthetic,
                        outcome.run,
                        budget=budget,
                        trace_id=trace_id,
                        actor=actor,
                        persist_run=False,
                    )
                if outcome.run.status is StepRunStatus.RETRY_SCHEDULED:
                    outcome = executor._resume_step(
                        plan,
                        synthetic,
                        outcome.run,
                        budget=budget,
                        trace_id=trace_id,
                        actor=actor,
                        persist_run=False,
                    )
                if outcome.run.status is StepRunStatus.RUNNING:
                    raise AwaitingWorker(profile.agent_id, "task_running")
                if outcome.run.status is StepRunStatus.WAITING_APPROVAL:
                    raise AwaitingWorker(profile.agent_id, "approval_pending")
                if outcome.run.status is not StepRunStatus.SUCCEEDED:
                    error = outcome.run.error or {}
                    raise TerminalDelegationError(
                        f"generated step {step_id} ended with {outcome.run.status.value}",
                        code=str(error.get("code") or "delegation_failed"),
                    )
                violation = evaluate_expectations(synthetic.expect, outcome.run.output)
                if violation is not None:
                    raise TerminalDelegationError(
                        violation.to_error()["message"], code="expectation_failed"
                    )
            except AwaitingWorker:
                raise
            except BudgetExceededError as exc:
                raise TerminalDelegationError(exc.message, code="budget_exhausted") from exc
            except Exception as exc:
                # A preflight failure is safe to fail over; later failures are not.
                if isinstance(exc, _PreflightError):
                    if exc.retryable:
                        raise PreExecutionError(str(exc)) from exc
                    raise TerminalDelegationError(str(exc), code=exc.code) from exc
                if isinstance(exc, TerminalDelegationError):
                    raise
                raise TerminalDelegationError(str(exc) or type(exc).__name__) from exc

            executor._refresh_budget_usage(plan, budget)
            self._record_revision(
                plan, runs, step_id, outcome.run.output, agent_id=profile.agent_id
            )
            report = parse_report(outcome.run.output)
            if report is not None:
                return report
            review = parse_review(outcome.run.output)
            if review is not None:
                return json.dumps(review.to_dict(), sort_keys=True)
            return self._text(outcome.run.output)

        def handles_approval(step: DelegatedStep) -> bool:
            """Let sensitive canonical tools own their exact-argument approval."""
            tool = step.payload.get("tool")
            if not isinstance(tool, str) or not tool:
                if step.step_id.startswith("review-"):
                    tool = review_policy.review_tool
                elif step.step_id.startswith("research-"):
                    tool = decision_policy.research_tool
            if not isinstance(tool, str) or not tool or not executor._registry.has(tool):
                return False
            return executor._registry.spec(tool).requires_approval

        # Supervisor uses this capability at both its approval check and commit point.
        run_generated.handles_approval = handles_approval  # type: ignore[attr-defined]
        return run_generated

    def executor_for_mission(self, mission: Any) -> Any:
        """Rebuild only generated work; original outcomes stay in the mission checkpoint."""
        link = mission.state.get("dag")
        if not isinstance(link, Mapping):
            raise ValidationError("mission is not linked to a DAG plan")
        plan_id = link.get("plan_id")
        revision = link.get("revision")
        if not isinstance(plan_id, str) or not isinstance(revision, int):
            raise ValidationError("DAG review link is incomplete")
        plan = self._executor._store.get(plan_id)
        if plan is None or plan.revision != revision:
            raise ConflictError(
                "DAG review plan revision changed",
                details={"plan_id": plan_id, "mission_id": mission.mission_id},
            )
        runs = {run.step_id: run for run in self._executor._store.list_step_runs(plan.id, revision)}
        raw_decision = mission.state.get("decision_policy")
        raw_resolution = mission.state.get("resolution")
        raw_review = (
            raw_resolution.get("review_policy") if isinstance(raw_resolution, Mapping) else None
        )
        if not isinstance(raw_decision, Mapping) or not isinstance(raw_review, Mapping):
            raise ValidationError("DAG review policies are missing from the mission")
        decision_policy = DecisionPolicy.from_dict(raw_decision)
        review_policy = ReviewPolicy.from_dict(raw_review)
        originals = {
            step.id: step for step in plan.steps if step.capability or step.agent_id is not None
        }
        return self._generated_executor(
            plan,
            runs,
            budget=budget_from_record(
                plan.budget,
                ledger=self._executor._budget_ledger,
                plan_id=plan.id,
                revision=plan.revision,
            ),
            trace_id=mission.trace_id,
            actor="scheduler",
            decision_policy=decision_policy,
            review_policy=review_policy,
            originals=originals,
        )

    def _outcome_from_mission(
        self, plan: PlanRecord, mission: Any, *, require_decision: bool
    ) -> DagReviewOutcome:
        resolution = mission.state.get("resolution")
        resolution = dict(resolution) if isinstance(resolution, Mapping) else {}
        raw_decision = mission.state.get("decision")
        decision = (
            DecisionRecord.from_dict(raw_decision) if isinstance(raw_decision, Mapping) else None
        )
        if require_decision and decision is None:
            raise ConflictError(
                "review mission finished without a durable decision",
                details={"mission_id": mission.mission_id},
            )
        waiting = mission.status == MissionStatus.ACTIVE and (
            self._trail_waiting(resolution) or self._pending_approval(plan) is not None
        )
        return DagReviewOutcome(
            mission_id=mission.mission_id,
            decision=decision,
            resolution=resolution,
            waiting=waiting,
            pending_approval_id=self._pending_approval(plan) if waiting else None,
            error=self._review_error(resolution),
        )

    def _cancel_generated_tasks(self, plan: PlanRecord) -> bool:
        """Close canonical work belonging to a terminated DAG review."""
        cancelled = False
        terminal = (
            TaskStatus.SUCCEEDED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
            TaskStatus.TIMED_OUT,
        )
        for task in self._executor._tasks.list():
            metadata = task.metadata if isinstance(task.metadata, dict) else {}
            if metadata.get("plan_id") != plan.id or metadata.get("plan_revision") != plan.revision:
                continue
            self._executor._approvals.cancel_unconsumed_for_task(task.id, actor="system")
            if task.status in terminal:
                continue
            try:
                self._executor._tasks.cancel(
                    task.id,
                    reason=f"plan {plan.id} review ended",
                    actor="system",
                )
                cancelled = True
            except ConflictError:
                # The runtime won a concurrent terminal transition.
                pass
        return cancelled

    def mirror_mission(self, mission_id: str) -> None:
        """Mirror scheduler-driven review state, including terminal crash recovery."""
        mission = self._executor._supervisor._missions.get(mission_id)
        link = mission.state.get("dag")
        if not isinstance(link, Mapping):
            return
        plan = self._executor._store.get(str(link.get("plan_id")))
        terminal = (PlanStatus.COMPLETED, PlanStatus.FAILED, PlanStatus.CANCELLED)
        if plan is None or plan.status in terminal:
            return
        revision = link.get("revision")
        if not isinstance(revision, int) or plan.revision != revision:
            raise ConflictError("DAG review plan revision changed")
        runs = {run.step_id: run for run in self._executor._store.list_step_runs(plan.id, revision)}
        if mission.status == MissionStatus.CANCELLED:
            task_cancelled = self._cancel_generated_tasks(plan)
            now = self._executor._clock.now()
            updated = replace(
                plan,
                status=PlanStatus.CANCELLED,
                pending_approval_id=None,
                error=None,
                result=None,
                updated_at=now,
            )
            if not self._executor._store.save(
                updated,
                expected_revision=plan.revision,
                expected_updated_at=plan.updated_at,
            ):
                stored = self._executor._store.get(plan.id)
                if stored is not None and stored.status in terminal:
                    return
                raise ConflictError(f"plan {plan.id} changed concurrently")
            self._executor._emit(
                EventType.PLAN_CANCELLED,
                updated,
                trace_id=mission.trace_id,
                extra={"reason": "mission_cancelled", "task_cancelled": task_cancelled},
            )
            return
        if mission.status == MissionStatus.FAILED:
            self._cancel_generated_tasks(plan)
        review = self._outcome_from_mission(plan, mission, require_decision=False)
        if mission.status == MissionStatus.ACTIVE:
            if not review.waiting:
                return
            status = PlanStatus.WAITING_APPROVAL
        elif review.error is not None and not review.waiting:
            status = PlanStatus.FAILED
        elif mission.status == MissionStatus.COMPLETED and all(
            run.status in (StepRunStatus.SUCCEEDED, StepRunStatus.SKIPPED) for run in runs.values()
        ):
            # Let the common finalizer enforce evaluation and accepted-decision gates.
            status = PlanStatus.COMPLETED
        else:
            status = PlanStatus.FAILED
        budget = budget_from_record(
            plan.budget,
            ledger=self._executor._budget_ledger,
            plan_id=plan.id,
            revision=plan.revision,
        )
        self._executor._finish(
            plan,
            runs,
            status,
            budget=budget,
            reports=[],
            tool_executions=[],
            trace_id=mission.trace_id,
            review=review,
        )

    def run(
        self,
        plan: PlanRecord,
        runs: dict[str, PlanStepRun],
        *,
        budget: Any,
        trace_id: str | None,
        actor: str,
    ) -> DagReviewOutcome | None:
        raw_review = plan.goal_spec.get("review_policy")
        raw_decision = plan.goal_spec.get("decision_policy")
        if not isinstance(raw_review, Mapping):
            return None
        if not isinstance(raw_decision, Mapping):
            raise ValidationError("review_policy requires a decision_policy")
        supervisor = self._executor._supervisor
        if supervisor is None or supervisor._missions is None:
            raise ValidationError("independent review requires a configured supervisor")
        review_policy = ReviewPolicy.from_dict(raw_review)
        decision_policy = DecisionPolicy.from_dict(raw_decision)
        if not review_policy.review_tool:
            raise ValidationError("review_policy.review_tool is required for DAG plans")
        steps, results = self._original_steps(plan, runs)
        originals = {
            step.id: step for step in plan.steps if step.capability or step.agent_id is not None
        }
        coord_id = self.coordination_id(plan)
        missions = self._executor._mission_service
        if missions is None:
            raise ValidationError("independent review requires a configured mission service")
        store = supervisor._missions
        deadline_seconds: float | None = None
        if plan.deadline_at is not None:
            remaining = (plan.deadline_at - self._executor._clock.now()).total_seconds()
            if remaining <= 0:
                raise BudgetExceededError(
                    "plan deadline exceeded",
                    details={"reason": "plan_deadline", "plan_id": plan.id},
                )
            deadline_seconds = min(remaining, supervisor.limits.max_deadline_seconds)
        try:
            mission = store.get(coord_id)
        except NotFoundError:
            state = supervisor._mission_state(
                steps,
                results,
                set(),
                decision_policy=decision_policy.to_dict(),
                resolution={
                    "review_policy": review_policy.to_dict(),
                    "trail": [],
                },
                dag={"plan_id": plan.id, "revision": plan.revision},
            )
            try:
                missions.create(
                    steps,
                    trace_id=trace_id or coord_id,
                    decision_policy=decision_policy,
                    review_policy=review_policy,
                    mission_id=coord_id,
                    checkpoint_state=state,
                    dag={"plan_id": plan.id, "revision": plan.revision},
                    deadline_seconds=deadline_seconds,
                )
                mission = store.get(coord_id)
            except sqlite3.IntegrityError as exc:
                # Another executor created the same deterministic review checkpoint.
                mission = store.get(coord_id)
                if mission is None:  # pragma: no cover - defensive
                    raise ConflictError("review mission creation raced") from exc
        if mission.status in MissionStatus.TERMINAL:
            return self._from_mission(plan, mission)
        if mission.status != MissionStatus.ACTIVE:
            raise ConflictError(
                "review mission requires reconciliation",
                details={"mission_id": coord_id, "status": mission.status},
            )

        generated = self._generated_executor(
            plan,
            runs,
            budget=budget,
            trace_id=trace_id,
            actor=actor,
            decision_policy=decision_policy,
            review_policy=review_policy,
            originals=originals,
        )
        # MissionService owns scheduling, durable resume, policy restoration, and the
        # supervisor lifecycle.  The supplied executor runs only generated canonical tasks.
        report = missions.run(
            coord_id,
            deadline_seconds=deadline_seconds,
            executor=generated,
        )
        mission = store.get(coord_id)
        resolution = mission.state.get("resolution")
        resolution = dict(resolution) if isinstance(resolution, Mapping) else {}
        decision = report.decision
        if decision is None and isinstance(mission.state.get("decision"), Mapping):
            decision = DecisionRecord.from_dict(mission.state["decision"])
        waiting = bool(report.waiting_steps) or self._trail_waiting(resolution)
        return DagReviewOutcome(
            mission_id=coord_id,
            decision=decision,
            resolution=resolution,
            waiting=waiting,
            pending_approval_id=self._pending_approval(plan) if waiting else None,
            error=self._review_error(resolution),
        )


__all__ = ["DagReviewCoordinator", "DagReviewOutcome"]
