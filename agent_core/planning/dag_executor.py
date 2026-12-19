"""DAG plan execution on top of the canonical task runtime.

The scheduler in this module never invokes tools directly.  Every step is
materialized as a one-step canonical task and executed by
:class:`~agent_core.runtime.executor.SequentialRuntime`, so permission,
approval, idempotency, retry, timeout, checkpoint and audit semantics are the
same as for any other task.  The scheduler adds:

* validated dependency ordering with bounded parallel batches;
* durable per-step state (``plan_steps``) and resume after approval/retry;
* failure propagation to descendants while independent branches continue;
* optional capability-based delegation through the existing
  :class:`~agent_core.multi_agent.supervisor.SupervisorAgent`;
* plan-scoped BudgetLedger-backed admission and deadline enforcement.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import threading
import time
from dataclasses import dataclass, replace
from typing import Any

from ..agents.service import AgentService
from ..clock import Clock, SystemClock
from ..errors import (
    AgentBusyError,
    AgentCoreError,
    BudgetExceededError,
    ConflictError,
    NotFoundError,
    PlanInvalidError,
)
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..models import AgentStatus, ApprovalStatus, TaskStatus
from ..multi_agent.decision import (
    DecisionPolicy,
    DecisionRecord,
    SpecialistOutcome,
    evaluate_decision,
    parse_report,
)
from ..multi_agent.supervisor import (
    DelegatedStep,
    PreExecutionError,
    SupervisorAgent,
    TerminalDelegationError,
    _DecisionAgentState,
)
from ..observability.logging import JsonLogger, get_logger
from ..runtime.base import ExecutionReport
from ..runtime.executor import SequentialRuntime
from ..runtime.support import RETRYABLE_ERROR_CODES
from ..sessions.service import SessionService
from ..tasks.approvals import ApprovalService
from ..tasks.plan import UnresolvedReferenceError, resolve_arguments
from ..tasks.service import TaskService
from ..tasks.step_gates import evaluate_expectations
from .budget import BudgetUsage, PlanBudget, budget_from_record, usage_from_invocations
from .evaluation import evaluate_plan
from .graph import PlanGraph
from .limits import PlanningLimits
from .spec import (
    TERMINAL_PLAN_STATUSES,
    PlanRecord,
    PlanStatus,
    PlanStep,
    PlanStepRun,
    StepRunStatus,
)
from .store import SqlitePlanStore
from .verifier import PlanVerifier

_MAX_EXECUTION_ROUNDS = 10_000
_MAX_CAPACITY_WAIT_SECONDS = 300.0
_TERMINAL_RUN = frozenset(
    {
        StepRunStatus.SUCCEEDED,
        StepRunStatus.FAILED,
        StepRunStatus.BLOCKED,
        StepRunStatus.SKIPPED,
        StepRunStatus.CANCELLED,
    }
)


def step_task_id(plan: PlanRecord, step: PlanStep) -> str:
    """Deterministic canonical task id for one plan revision step.

    A plan revision is immutable and a step is executed at most once per
    revision, so its task identity can be derived instead of randomized.  The
    unique id lets a retry after a process crash rediscover a task that was
    created just before the crash instead of repeating its external effect.
    """
    digest = hashlib.sha256(f"{plan.id}:{plan.revision}:{step.id}".encode()).hexdigest()[:32]
    return f"tsk_plan_{digest}"


@dataclass(slots=True)
class _StepOutcome:
    step_id: str
    run: PlanStepRun
    report: ExecutionReport | None = None
    tool_executions: list[dict[str, Any]] | None = None


def _auto_replan_failure(run: PlanStepRun) -> bool:
    """Whether a failed step is safe/useful to replan automatically.

    Automatic replanning is a retry of a failed subgraph under a new revision,
    not a way to bypass deterministic policy/contract decisions.  Reuse the
    canonical runtime's retry classification: transient transport/runtime
    failures and tool-declared transient errors may be attempted again;
    expectation, validation, permission and budget failures are authoritative.
    """
    if run.status is not StepRunStatus.FAILED:
        return False
    error = run.error or {}
    if error.get("code") in RETRYABLE_ERROR_CODES:
        return True
    details = error.get("details")
    return isinstance(details, dict) and details.get("retryable") is True


class _PreflightError(Exception):
    """Step could not be materialized; ``retryable`` means no task/tool ran."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "step_unavailable",
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.details = details or {}


class DagPlanExecutor:
    """Execute a plan revision as a bounded, durable DAG."""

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
        resolver: Any,
        limits: PlanningLimits | None = None,
        supervisor: SupervisorAgent | None = None,
        model_invocations: Any | None = None,
        budget_ledger: Any | None = None,
        clock: Clock | None = None,
        logger: JsonLogger | None = None,
        replan_callback: Any | None = None,
        registry: Any | None = None,
        mission_service: Any | None = None,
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
        self._resolver = resolver
        self._mission_service = mission_service
        self._limits = limits or PlanningLimits()
        self._supervisor = supervisor
        self._model_invocations = model_invocations
        self._budget_ledger = budget_ledger
        self._clock = clock or SystemClock()
        self._log = logger or get_logger("agent_core.planning.dag")
        self._replan_callback = replan_callback
        self._usage_lock = threading.Lock()

    def _current_verifier(self) -> PlanVerifier:
        """Verify against the live registry, not a construction-time snapshot."""
        if self._registry is not None:
            return PlanVerifier.from_registry(self._registry)
        return self._verifier

    # -- events ----------------------------------------------------------------

    def _emit(
        self,
        event_type: str,
        plan: PlanRecord,
        *,
        trace_id: str | None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "plan_id": plan.id,
            "revision": plan.revision,
            "status": plan.status.value,
            "task_id": plan.task_id,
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
        if plan.status in TERMINAL_PLAN_STATUSES:
            raise ConflictError(
                f"plan {plan.id} is already terminal ({plan.status.value}); "
                "replan it or create a new plan",
                details={"plan_id": plan.id, "status": plan.status.value},
            )
        graph = PlanGraph(plan.steps)
        if not graph.valid:
            raise PlanInvalidError(
                "the plan dependency graph is not executable",
                issues=(),
                attempts=0,
                transcript=(
                    {
                        "attempt": 0,
                        "stage": "dag_validate",
                        "ok": False,
                        "missing_dependencies": dict(graph.missing_dependencies),
                        "cycles": list(graph.cycles),
                    },
                ),
            )
        agent, session = self._resolver(plan, agent_id, session_id)
        self._verify_targets(plan, agent)
        self._ensure_step_runs(plan)
        now = self._clock.now()
        previous = plan
        plan = replace(
            plan,
            status=PlanStatus.EXECUTING,
            updated_at=now,
            agent_id=agent.id,
            session_id=session.id,
            error=None,
        )
        if not self._store.save(
            plan,
            expected_revision=previous.revision,
            expected_updated_at=previous.updated_at,
        ):
            raise ConflictError(
                f"plan {plan.id} changed concurrently", details={"plan_id": plan.id}
            )
        self._emit(EventType.PLAN_STARTED, plan, trace_id=trace_id)
        budget = budget_from_record(
            plan.budget,
            ledger=self._budget_ledger,
            plan_id=plan.id,
            revision=plan.revision,
        )
        budget.start_revision(self._current_revision_usage(plan))
        # Older/externally-created plans may not carry the baseline yet.
        # Persist it before any new provider call so a later crash cannot
        # reconstruct the wrong baseline from cumulative usage.
        if not isinstance(plan.budget.get("revision_base_usage"), dict):
            baseline_budget = dict(plan.budget)
            baseline_budget["revision_base_usage"] = budget.revision_base_usage.to_dict()
            baselined = replace(plan, budget=baseline_budget, updated_at=self._clock.now())
            if not self._store.save(
                baselined,
                expected_revision=plan.revision,
                expected_updated_at=plan.updated_at,
            ):
                raise ConflictError(
                    f"plan {plan.id} changed concurrently",
                    details={"plan_id": plan.id},
                )
            plan = baselined
        return self._run_loop(
            plan,
            graph=graph,
            agent=agent,
            session=session,
            budget=budget,
            trace_id=trace_id,
            actor=actor,
            replan_callback=replan_callback or self._replan_callback,
        )

    # -- setup -----------------------------------------------------------------

    def _verify_targets(self, plan: PlanRecord, primary: Any) -> None:
        """Verify tools/grants per target before anything executes."""
        if not plan.delegation_allowed:
            unauthorized = [
                step.id
                for step in plan.steps
                if step.capability is not None
                or (step.agent_id is not None and step.agent_id != primary.id)
            ]
            if unauthorized:
                from .spec import VerificationIssue

                raise PlanInvalidError(
                    "the plan was not authorized for cross-agent delegation",
                    issues=tuple(
                        VerificationIssue(
                            code="delegation_not_authorized",
                            message=(f"step {step_id}: plan delegation authority is disabled"),
                            step_id=step_id,
                        )
                        for step_id in unauthorized
                    ),
                    attempts=0,
                    transcript=(),
                )
        overrides: dict[str, Any] = {}
        unscoped: set[str] = set()
        target_issues: list[Any] = []
        available_agents: list[Any] | None = None
        for step in plan.steps:
            if step.agent_id:
                try:
                    target = self._agents.get(step.agent_id)
                except NotFoundError:
                    raise PlanInvalidError(
                        f"delegated agent not found: {step.agent_id}",
                        issues=(),
                        attempts=0,
                        transcript=(),
                    ) from None
                overrides[step.id] = target
                if target.status in (
                    AgentStatus.ARCHIVED,
                    AgentStatus.SUSPENDED,
                    AgentStatus.FAILED,
                ):
                    target_issues.append(
                        {
                            "code": "target_agent_unavailable",
                            "message": (
                                f"step {step.id}: target agent {target.id!r} is "
                                f"{target.status.value}"
                            ),
                            "step_id": step.id,
                        }
                    )
            elif step.capability:
                # The capability may select a worker whose grants differ from
                # the primary agent; prove at least one live worker can take
                # it, then re-verify the selected worker before its task.
                unscoped.add(step.id)
                if self._supervisor is None:
                    target_issues.append(
                        {
                            "code": "delegation_unavailable",
                            "message": (
                                f"step {step.id}: multi-agent supervisor is not configured"
                            ),
                            "step_id": step.id,
                        }
                    )
                    continue
                if available_agents is None:
                    available_agents = self._agents.list(limit=500)
                eligible = [
                    candidate
                    for candidate in available_agents
                    if candidate.status
                    not in (
                        AgentStatus.ARCHIVED,
                        AgentStatus.SUSPENDED,
                        AgentStatus.FAILED,
                    )
                    and step.capability in candidate.capabilities
                    and step.tool in candidate.allowed_tools
                ]
                if not eligible:
                    target_issues.append(
                        {
                            "code": "no_capable_agent",
                            "message": (
                                f"step {step.id}: no active agent provides capability "
                                f"{step.capability!r} and is granted tool {step.tool!r}"
                            ),
                            "step_id": step.id,
                            "tool": step.tool,
                        }
                    )
        report = self._current_verifier().verify(
            plan.steps,
            agent=primary,
            agent_by_step=overrides,
            skip_agent_check=frozenset(unscoped),
            # DAG scheduling resolves declaration-independent topological
            # order, so forward references are valid here.
            allow_forward_dependencies=True,
        )
        if target_issues or not report.ok:
            from .spec import VerificationIssue

            issues = (
                tuple(VerificationIssue.from_dict(item) for item in target_issues) + report.issues
            )
            raise PlanInvalidError(
                "the plan does not pass verification for its target agents",
                issues=issues,
                attempts=0,
                transcript=(),
            )

    def _ensure_step_runs(self, plan: PlanRecord) -> None:
        existing = {run.step_id: run for run in self._store.list_step_runs(plan.id, plan.revision)}
        if len(existing) == len(plan.steps) and all(step.id in existing for step in plan.steps):
            return
        now = self._clock.now()
        runs: list[PlanStepRun] = []
        for step in plan.steps:
            current = existing.get(step.id)
            if current is not None:
                runs.append(current)
                continue
            runs.append(
                PlanStepRun(
                    plan_id=plan.id,
                    revision=plan.revision,
                    step_id=step.id,
                    status=StepRunStatus.PENDING,
                    updated_at=now,
                )
            )
        # A partially materialized revision (for example after a crash while
        # writing rows) must be completed, not left permanently incomplete.
        self._store.replace_step_runs(plan.id, plan.revision, runs)

    # -- scheduler -------------------------------------------------------------

    def _block_descendants(
        self,
        plan: PlanRecord,
        graph: PlanGraph,
        runs: dict[str, PlanStepRun],
        *,
        trace_id: str | None,
    ) -> dict[str, PlanStepRun]:
        """Mark pending descendants of failed/blocked steps BLOCKED."""
        failed = {
            step_id
            for step_id, run in runs.items()
            if run.status
            in (
                StepRunStatus.FAILED,
                StepRunStatus.BLOCKED,
                StepRunStatus.CANCELLED,
                StepRunStatus.SKIPPED,
            )
        }
        if not failed:
            return runs
        completed = {
            step_id for step_id, run in runs.items() if run.status is StepRunStatus.SUCCEEDED
        }
        blocked_now = graph.blocked_by(tuple(failed)) - failed - completed
        if not blocked_now:
            return runs
        updated_runs = dict(runs)
        for step in plan.steps:
            run = updated_runs.get(step.id)
            if step.id in blocked_now and run is not None and run.status is StepRunStatus.PENDING:
                blocked_run = replace(
                    run,
                    status=StepRunStatus.BLOCKED,
                    error={
                        "code": "dependency_failed",
                        "message": "a dependency did not succeed",
                    },
                    updated_at=self._clock.now(),
                )
                self._store.update_step_run(
                    blocked_run, expected_status=StepRunStatus.PENDING.value
                )
                updated_runs[step.id] = blocked_run
                self._emit(
                    EventType.PLAN_STEP_BLOCKED,
                    plan,
                    trace_id=trace_id,
                    extra={"step_id": step.id, "error_code": "dependency_failed"},
                )
        return updated_runs

    def _resumable_waiting_runs(self, runs: dict[str, PlanStepRun]) -> list[str]:
        """Waiting steps whose approval/task has moved past the parked state."""
        resumable: list[str] = []
        for step_id, run in runs.items():
            if run.status is not StepRunStatus.WAITING_APPROVAL:
                continue
            if run.task_id is None:
                continue
            task = self._tasks.get(run.task_id)
            if task.status is not TaskStatus.WAITING_APPROVAL:
                resumable.append(step_id)
                continue
            if run.approval_id is None:
                continue
            approval = self._approvals.get(run.approval_id)
            if approval.status is not ApprovalStatus.PENDING:
                resumable.append(step_id)
        return resumable

    def _select_batch(
        self,
        plan: PlanRecord,
        graph: PlanGraph,
        ready_ids: list[str],
    ) -> list[str]:
        """Pack a priority-ordered ready set under concurrency and resources."""
        if not ready_ids:
            return []
        capacities = graph.resource_capacities()
        by_id = {step.id: step for step in plan.steps}
        used: dict[str, int] = {}
        batch: list[str] = []
        limit = max(1, plan.max_concurrent)
        for step_id in ready_ids:
            if len(batch) >= limit:
                break
            step = by_id[step_id]
            if all(
                used.get(name, 0) + demand <= capacities.get(name, 0)
                for name, demand in step.resources.items()
            ):
                batch.append(step_id)
                for name, demand in step.resources.items():
                    used[name] = used.get(name, 0) + demand
        if not batch:
            # Effective capacities are >= every individual demand, so this is
            # only a defensive fallback against malformed resource metadata.
            return [ready_ids[0]]
        return batch

    def _run_loop(
        self,
        plan: PlanRecord,
        *,
        graph: PlanGraph,
        agent: Any,
        session: Any,
        budget: PlanBudget,
        trace_id: str | None,
        actor: str,
        replan_callback: Any | None = None,
    ) -> tuple[PlanRecord, ExecutionReport | None]:
        reports: list[ExecutionReport] = []
        tool_executions: list[dict[str, Any]] = []
        rounds = 0
        decision_state: _DecisionAgentState | None = None
        decision_state_revision: int | None = None
        while rounds < _MAX_EXECUTION_ROUNDS:
            rounds += 1
            runs = {run.step_id: run for run in self._store.list_step_runs(plan.id, plan.revision)}
            if decision_state_revision != plan.revision:
                raw_decision_policy = plan.goal_spec.get("decision_policy")
                policy = (
                    DecisionPolicy.from_dict(raw_decision_policy) if raw_decision_policy else None
                )
                decision_state = (
                    _DecisionAgentState(policy)
                    if policy is not None and (policy.min_specialists > 1 or policy.min_voters > 1)
                    else None
                )
                decision_state_revision = plan.revision
            if decision_state is not None:
                # Plan steps are delegated in separate supervisor calls.  Seed
                # claims only from final runs: a pending/waiting/retrying step
                # must be able to continue on its existing authorized worker.
                with decision_state.lock:
                    decision_state.agents.update(
                        run.agent_id
                        for run in runs.values()
                        if run.status in _TERMINAL_RUN and run.agent_id
                    )
            # Reconcile rows left RUNNING by a terminated executor with
            # canonical task state.  Never recover tasks globally from inside a
            # plan: that could interrupt unrelated plans/sessions.  A task that
            # is still RUNNING is either owned by another executor or an
            # orphan; the explicit recover endpoint handles the latter.
            stale = [run for run in runs.values() if run.status is StepRunStatus.RUNNING]
            if stale:
                for run in stale:
                    if run.task_id is None:
                        raise ConflictError(
                            "running plan step has no canonical task",
                            details={"plan_id": plan.id, "step_id": run.step_id},
                        )
                    task = self._tasks.get(run.task_id)
                    if task.status is TaskStatus.RUNNING:
                        raise ConflictError(
                            "plan step task is already running; " "call recover if it is an orphan",
                            details={
                                "plan_id": plan.id,
                                "step_id": run.step_id,
                                "task_id": task.id,
                            },
                        )
                    if task.status in (TaskStatus.CREATED, TaskStatus.QUEUED):
                        synced = replace(
                            run,
                            status=StepRunStatus.PENDING,
                            updated_at=self._clock.now(),
                        )
                    else:
                        synced = self._sync_from_task(run, task)
                    if synced.status is StepRunStatus.RUNNING:
                        raise ConflictError(
                            "plan step task is already running",
                            details={"plan_id": plan.id, "step_id": run.step_id},
                        )
                    self._store.update_step_run(synced, expected_status=StepRunStatus.RUNNING.value)
                runs = {
                    run.step_id: run for run in self._store.list_step_runs(plan.id, plan.revision)
                }

            completed = {
                step_id for step_id, run in runs.items() if run.status is StepRunStatus.SUCCEEDED
            }
            failed = {
                step_id
                for step_id, run in runs.items()
                if run.status
                in (
                    StepRunStatus.FAILED,
                    StepRunStatus.BLOCKED,
                    StepRunStatus.CANCELLED,
                    StepRunStatus.SKIPPED,
                )
            }
            # Failure propagation: descendants of failed/blocked steps can
            # never run in this revision.
            runs = self._block_descendants(plan, graph, runs, trace_id=trace_id)
            completed = {
                step_id for step_id, run in runs.items() if run.status is StepRunStatus.SUCCEEDED
            }
            failed = {
                step_id
                for step_id, run in runs.items()
                if run.status
                in (
                    StepRunStatus.FAILED,
                    StepRunStatus.BLOCKED,
                    StepRunStatus.CANCELLED,
                    StepRunStatus.SKIPPED,
                )
            }

            ready_ids = [
                step_id
                for step_id in graph.ready(completed=tuple(completed), failed=tuple(failed))
                if runs[step_id].status in (StepRunStatus.PENDING, StepRunStatus.RETRY_SCHEDULED)
            ]
            waiting = [run for run in runs.values() if run.status is StepRunStatus.WAITING_APPROVAL]
            resume_ids = self._resumable_waiting_runs(runs)
            if not ready_ids and not resume_ids:
                if waiting:
                    return self._finish(
                        plan,
                        runs,
                        PlanStatus.WAITING_APPROVAL,
                        budget=budget,
                        reports=reports,
                        tool_executions=tool_executions,
                        trace_id=trace_id,
                    )
                # No runnable work remains.  RUNNING rows were reconciled
                # above (an owned task raises), and a RETRY_SCHEDULED row
                # whose dependencies can never complete is a terminal failure
                # for this revision, not a reason to spin until the round cap.
                break

            # The plan-level concurrency bound and resource capacities are
            # authoritative; the global per-agent limit is enforced inside
            # each worker via TaskService.wait_for_agent_capacity().  Resumed
            # approval steps count against the same bound.
            limit = max(1, plan.max_concurrent)
            batch = resume_ids[:limit]
            if len(batch) < limit:
                batch.extend(self._select_batch(plan, graph, ready_ids)[: limit - len(batch)])
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=len(batch), thread_name_prefix="plan-dag"
            ) as pool:
                futures = {
                    pool.submit(
                        self._run_step_guarded,
                        plan,
                        graph,
                        runs[step_id],
                        agent=agent,
                        session=session,
                        budget=budget,
                        trace_id=trace_id,
                        actor=actor,
                        decision_state=decision_state,
                    ): step_id
                    for step_id in batch
                }
                for future in concurrent.futures.as_completed(futures):
                    outcome = future.result()
                    runs[outcome.step_id] = outcome.run
                    if outcome.report is not None:
                        reports.append(outcome.report)
                    if outcome.tool_executions:
                        tool_executions.extend(outcome.tool_executions)
                    with self._usage_lock:
                        self._refresh_budget_usage(plan, budget)
                    if outcome.run.status is StepRunStatus.FAILED:
                        self._emit(
                            EventType.PLAN_STEP_FAILED,
                            plan,
                            trace_id=trace_id,
                            extra={
                                "step_id": outcome.step_id,
                                "task_id": outcome.run.task_id,
                                "error_code": (outcome.run.error or {}).get("code"),
                            },
                        )
                    elif outcome.run.status is StepRunStatus.SUCCEEDED:
                        self._emit(
                            EventType.PLAN_STEP_COMPLETED,
                            plan,
                            trace_id=trace_id,
                            extra={
                                "step_id": outcome.step_id,
                                "task_id": outcome.run.task_id,
                                "attempts": outcome.run.attempts,
                            },
                        )
            # Persist the plan budget counters and failure propagation after
            # every batch.  Independent ready branches run before a replan is
            # attempted; otherwise a single failed branch could starve healthy
            # work merely because the planner is allowed to revise it.
            plan = self._update_plan_budget(plan, budget)
            runs = self._block_descendants(plan, graph, runs, trace_id=trace_id)
            retryable_failure = any(_auto_replan_failure(run) for run in runs.values())
            if replan_callback is not None and retryable_failure:
                completed_now = {
                    step_id
                    for step_id, run in runs.items()
                    if run.status is StepRunStatus.SUCCEEDED
                }
                failed_now = {
                    step_id
                    for step_id, run in runs.items()
                    if run.status
                    in (
                        StepRunStatus.FAILED,
                        StepRunStatus.BLOCKED,
                        StepRunStatus.CANCELLED,
                        StepRunStatus.SKIPPED,
                    )
                }
                independent_ready = [
                    step_id
                    for step_id in graph.ready(
                        completed=tuple(completed_now), failed=tuple(failed_now)
                    )
                    if runs[step_id].status
                    in (StepRunStatus.PENDING, StepRunStatus.RETRY_SCHEDULED)
                ]
                waiting_now = any(
                    run.status is StepRunStatus.WAITING_APPROVAL for run in runs.values()
                )
                if not independent_ready and not waiting_now:
                    replacement = replan_callback(plan)
                    if replacement is not None:
                        plan = replacement
                        graph = PlanGraph(plan.steps)
                        self._ensure_step_runs(plan)
                        now = self._clock.now()
                        previous = plan
                        plan = replace(plan, status=PlanStatus.EXECUTING, updated_at=now)
                        if not self._store.save(
                            plan,
                            expected_revision=previous.revision,
                            expected_updated_at=previous.updated_at,
                        ):
                            raise ConflictError(
                                f"plan {plan.id} changed concurrently",
                                details={"plan_id": plan.id},
                            )
                        budget = budget_from_record(
                            plan.budget,
                            ledger=self._budget_ledger,
                            plan_id=plan.id,
                            revision=plan.revision,
                        )
                        self._emit(EventType.PLAN_STARTED, plan, trace_id=trace_id)
        if rounds >= _MAX_EXECUTION_ROUNDS:
            raise ConflictError("plan scheduler exceeded its execution bound")

        runs = {run.step_id: run for run in self._store.list_step_runs(plan.id, plan.revision)}
        review = None
        if plan.goal_spec.get("review_policy") is not None and all(
            run.status in _TERMINAL_RUN for run in runs.values()
        ):
            # Original tasks are already checkpointed.  The adapter preloads their
            # outcomes into the supervisor and executes only generated review work.
            from .dag_review import DagReviewCoordinator

            review = DagReviewCoordinator(self).run(
                plan,
                runs,
                budget=budget,
                trace_id=trace_id,
                actor=actor,
            )
            if review is not None and not review.waiting and review.decision is None:
                raise ConflictError(
                    "review lifecycle finished without a decision",
                    details={"plan_id": plan.id, "mission_id": review.mission_id},
                )
        if review is not None and review.error is not None and not review.waiting:
            final_status = PlanStatus.FAILED
        elif any(run.status is StepRunStatus.WAITING_APPROVAL for run in runs.values()) or (
            review is not None and review.waiting
        ):
            final_status = PlanStatus.WAITING_APPROVAL
        elif all(
            run.status in (StepRunStatus.SUCCEEDED, StepRunStatus.SKIPPED) for run in runs.values()
        ):
            final_status = PlanStatus.COMPLETED
        else:
            final_status = PlanStatus.FAILED
        return self._finish(
            plan,
            runs,
            final_status,
            budget=budget,
            reports=reports,
            tool_executions=tool_executions,
            trace_id=trace_id,
            review=review,
        )

    # -- step execution --------------------------------------------------------

    def _run_step_guarded(
        self,
        plan: PlanRecord,
        graph: PlanGraph,
        run: PlanStepRun,
        *,
        agent: Any,
        session: Any,
        budget: PlanBudget,
        trace_id: str | None,
        actor: str,
        decision_state: _DecisionAgentState | None = None,
    ) -> _StepOutcome:
        step = next((item for item in plan.steps if item.id == run.step_id), None)
        if step is None:
            return _StepOutcome(
                run.step_id,
                replace(
                    run,
                    status=StepRunStatus.FAILED,
                    error={"code": "step_missing", "message": "step is not in the plan"},
                    updated_at=self._clock.now(),
                ),
            )
        self._emit(
            EventType.PLAN_STEP_STARTED,
            plan,
            trace_id=trace_id,
            extra={"step_id": step.id, "task_id": run.task_id, "attempt": run.attempts + 1},
        )
        try:
            if run.task_id is not None:
                return self._resume_step(
                    plan, step, run, budget=budget, trace_id=trace_id, actor=actor
                )
            return self._start_step(
                plan,
                step,
                run,
                agent=agent,
                session=session,
                budget=budget,
                trace_id=trace_id,
                actor=actor,
                decision_state=decision_state,
            )
        except BudgetExceededError as exc:
            failed = replace(
                run,
                status=StepRunStatus.FAILED,
                error={"code": "budget_exhausted", "message": exc.message, "details": exc.details},
                ended_at=self._clock.now(),
                updated_at=self._clock.now(),
            )
            self._persist_run(failed)
            return _StepOutcome(step.id, failed)
        except _PreflightError as exc:
            failed = replace(
                run,
                status=StepRunStatus.FAILED,
                error={"code": exc.code, "message": str(exc), "details": exc.details},
                ended_at=self._clock.now(),
                updated_at=self._clock.now(),
            )
            self._persist_run(failed)
            return _StepOutcome(step.id, failed)
        except AgentCoreError as exc:
            failed = replace(
                run,
                status=StepRunStatus.FAILED,
                error={"code": exc.code, "message": exc.message, "details": exc.details},
                ended_at=self._clock.now(),
                updated_at=self._clock.now(),
            )
            self._persist_run(failed)
            return _StepOutcome(step.id, failed)
        except Exception as exc:  # defensive: never leave a row RUNNING
            self._log.error(
                "planning.step_unexpected_error",
                plan_id=plan.id,
                step_id=step.id,
                error_type=type(exc).__name__,
            )
            failed = replace(
                run,
                status=StepRunStatus.FAILED,
                error={"code": "planning_runtime_error", "message": str(exc) or type(exc).__name__},
                ended_at=self._clock.now(),
                updated_at=self._clock.now(),
            )
            self._persist_run(failed)
            return _StepOutcome(step.id, failed)

    def _start_step(
        self,
        plan: PlanRecord,
        step: PlanStep,
        run: PlanStepRun,
        *,
        agent: Any,
        session: Any,
        budget: PlanBudget,
        trace_id: str | None,
        actor: str,
        decision_state: _DecisionAgentState | None = None,
    ) -> _StepOutcome:
        if step.capability:
            return self._start_delegated(
                plan,
                step,
                run,
                budget=budget,
                trace_id=trace_id,
                actor=actor,
                decision_state=decision_state,
            )
        target = agent
        target_session = session
        if step.agent_id and step.agent_id != agent.id:
            target = self._agents.get(step.agent_id)
            target_session = self._sessions.create(
                agent_id=target.id,
                title=f"plan {plan.id} step {step.id}",
                metadata={"plan_id": plan.id, "step_id": step.id, "delegated": True},
                trace_id=trace_id,
            )
        return self._execute_on_agent(
            plan,
            step,
            run,
            agent=target,
            session=target_session,
            budget=budget,
            trace_id=trace_id,
            actor=actor,
        )

    def _start_delegated(
        self,
        plan: PlanRecord,
        step: PlanStep,
        run: PlanStepRun,
        *,
        budget: PlanBudget,
        trace_id: str | None,
        actor: str,
        decision_state: _DecisionAgentState | None = None,
    ) -> _StepOutcome:
        supervisor = self._supervisor
        if supervisor is None:
            raise _PreflightError(
                "multi-agent supervisor is not configured", code="delegation_unavailable"
            )
        supervisor.sync_workers(self._agents)
        captured: dict[str, _StepOutcome] = {}

        def _worker(profile: Any, step_id: str, payload: Any) -> str:
            try:
                outcome = self._execute_on_agent(
                    plan,
                    step,
                    run,
                    agent=self._agents.get(profile.agent_id),
                    session=self._sessions.create(
                        agent_id=profile.agent_id,
                        title=f"plan {plan.id} step {step.id}",
                        metadata={
                            "plan_id": plan.id,
                            "step_id": step.id,
                            "supervisor_id": supervisor.supervisor_id,
                        },
                        trace_id=trace_id,
                    ),
                    budget=budget,
                    trace_id=trace_id,
                    actor=actor,
                )
            except _PreflightError as exc:
                if exc.retryable:
                    # Nothing was materialised: failover to another worker is safe.
                    raise PreExecutionError(str(exc)) from exc
                captured["outcome"] = _StepOutcome(
                    step.id,
                    replace(
                        run,
                        status=StepRunStatus.FAILED,
                        error={"code": exc.code, "message": str(exc), "details": exc.details},
                        updated_at=self._clock.now(),
                    ),
                )
                raise TerminalDelegationError(str(exc)) from exc
            except Exception as exc:
                # A task may already have been created/executed: never trigger
                # failover here, because that could repeat an external effect.
                captured["outcome"] = _StepOutcome(
                    step.id,
                    replace(
                        run,
                        status=StepRunStatus.FAILED,
                        error={"code": "delegation_failed", "message": str(exc)},
                        updated_at=self._clock.now(),
                    ),
                )
                raise TerminalDelegationError(str(exc)) from exc
            captured["outcome"] = outcome
            if outcome.run.status is StepRunStatus.WAITING_APPROVAL:
                # Approval is a suspended state, not a failed delegation.
                return json.dumps({"ok": True, "status": "waiting_approval"})
            if outcome.run.status is not StepRunStatus.SUCCEEDED:
                # The worker executed the step.  Stop failover: re-running it
                # on another agent could repeat an external side effect.
                raise TerminalDelegationError(
                    f"delegated step ended with status {outcome.run.status.value}"
                )
            return json.dumps({"ok": True})

        deadline_seconds: float | None = None
        if plan.deadline_at is not None:
            remaining = (plan.deadline_at - self._clock.now()).total_seconds()
            if remaining <= 0:
                raise BudgetExceededError(
                    "plan deadline exceeded",
                    details={"reason": "plan_deadline", "plan_id": plan.id},
                )
            deadline_seconds = min(remaining, supervisor.limits.max_deadline_seconds)
        report = supervisor.coordinate(
            [
                DelegatedStep(
                    step_id=step.id,
                    required_capability=step.capability or "",
                    payload={},
                    required_tool=step.tool,
                    idempotent=step.idempotent,
                )
            ],
            _worker,
            depth=1,
            deadline_seconds=deadline_seconds,
            trace_id=trace_id,
            _decision_agent_state=decision_state,
        )
        if "outcome" in captured:
            outcome = captured["outcome"]
            if outcome.run.status is StepRunStatus.PENDING:
                # Worker never persisted a task; keep state coherent.
                outcome = _StepOutcome(
                    step.id,
                    replace(
                        outcome.run,
                        status=StepRunStatus.FAILED,
                        error={"code": "delegation_failed", "message": "worker did not execute"},
                        updated_at=self._clock.now(),
                    ),
                )
            if outcome.run.status is not StepRunStatus.SUCCEEDED:
                self._persist_run(outcome.run)
            return outcome
        failure = report.results.get(step.id)
        message = failure.error if failure is not None else "no worker available"
        # An expired or cancelled worker may still be running: the outcome is unknown,
        # so the step must not be treated as a clean failure eligible for re-run.
        code = "delegation_failed"
        if failure is not None and failure.side_effects_possible:
            code = "unknown_outcome"
        failed = replace(
            run,
            status=StepRunStatus.FAILED,
            error={"code": code, "message": message},
            ended_at=self._clock.now(),
            updated_at=self._clock.now(),
        )
        self._persist_run(failed)
        return _StepOutcome(step.id, failed)

    def _materialize_task(
        self,
        plan: PlanRecord,
        step: PlanStep,
        *,
        agent: Any,
        session: Any,
        task_input: dict[str, Any],
        timeout_seconds: float | None,
        trace_id: str | None,
    ) -> Any:
        """Create or rediscover the deterministic task for this step.

        The task id is derived from the immutable (plan, revision, step)
        identity.  ``TaskService.create`` is itself idempotent for the same
        request, and reusing an existing row closes the crash window between
        creating a task and persisting its id on ``plan_steps``.
        """
        task_id = step_task_id(plan, step)
        try:
            existing = self._tasks.get(task_id)
        except NotFoundError:
            existing = None
        if existing is None:
            return self._tasks.create(
                agent_id=agent.id,
                session_id=session.id,
                title=f"plan {plan.id} r{plan.revision} {step.id}: {step.tool}"[:200],
                input=task_input,
                metadata={
                    "plan_id": plan.id,
                    "plan_revision": plan.revision,
                    "plan_step_id": step.id,
                    "goal": plan.goal[:2000],
                },
                trace_id=trace_id,
                timeout_seconds=timeout_seconds,
                max_attempts=self._limits.max_step_attempts,
                task_id=task_id,
            )
        metadata = existing.metadata if isinstance(existing.metadata, dict) else {}
        if (
            existing.agent_id != agent.id
            or metadata.get("plan_id") != plan.id
            or metadata.get("plan_revision") != plan.revision
            or metadata.get("plan_step_id") != step.id
        ):
            raise _PreflightError(
                "deterministic plan-step task id is already owned by another task",
                code="task_identity_conflict",
                details={"task_id": task_id, "plan_id": plan.id, "step_id": step.id},
            )
        return existing

    def _execute_on_agent(
        self,
        plan: PlanRecord,
        step: PlanStep,
        run: PlanStepRun,
        *,
        agent: Any,
        session: Any,
        budget: PlanBudget,
        trace_id: str | None,
        actor: str,
        persist_run: bool = True,
    ) -> _StepOutcome:
        if session.agent_id != agent.id:
            raise _PreflightError("session does not belong to the target agent")
        outputs = self._dependency_outputs(plan, step)
        try:
            arguments = resolve_arguments(step.arguments, outputs)
        except UnresolvedReferenceError as exc:
            raise _PreflightError(
                exc.message,
                code=exc.code,
                details=exc.details,
            ) from exc
        # Verify this step's contract against the target agent.  Dependencies
        # are already satisfied by the scheduler, so the check is scoped to a
        # dependency-free copy with resolved arguments.
        verification = self._current_verifier().verify(
            (replace(step, depends_on=(), arguments=arguments),), agent=agent
        )
        if not verification.ok:
            raise _PreflightError(
                "step does not pass verification for its target agent",
                code="step_invalid",
                retryable=True,
                details={"issues": [issue.to_dict() for issue in verification.issues]},
            )
        if plan.deadline_at is not None and self._clock.now() >= plan.deadline_at:
            raise BudgetExceededError(
                "plan deadline exceeded",
                details={"reason": "plan_deadline", "plan_id": plan.id},
            )
        task_input = {
            "steps": [replace(step, arguments=arguments).to_task_dict(include_dependencies=False)]
        }
        timeout_seconds: float | None = None
        if plan.deadline_at is not None:
            remaining = (plan.deadline_at - self._clock.now()).total_seconds()
            if remaining <= 0:
                raise BudgetExceededError(
                    "plan deadline exceeded",
                    details={"reason": "plan_deadline", "plan_id": plan.id},
                )
            timeout_seconds = max(1.0, min(3600.0, remaining))
        with budget.hold(f"{step.id}"):
            budget.check()
            now = self._clock.now()
            task = self._materialize_task(
                plan,
                step,
                agent=agent,
                session=session,
                task_input=task_input,
                timeout_seconds=timeout_seconds,
                trace_id=trace_id,
            )
            if task.status is TaskStatus.CREATED:
                task = self._tasks.enqueue(task.id, trace_id=trace_id)
            if task.status is TaskStatus.RUNNING:
                # Leave a linked RUNNING row for the explicit recovery path;
                # executing it here would duplicate the owner's work.
                linked = replace(
                    run,
                    status=StepRunStatus.RUNNING,
                    task_id=task.id,
                    agent_id=agent.id,
                    attempts=task.attempt,
                    started_at=run.started_at or now,
                    updated_at=now,
                )
                if persist_run:
                    self._store.update_step_run(linked, expected_status=run.status.value)
                return _StepOutcome(step.id, linked)
            if task.status in (
                TaskStatus.SUCCEEDED,
                TaskStatus.FAILED,
                TaskStatus.TIMED_OUT,
                TaskStatus.CANCELLED,
                TaskStatus.WAITING_APPROVAL,
                TaskStatus.RETRY_SCHEDULED,
            ):
                synced = self._sync_from_task(
                    replace(
                        run,
                        task_id=task.id,
                        agent_id=agent.id,
                        updated_at=now,
                    ),
                    task,
                    step=step,
                )
                if task.status is TaskStatus.WAITING_APPROVAL:
                    approval = self._approvals.pending_for_task(task.id)
                    synced = replace(
                        synced,
                        approval_id=approval.id if approval is not None else run.approval_id,
                    )
                if persist_run:
                    self._persist_run(synced)
                return _StepOutcome(step.id, synced)
            started = replace(
                run,
                status=StepRunStatus.RUNNING,
                task_id=task.id,
                agent_id=agent.id,
                approval_id=None,
                attempts=task.attempt,
                started_at=now,
                updated_at=now,
                error=None,
            )
            if persist_run:
                self._store.update_step_run(started, expected_status=run.status.value)
            outcome = self._execute_task(
                plan,
                step,
                started,
                trace_id=trace_id,
                actor=actor,
                persist_run=persist_run,
            )
            if persist_run:
                self._persist_run(outcome.run)
            return outcome

    def _resume_step(
        self,
        plan: PlanRecord,
        step: PlanStep,
        run: PlanStepRun,
        *,
        budget: PlanBudget,
        trace_id: str | None,
        actor: str,
        persist_run: bool = True,
    ) -> _StepOutcome:
        if run.task_id is None:
            raise _PreflightError("step is missing its task linkage")
        task = self._tasks.get(run.task_id)
        if task.status is TaskStatus.SUCCEEDED or task.status in (
            TaskStatus.FAILED,
            TaskStatus.TIMED_OUT,
            TaskStatus.CANCELLED,
        ):
            synced = self._sync_from_task(run, task, step=step)
        else:
            with budget.hold(f"{step.id}:resume"):
                return self._execute_task(
                    plan,
                    step,
                    run,
                    trace_id=trace_id,
                    actor=actor,
                    persist_run=persist_run,
                )
        if synced.status is not run.status and persist_run:
            self._persist_run(synced)
        return _StepOutcome(step.id, synced)

    def _execute_task(
        self,
        plan: PlanRecord,
        step: PlanStep,
        run: PlanStepRun,
        *,
        trace_id: str | None,
        actor: str,
        persist_run: bool = True,
    ) -> _StepOutcome:
        if run.task_id is None:
            raise _PreflightError("step is missing its task linkage")
        task_id = run.task_id
        tool_executions: list[dict[str, Any]] = []
        last_report: ExecutionReport | None = None
        retry_releases = 0
        # Capacity waits must not consume the retry budget: a busy agent is a
        # scheduling condition, not a failed attempt.  A wall-clock bound keeps
        # a permanently saturated agent from hanging the request forever.
        capacity_deadline = time.monotonic() + _MAX_CAPACITY_WAIT_SECONDS
        while True:
            task = self._tasks.get(task_id)
            if task.status is TaskStatus.RUNNING:
                # Another executor owns it, or it is an orphan.  Recovery is
                # the caller's job; do not double-execute.
                raise _PreflightError(
                    "task is already running",
                    code="task_running",
                    details={"task_id": task_id},
                )
            if task.status is TaskStatus.CREATED:
                task = self._tasks.enqueue(task.id, trace_id=trace_id)
            if task.status is TaskStatus.RETRY_SCHEDULED:
                if retry_releases >= self._limits.max_step_attempts:
                    failed = replace(
                        run,
                        status=StepRunStatus.FAILED,
                        error={
                            "code": "retry_limit",
                            "message": "step exceeded its retry bound",
                            "task_id": task_id,
                        },
                        ended_at=self._clock.now(),
                        updated_at=self._clock.now(),
                    )
                    if persist_run:
                        self._persist_run(failed)
                    return _StepOutcome(step.id, failed, last_report, tool_executions)
                retry_releases += 1
                self._tasks.retry(task_id, actor=actor, trace_id=trace_id)
                task = self._tasks.get(task_id)
            elif task.status not in (TaskStatus.QUEUED, TaskStatus.WAITING_APPROVAL):
                if task.status is TaskStatus.SUCCEEDED or task.status in (
                    TaskStatus.FAILED,
                    TaskStatus.TIMED_OUT,
                    TaskStatus.CANCELLED,
                ):
                    synced = self._sync_from_task(run, task, step=step)
                    return _StepOutcome(step.id, synced, last_report, tool_executions)
            try:
                capacity = self._tasks.wait_for_agent_capacity(
                    task.agent_id,
                    timeout_seconds=0.25,
                    cancellation_event=None,
                )
                if not capacity:
                    if plan.deadline_at is not None and self._clock.now() >= plan.deadline_at:
                        raise BudgetExceededError(
                            "plan deadline exceeded while waiting for agent capacity",
                            details={"reason": "plan_deadline", "plan_id": plan.id},
                        )
                    if time.monotonic() >= capacity_deadline:
                        raise _PreflightError(
                            "timed out waiting for agent capacity",
                            code="agent_capacity_timeout",
                            details={"task_id": task_id, "agent_id": task.agent_id},
                        )
                    continue
                last_report = self._runtime.execute(task_id, trace_id=trace_id)
            except AgentBusyError:
                if plan.deadline_at is not None and self._clock.now() >= plan.deadline_at:
                    raise BudgetExceededError(
                        "plan deadline exceeded while waiting for agent capacity",
                        details={"reason": "plan_deadline", "plan_id": plan.id},
                    ) from None
                if time.monotonic() >= capacity_deadline:
                    raise _PreflightError(
                        "timed out waiting for agent capacity",
                        code="agent_capacity_timeout",
                        details={"task_id": task_id, "agent_id": task.agent_id},
                    ) from None
                continue
            except AgentCoreError as exc:
                task = self._tasks.get(task_id)
                if task.status is TaskStatus.RUNNING:
                    raise _PreflightError(exc.message, code=exc.code, details=exc.details) from exc
                if task.status in (
                    TaskStatus.FAILED,
                    TaskStatus.TIMED_OUT,
                    TaskStatus.CANCELLED,
                ):
                    synced = self._sync_from_task(run, task, step=step)
                    return _StepOutcome(step.id, synced, last_report, tool_executions)
                raise
            if last_report is not None:
                tool_executions.extend(last_report.tool_executions)
                task = last_report.task
            else:  # pragma: no cover - runtime always returns a report
                task = self._tasks.get(task_id)
            if task.status is TaskStatus.SUCCEEDED:
                synced = self._sync_from_task(run, task, step=step)
                return _StepOutcome(step.id, synced, last_report, tool_executions)
            if task.status is TaskStatus.WAITING_APPROVAL:
                approval = self._approvals.pending_for_task(task.id)
                synced = replace(
                    run,
                    status=StepRunStatus.WAITING_APPROVAL,
                    approval_id=approval.id if approval is not None else run.approval_id,
                    attempts=task.attempt,
                    updated_at=self._clock.now(),
                )
                return _StepOutcome(step.id, synced, last_report, tool_executions)
            if task.status is TaskStatus.RETRY_SCHEDULED:
                synced = replace(
                    run,
                    status=StepRunStatus.RETRY_SCHEDULED,
                    attempts=task.attempt,
                    error=dict(task.error) if task.error else None,
                    updated_at=self._clock.now(),
                )
                if persist_run:
                    self._persist_run(synced)
                run = synced
                continue
            if task.status in (TaskStatus.FAILED, TaskStatus.TIMED_OUT, TaskStatus.CANCELLED):
                synced = self._sync_from_task(run, task, step=step)
                return _StepOutcome(step.id, synced, last_report, tool_executions)
        raise AssertionError("unreachable")

    # -- helpers ---------------------------------------------------------------

    def _persist_run(self, run: PlanStepRun) -> None:
        """CAS a run using the status currently persisted for it.

        Terminal states are authoritative: a late worker result must not
        overwrite a concurrent operator cancellation (or another terminal
        outcome) that won the race.
        """
        current = self._store.get_step_run(run.plan_id, run.step_id, run.revision)
        if (
            current is not None
            and current.status in _TERMINAL_RUN
            and current.status is not run.status
        ):
            return
        self._store.update_step_run(
            run, expected_status=current.status.value if current is not None else None
        )

    def _dependency_outputs(self, plan: PlanRecord, step: PlanStep) -> dict[str, Any]:
        runs = {run.step_id: run for run in self._store.list_step_runs(plan.id, plan.revision)}
        outputs: dict[str, Any] = {}
        for dependency in step.depends_on:
            run = runs.get(dependency)
            if run is None or run.status is not StepRunStatus.SUCCEEDED:
                raise _PreflightError(
                    f"dependency {dependency!r} has no successful output",
                    code="dependency_unavailable",
                    details={"dependency": dependency},
                )
            outputs[dependency] = run.output
        return outputs

    def _sync_from_task(
        self, run: PlanStepRun, task: Any, step: PlanStep | None = None
    ) -> PlanStepRun:
        now = self._clock.now()
        if step is None:
            plan = self._store.get(run.plan_id)
            if plan is not None:
                step = next((item for item in plan.steps if item.id == run.step_id), None)
        if task.status is TaskStatus.SUCCEEDED:
            output: Any = None
            result = task.result if isinstance(task.result, dict) else {}
            outputs = result.get("outputs")
            if isinstance(outputs, list) and outputs:
                output = outputs[0]
            # Reconciliation must not trust a status alone.  A durable output that
            # violates the original gate is a deterministic failure, even if a crash
            # or an external writer left the canonical task marked SUCCEEDED.
            if step is not None:
                violation = evaluate_expectations(step.expect, output)
                if violation is not None:
                    return replace(
                        run,
                        status=StepRunStatus.FAILED,
                        output=output,
                        error=violation.to_error(),
                        attempts=task.attempt,
                        ended_at=now,
                        updated_at=now,
                    )
            return replace(
                run,
                status=StepRunStatus.SUCCEEDED,
                output=output,
                error=None,
                attempts=task.attempt,
                ended_at=now,
                updated_at=now,
            )
        if task.status is TaskStatus.WAITING_APPROVAL:
            return replace(
                run,
                status=StepRunStatus.WAITING_APPROVAL,
                attempts=task.attempt,
                updated_at=now,
            )
        if task.status is TaskStatus.RETRY_SCHEDULED:
            return replace(
                run,
                status=StepRunStatus.RETRY_SCHEDULED,
                error=dict(task.error) if task.error else None,
                attempts=task.attempt,
                updated_at=now,
            )
        if task.status is TaskStatus.CANCELLED:
            status = StepRunStatus.CANCELLED
        else:
            status = StepRunStatus.FAILED
        return replace(
            run,
            status=status,
            error=dict(task.error) if task.error else {"code": task.status.value},
            attempts=task.attempt,
            ended_at=now,
            updated_at=now,
        )

    def _revision_task_ids(self, plan: PlanRecord) -> tuple[str, ...]:
        """Canonical task ids that belong to this plan revision.

        Preserved successful steps carry their previous revision's task id
        into the new ``plan_steps`` rows.  Those invocations are already part
        of ``revision_base_usage`` and must not be added a second time.
        Deterministic ids also cover a task created just before a crash, when
        its linkage row may not exist yet.
        """
        candidates = {step_task_id(plan, step) for step in plan.steps}
        candidates.update(
            run.task_id
            for run in self._store.list_step_runs(plan.id, plan.revision)
            if run.task_id is not None
        )
        task_ids: set[str] = set()
        for task_id in candidates:
            try:
                task = self._tasks.get(task_id)
            except NotFoundError:
                continue
            metadata = task.metadata if isinstance(task.metadata, dict) else {}
            if (
                metadata.get("plan_id") == plan.id
                and metadata.get("plan_revision") == plan.revision
            ):
                task_ids.add(task.id)
        # Generated review/revision tasks carry the same durable plan metadata but do
        # not have original plan_steps rows. Include them in the plan's usage snapshot;
        # otherwise their provider spend would be invisible to the budget guard.
        for task in self._tasks.list():
            metadata = task.metadata if isinstance(task.metadata, dict) else {}
            if (
                metadata.get("plan_id") == plan.id
                and metadata.get("plan_revision") == plan.revision
            ):
                task_ids.add(task.id)
        return tuple(sorted(task_ids))

    def _current_revision_usage(self, plan: PlanRecord) -> BudgetUsage:
        if self._model_invocations is None:
            return BudgetUsage()
        invocations: list[Any] = []
        for task_id in self._revision_task_ids(plan):
            invocations.extend(self._model_invocations.list(task_id=task_id))
        return usage_from_invocations(invocations)

    def _refresh_budget_usage(self, plan: PlanRecord, budget: PlanBudget) -> None:
        if self._model_invocations is None:
            return
        invocations: list[Any] = []
        for task_id in self._revision_task_ids(plan):
            invocations.extend(self._model_invocations.list(task_id=task_id))
        budget.sync(usage_from_invocations(invocations))

    def _update_plan_budget(self, plan: PlanRecord, budget: PlanBudget) -> PlanRecord:
        data = dict(plan.budget)
        data["usage"] = budget.usage.to_dict()
        updated = replace(plan, budget=data, updated_at=self._clock.now())
        if self._store.save(
            updated, expected_revision=plan.revision, expected_updated_at=plan.updated_at
        ):
            return updated
        return plan

    def _finish(
        self,
        plan: PlanRecord,
        runs: dict[str, PlanStepRun],
        status: PlanStatus,
        *,
        budget: PlanBudget,
        reports: list[ExecutionReport],
        tool_executions: list[dict[str, Any]],
        trace_id: str | None,
        review: Any = None,
    ) -> tuple[PlanRecord, ExecutionReport | None]:
        self._refresh_budget_usage(plan, budget)
        plan = self._update_plan_budget(plan, budget)
        now = self._clock.now()
        evaluation = evaluate_plan(
            plan,
            list(runs.values()),
            evaluated_at=now,
            criteria=plan.goal_spec.get("success_criteria_checks"),
        )
        failure_error: dict[str, Any] | None = (
            review.error if review is not None and review.error is not None else None
        )
        decision = (
            review.decision
            if review is not None
            else self._plan_decision(plan, runs, status, trace_id=trace_id)
        )
        if status is PlanStatus.COMPLETED:
            overrun = budget.exceeded()
            if overrun is not None:
                status = PlanStatus.FAILED
                failure_error = {
                    "code": "budget_exhausted",
                    "message": overrun.message,
                    "details": overrun.details,
                }
            elif not evaluation.passed:
                status = PlanStatus.FAILED
                failure_error = {
                    "code": "success_criteria_failed",
                    "message": evaluation.summary,
                    "failed_checks": [
                        check.to_dict() for check in evaluation.checks if not check.passed
                    ],
                }
            elif decision is not None and not decision.accepted:
                # A plan with a decision policy completes only on an accepted decision.
                status = PlanStatus.FAILED
                failure_error = {
                    "code": "decision_not_accepted",
                    "message": "; ".join(decision.reasons) or decision.verdict.value,
                    "verdict": decision.verdict.value,
                }
        result_payload: dict[str, Any] | None = None
        if status is PlanStatus.COMPLETED:
            result_payload = {"evaluation": evaluation.to_dict()}
        if decision is not None:
            result_payload = {**(result_payload or {}), "decision": decision.to_dict()}
        if review is not None:
            result_payload = {
                **(result_payload or {}),
                "review_mission_id": review.mission_id,
                "review_waiting": review.waiting,
                "resolution": review.resolution,
            }
            review_payload = decision.review if decision is not None else None
            result_payload["review_status"] = (
                review_payload.get("status") if isinstance(review_payload, dict) else None
            )
        pending_approval_id = None
        if status is PlanStatus.WAITING_APPROVAL:
            if review is not None and review.pending_approval_id is not None:
                pending_approval_id = review.pending_approval_id
            else:
                pending_approval_id = next(
                    (
                        run.approval_id
                        for run in runs.values()
                        if run.status is StepRunStatus.WAITING_APPROVAL and run.approval_id
                    ),
                    None,
                )
        updated = replace(
            plan,
            status=status,
            evaluation=evaluation.to_dict(),
            updated_at=now,
            error=(
                None
                if status is PlanStatus.COMPLETED
                else failure_error or self._plan_error(runs, status)
            ),
            result=result_payload,
            pending_approval_id=pending_approval_id,
        )
        if not self._store.save(
            updated, expected_revision=plan.revision, expected_updated_at=plan.updated_at
        ):
            stored = self._store.get(plan.id)
            if stored is not None:
                updated = replace(updated, updated_at=stored.updated_at)
                if not self._store.save(
                    updated,
                    expected_revision=stored.revision,
                    expected_updated_at=stored.updated_at,
                ):
                    raise ConflictError(
                        f"plan {plan.id} changed concurrently", details={"plan_id": plan.id}
                    )
        event_type = {
            PlanStatus.COMPLETED: EventType.PLAN_COMPLETED,
            PlanStatus.FAILED: EventType.PLAN_FAILED,
            PlanStatus.WAITING_APPROVAL: EventType.PLAN_WAITING_APPROVAL,
            PlanStatus.CANCELLED: EventType.PLAN_CANCELLED,
        }.get(status, EventType.PLAN_FAILED)
        self._emit(
            event_type,
            updated,
            trace_id=trace_id,
            extra={
                "evaluation_passed": evaluation.passed,
                "score": round(evaluation.score, 4),
                "steps_succeeded": sum(
                    1 for run in runs.values() if run.status is StepRunStatus.SUCCEEDED
                ),
                "steps_failed": sum(
                    1 for run in runs.values() if run.status is StepRunStatus.FAILED
                ),
            },
        )
        self._emit(
            EventType.PLAN_EVALUATED,
            updated,
            trace_id=trace_id,
            extra={"passed": evaluation.passed, "score": round(evaluation.score, 4)},
        )
        representative = reports[-1] if reports else None
        if representative is None:
            task_id = next((run.task_id for run in runs.values() if run.task_id), None)
            if task_id is not None:
                representative = ExecutionReport(
                    task=self._tasks.get(task_id),
                    completed=status is PlanStatus.COMPLETED,
                    tool_executions=tool_executions,
                    pending_approval_id=updated.pending_approval_id,
                )
        else:
            representative = replace(
                representative,
                completed=status is PlanStatus.COMPLETED,
                tool_executions=tool_executions or representative.tool_executions,
                pending_approval_id=updated.pending_approval_id,
            )
        return updated, representative

    def _plan_decision(
        self,
        plan: PlanRecord,
        runs: dict[str, PlanStepRun],
        status: PlanStatus,
        *,
        trace_id: str | None,
    ) -> DecisionRecord | None:
        """Evidence and consensus over the plan's delegated steps, when the plan asks for it.

        It uses the same ``evaluate_decision`` as the supervisor path, over the step
        outputs stored in ``plan_steps``. It runs only once the plan is final (completed
        or failed), so a parked plan is never decided early. It is recomputed on every
        finish, so a restart reproduces the same record from durable state.
        """
        raw = plan.goal_spec.get("decision_policy")
        if not raw or status not in (PlanStatus.COMPLETED, PlanStatus.FAILED):
            return None
        policy = DecisionPolicy.from_dict(raw)
        specialists = [step for step in plan.steps if step.capability or step.agent_id is not None]
        if not specialists:
            return None
        outcomes: list[SpecialistOutcome] = []
        for step in specialists:
            run = runs.get(step.id)
            agent = (run.agent_id if run is not None and run.agent_id else None) or (
                f"unassigned:{step.id}"
            )
            expertise = self._supervisor._expertise(agent) if self._supervisor else 1.0
            if run is None or run.status not in _TERMINAL_RUN:
                outcomes.append(
                    SpecialistOutcome(
                        step_id=step.id,
                        agent_id=agent,
                        expertise=expertise,
                        missing_reason="not_completed",
                    )
                )
                continue
            if run.status is StepRunStatus.SUCCEEDED:
                report = parse_report(run.output)
                outcomes.append(
                    SpecialistOutcome(
                        step_id=step.id,
                        agent_id=agent,
                        expertise=expertise,
                        report=report,
                        missing_reason=None if report is not None else "no_report",
                    )
                )
                continue
            code = (run.error or {}).get("code") if run.error else None
            outcomes.append(
                SpecialistOutcome(
                    step_id=step.id,
                    agent_id=agent,
                    expertise=expertise,
                    missing_reason=str(code or run.status.value),
                )
            )
        decision = evaluate_decision(outcomes, policy)
        return replace(
            decision,
            decision_id=f"dec_{plan.id}_r{plan.revision}",
            trace_id=trace_id,
        )

    @staticmethod
    def _plan_error(runs: dict[str, PlanStepRun], status: PlanStatus) -> dict[str, Any] | None:
        if status is PlanStatus.WAITING_APPROVAL:
            return None
        failed = [run for run in runs.values() if run.status is StepRunStatus.FAILED]
        if not failed:
            return {"code": "plan_incomplete", "message": "plan did not complete all steps"}
        first = failed[0]
        return {
            "code": (first.error or {}).get("code", "step_failed"),
            "message": (first.error or {}).get("message", "one or more steps failed"),
            "failed_steps": [run.step_id for run in failed],
        }


__all__ = ["DagPlanExecutor", "step_task_id"]
