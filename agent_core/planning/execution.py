"""Plan execution: compile a verified plan into the canonical task runtime.

A plan never execs tools itself.  :class:`PlanExecutor` compiles the verified
step list into the canonical tool-plan task input
(:mod:`agent_core.tasks.plan` — same ``id`` / ``tool`` / ``arguments`` /
``depends_on`` / ``expect`` contract), creates a task carrying the plan
linkage in its metadata (``plan_id``, ``plan_revision``, ``goal``), enqueues
it and runs it through :class:`~agent_core.runtime.executor.SequentialRuntime`.
Everything that happens next is the existing, already-tested machinery:

* per-step permission and approval gates (the approval bound to the exact
  resolved arguments),
* ``task_steps`` checkpoints and idempotency keys,
* retry scheduling for transient failures,
* ``WAITING_APPROVAL`` parking and approval-gated resume,
* ``expect`` gates evaluated after each step succeeds
  (``error.code = "expectation_failed"``).

The plan record mirrors the task outcome: ``completed`` / ``failed`` /
``waiting_approval`` / ``retry_scheduled`` / ``cancelled``.  A second execute
call on a plan whose task is parked for approval resumes it (after the
approval decision), exactly like ``POST /v1/tasks/{id}/execute``.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Any

from ..agents.service import AgentService
from ..clock import Clock, SystemClock
from ..errors import (
    AgentCoreError,
    ConfigurationError,
    ConflictError,
    NotFoundError,
    PlanInvalidError,
    ValidationError,
)
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..models import Agent, Session, Task, TaskStatus
from ..observability.logging import JsonLogger, get_logger
from ..runtime.base import ExecutionReport
from ..runtime.executor import SequentialRuntime
from ..sessions.service import SessionService
from ..tasks.approvals import ApprovalService
from ..tasks.service import TaskService
from .evaluation import evaluate_task_steps
from .spec import (
    DAG_EXECUTION_MODES,
    TERMINAL_PLAN_STATUSES,
    PlanRecord,
    PlanStatus,
    VerificationReport,
)
from .store import SqlitePlanStore
from .verifier import PlanVerifier

#: Task terminal statuses that map to a plan outcome.
_TASK_TO_PLAN: dict[TaskStatus, PlanStatus] = {
    TaskStatus.SUCCEEDED: PlanStatus.COMPLETED,
    TaskStatus.FAILED: PlanStatus.FAILED,
    TaskStatus.TIMED_OUT: PlanStatus.FAILED,
    TaskStatus.CANCELLED: PlanStatus.CANCELLED,
    TaskStatus.WAITING_APPROVAL: PlanStatus.WAITING_APPROVAL,
    TaskStatus.RETRY_SCHEDULED: PlanStatus.RETRY_SCHEDULED,
}

#: Plan status -> event emitted when an execution syncs to it.
_STATUS_EVENTS: dict[PlanStatus, str] = {
    PlanStatus.COMPLETED: EventType.PLAN_COMPLETED,
    PlanStatus.FAILED: EventType.PLAN_FAILED,
    PlanStatus.CANCELLED: EventType.PLAN_CANCELLED,
    PlanStatus.WAITING_APPROVAL: EventType.PLAN_WAITING_APPROVAL,
    PlanStatus.RETRY_SCHEDULED: EventType.PLAN_RETRY_SCHEDULED,
    PlanStatus.EXECUTING: EventType.PLAN_STARTED,
}

_OUTCOME_BY_STATUS: dict[PlanStatus, str] = {
    PlanStatus.COMPLETED: "succeeded",
    PlanStatus.FAILED: "failed",
    PlanStatus.CANCELLED: "cancelled",
    PlanStatus.WAITING_APPROVAL: "waiting_approval",
    PlanStatus.RETRY_SCHEDULED: "retry_scheduled",
    PlanStatus.EXECUTING: "running",
}


def plan_task_id(plan: PlanRecord) -> str:
    """Deterministic canonical task id for one sequential plan revision.

    A plan revision is materialized as one task.  Deriving its id closes the
    crash window between ``TaskService.create`` and persisting ``task_id`` on
    the plan: the next execute call rediscovers the same task instead of
    repeating the plan's external effects.
    """
    digest = hashlib.sha256(f"{plan.id}:{plan.revision}:plan-task".encode()).hexdigest()[:32]
    return f"tsk_plan_{digest}"


def _plan_title(plan: PlanRecord) -> str:
    excerpt = " ".join(plan.goal.split())
    if len(excerpt) > 120:
        excerpt = excerpt[:117] + "..."
    title = f"plan {plan.id} r{plan.revision}: {excerpt}"
    return title[:200]


class PlanExecutor:
    """Materialize and execute a verified plan through the task runtime."""

    def __init__(
        self,
        *,
        store: SqlitePlanStore,
        tasks: TaskService,
        runtime: SequentialRuntime,
        agents: AgentService,
        sessions: SessionService,
        approvals: ApprovalService,
        events: EventBus,
        verifier: PlanVerifier,
        clock: Clock | None = None,
        logger: JsonLogger | None = None,
        dag_executor: Any | None = None,
        registry: Any | None = None,
    ) -> None:
        self._store = store
        self._tasks = tasks
        self._runtime = runtime
        self._agents = agents
        self._sessions = sessions
        self._approvals = approvals
        self._events = events
        self._verifier = verifier
        self._registry = registry
        self._clock = clock or SystemClock()
        self._log = logger or get_logger("agent_core.planning")
        self._dag = dag_executor
        self._mission: Any | None = None

    def set_dag_executor(self, dag_executor: Any) -> None:
        self._dag = dag_executor

    def set_mission_bridge(self, bridge: Any) -> None:
        self._mission = bridge

    @property
    def mission_bridge(self) -> Any | None:
        return self._mission

    def _current_verifier(self) -> PlanVerifier:
        """Verify against the live registry, not a construction-time snapshot."""
        if self._registry is not None:
            return PlanVerifier.from_registry(self._registry)
        return self._verifier

    @property
    def tasks(self) -> TaskService:
        """Canonical task service (used by plan-level cancellation/recovery)."""
        return self._tasks

    # -- helpers ---------------------------------------------------------------

    def _emit(
        self,
        event_type: str,
        plan: PlanRecord,
        *,
        trace_id: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "plan_id": plan.id,
            "revision": plan.revision,
            "status": plan.status.value,
            "task_id": plan.task_id,
            "error_code": (plan.error or {}).get("code") if plan.error else None,
        }
        if extra:
            payload.update(extra)
        self._events.emit(
            Event(
                event_type=event_type,
                aggregate_type="plan",
                aggregate_id=plan.id,
                payload=payload,
                trace_id=trace_id,
                occurred_at=self._clock.now(),
            )
        )

    def _resolve_agent(
        self, plan: PlanRecord, agent_id: str | None, session_id: str | None
    ) -> tuple[Agent, Session]:
        resolved_agent_id = agent_id or plan.agent_id
        resolved_session_id = session_id or plan.session_id
        if not resolved_agent_id:
            raise ValidationError(
                "agent_id is required to execute a plan", details={"field": "agent_id"}
            )
        if not resolved_session_id:
            raise ValidationError(
                "session_id is required to execute a plan", details={"field": "session_id"}
            )
        if plan.agent_id is not None and plan.agent_id != resolved_agent_id:
            raise ValidationError(
                "the plan is bound to a different agent",
                details={
                    "field": "agent_id",
                    "plan_agent_id": plan.agent_id,
                    "agent_id": resolved_agent_id,
                },
            )
        if plan.session_id is not None and plan.session_id != resolved_session_id:
            raise ValidationError(
                "the plan is bound to a different session",
                details={
                    "field": "session_id",
                    "plan_session_id": plan.session_id,
                    "session_id": resolved_session_id,
                },
            )
        try:
            agent = self._agents.get(resolved_agent_id)
        except NotFoundError:
            raise NotFoundError(
                f"agent not found: {resolved_agent_id}", details={"agent_id": resolved_agent_id}
            ) from None
        try:
            session = self._sessions.get(resolved_session_id)
        except NotFoundError:
            raise NotFoundError(
                f"session not found: {resolved_session_id}",
                details={"session_id": resolved_session_id},
            ) from None
        if session.agent_id != agent.id:
            raise ValidationError(
                "session does not belong to the given agent",
                details={"session_id": session.id, "agent_id": agent.id},
            )
        return agent, session

    def _with_history_outcome(
        self, plan: PlanRecord, outcome: str, task_id: str | None
    ) -> PlanRecord:
        if not plan.history:
            return plan
        latest = plan.history[-1]
        updated = replace(
            latest,
            outcome=outcome,
            task_id=task_id if task_id is not None else latest.task_id,
        )
        return replace(plan, history=(*plan.history[:-1], updated))

    def _evaluate_success_criteria(self, plan: PlanRecord, task: Task) -> PlanRecord:
        """Evaluate sequential-plan acceptance from persisted task checkpoints."""
        if plan.status is not PlanStatus.COMPLETED:
            return plan
        history = self._tasks.history(task.id)
        evaluation = evaluate_task_steps(
            plan,
            history.steps,
            evaluated_at=self._clock.now(),
            criteria=plan.goal_spec.get("success_criteria_checks"),
        )
        if not evaluation.passed:
            return replace(
                plan,
                status=PlanStatus.FAILED,
                evaluation=evaluation.to_dict(),
                error={
                    "code": "success_criteria_failed",
                    "message": evaluation.summary,
                    "failed_checks": [
                        check.to_dict() for check in evaluation.checks if not check.passed
                    ],
                },
                result=None,
                updated_at=self._clock.now(),
            )
        return replace(plan, evaluation=evaluation.to_dict())

    def _sync_from_task(self, plan: PlanRecord, task: Task) -> PlanRecord:
        mapped = _TASK_TO_PLAN.get(task.status, PlanStatus.EXECUTING)
        now = self._clock.now()
        error = dict(task.error) if task.error else None
        result = dict(task.result) if task.result else None
        pending: str | None = None
        if mapped is PlanStatus.WAITING_APPROVAL:
            approval = self._approvals.pending_for_task(task.id)
            pending = approval.id if approval is not None else plan.pending_approval_id
        updated = replace(
            plan,
            status=mapped,
            updated_at=now,
            task_id=task.id,
            pending_approval_id=pending,
            error=error,
            result=result if mapped is PlanStatus.COMPLETED else None,
        )
        updated = self._with_history_outcome(updated, _OUTCOME_BY_STATUS[mapped], task.id)
        return updated

    def cancel_task(
        self,
        plan: PlanRecord,
        *,
        reason: str | None = None,
        actor: str = "operator",
        trace_id: str | None = None,
    ) -> bool:
        """Cancel the plan's task when it is still non-terminal; True when cancelled."""
        if plan.task_id is None:
            return False
        task = self._tasks.get(plan.task_id)
        if task.status in (
            TaskStatus.SUCCEEDED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
            TaskStatus.TIMED_OUT,
        ):
            return False
        self._tasks.cancel(
            task.id,
            reason=reason or f"plan {plan.id} cancelled",
            actor=actor,
            trace_id=trace_id,
        )
        return True

    # -- public ----------------------------------------------------------------

    def execute(
        self,
        plan: PlanRecord,
        *,
        agent_id: str | None = None,
        session_id: str | None = None,
        trace_id: str | None = None,
        actor: str = "operator",
        replan_callback: Any | None = None,
    ) -> tuple[PlanRecord, ExecutionReport | None]:
        """Run (or resume) ``plan``; returns the synced plan and the runtime report."""
        if plan.execution_mode == "mission":
            if self._mission is None:
                raise ConfigurationError("mission plan executor is not configured")
            return self._mission.start(plan, trace_id=trace_id), None
        if plan.execution_mode in DAG_EXECUTION_MODES:
            if self._dag is None:
                raise ConfigurationError("DAG plan executor is not configured")
            return self._dag.execute(
                plan,
                agent_id=agent_id,
                session_id=session_id,
                trace_id=trace_id,
                actor=actor,
                replan_callback=replan_callback,
            )
        if plan.status in TERMINAL_PLAN_STATUSES:
            raise ConflictError(
                f"plan {plan.id} is already terminal ({plan.status.value}); "
                "revise it or create a new plan",
                details={"plan_id": plan.id, "status": plan.status.value},
            )
        if plan.status is PlanStatus.EXECUTING and plan.task_id is not None:
            task = self._tasks.get(plan.task_id)
            if task.status is TaskStatus.RUNNING:
                raise ConflictError(
                    f"plan {plan.id} is already executing",
                    details={"plan_id": plan.id, "task_id": task.id},
                )
        agent, session = self._resolve_agent(plan, agent_id, session_id)
        delegated = [
            step.id
            for step in plan.steps
            if step.capability is not None or step.agent_id is not None
        ]
        if delegated:
            # Sequential execution is one canonical task owned by the bound
            # agent; silently dropping delegation metadata would execute the
            # wrong authority boundary.
            raise ValidationError(
                "step delegation requires execution_mode='dag'",
                details={"step_ids": delegated, "execution_mode": plan.execution_mode},
            )
        # Re-verify against the live registry and the agent's current grants:
        # a tool disabled or a grant revoked after creation stops the plan
        # before anything executes.
        report: VerificationReport = self._current_verifier().verify(plan.steps, agent=agent)
        if not report.ok:
            raise PlanInvalidError(
                "the plan no longer passes verification against the current registry and grants",
                issues=report.issues,
                attempts=0,
                transcript=(
                    {
                        "attempt": 0,
                        "stage": "execute_reverify",
                        "ok": False,
                        "issues": [issue.to_dict() for issue in report.issues],
                    },
                ),
            )

        now = self._clock.now()
        materialized = False
        if plan.task_id is None:
            # Scheduling/delegation metadata is plan-layer state; the
            # canonical task contract accepts only the step itself.
            task_input = {"steps": [step.to_task_dict() for step in plan.steps]}
            task_id = plan_task_id(plan)
            existing: Task | None
            try:
                existing = self._tasks.get(task_id)
            except NotFoundError:
                existing = None
            if existing is None:
                task = self._tasks.create(
                    agent_id=agent.id,
                    session_id=session.id,
                    title=_plan_title(plan),
                    input=task_input,
                    metadata={
                        "plan_id": plan.id,
                        "plan_revision": plan.revision,
                        "goal": plan.goal[:2000],
                    },
                    trace_id=trace_id,
                    task_id=task_id,
                )
                materialized = True
            else:
                task = existing
                metadata = task.metadata if isinstance(task.metadata, dict) else {}
                if (
                    task.agent_id != agent.id
                    or task.session_id != session.id
                    or metadata.get("plan_id") != plan.id
                    or metadata.get("plan_revision") != plan.revision
                ):
                    raise ConflictError(
                        "deterministic plan task id is already owned by another task",
                        details={"task_id": task.id, "plan_id": plan.id},
                    )
            if task.status in (
                TaskStatus.SUCCEEDED,
                TaskStatus.FAILED,
                TaskStatus.TIMED_OUT,
                TaskStatus.CANCELLED,
            ):
                # The previous process created (and possibly finished) the
                # task but died before linking it to the plan.
                synced = self._sync_from_task(plan, task)
                synced = self._evaluate_success_criteria(synced, task)
                if not self._store.save(
                    synced,
                    expected_revision=plan.revision,
                    expected_updated_at=plan.updated_at,
                ):
                    raise ConflictError(
                        f"plan {plan.id} changed concurrently", details={"plan_id": plan.id}
                    )
                event_type = _STATUS_EVENTS.get(synced.status)
                if event_type is not None:
                    self._emit(event_type, synced, trace_id=trace_id)
                return synced, ExecutionReport(
                    task=task,
                    completed=task.status is TaskStatus.SUCCEEDED,
                    pending_approval_id=synced.pending_approval_id,
                )
            if task.status is TaskStatus.CREATED:
                task = self._tasks.enqueue(task.id, trace_id=trace_id)
            updated = replace(
                plan,
                status=PlanStatus.EXECUTING,
                updated_at=now,
                agent_id=agent.id,
                session_id=session.id,
                task_id=task.id,
                pending_approval_id=None,
                error=None,
                result=None,
            )
            updated = self._with_history_outcome(updated, "running", task.id)
            if not self._store.save(
                updated,
                expected_revision=plan.revision,
                expected_updated_at=plan.updated_at,
            ):
                raise ConflictError(
                    f"plan {plan.id} changed concurrently", details={"plan_id": plan.id}
                )
            plan = updated
            self._emit(EventType.PLAN_STARTED, plan, trace_id=trace_id)
        else:
            task = self._tasks.get(plan.task_id)

        if task.status is TaskStatus.RUNNING:
            # A task created just before a crash may still be owned by the
            # terminated process.  Recovery is explicit; never execute it twice.
            raise ConflictError(
                "plan task is already running; call recover if it is an orphan",
                details={"plan_id": plan.id, "task_id": task.id},
            )

        # A scheduled retry is honored by an explicit execute call: release it
        # (forcing past any remaining backoff) so the runtime can claim it.
        if task.status is TaskStatus.RETRY_SCHEDULED:
            task = self._tasks.retry(task.id, actor=actor, trace_id=trace_id)

        try:
            report_obj = self._runtime.execute(task.id, trace_id=trace_id)
            resulting_task = report_obj.task
        except AgentCoreError:
            # Reflect the task's actual state (e.g. DuplicateExecutionError
            # means another executor owns it) before propagating the error.
            current = self._tasks.get(task.id)
            synced = self._sync_from_task(plan, current)
            if synced != plan:
                self._store.save(
                    synced,
                    expected_revision=plan.revision,
                    expected_updated_at=plan.updated_at,
                )
            raise

        previous_status = plan.status
        synced = self._sync_from_task(plan, resulting_task)
        synced = self._evaluate_success_criteria(synced, resulting_task)
        if synced != plan:
            if not self._store.save(
                synced,
                expected_revision=plan.revision,
                expected_updated_at=plan.updated_at,
            ):
                latest = self._store.get(plan.id)
                if latest is not None:
                    synced = latest
            else:
                event_type = _STATUS_EVENTS.get(synced.status)
                if event_type is not None and synced.status is not previous_status:
                    self._emit(event_type, synced, trace_id=trace_id)
        self._log.info(
            "planning.executed",
            plan_id=synced.id,
            revision=synced.revision,
            task_id=synced.task_id,
            status=synced.status.value,
            materialized=materialized,
            trace_id=trace_id,
        )
        return synced, report_obj


__all__ = ["PlanExecutor", "plan_task_id"]
