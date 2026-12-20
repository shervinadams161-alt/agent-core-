"""Canonical ReasoningLifecycleService facade for API, CLI, and application callers."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from agent_core.errors import ConfigurationError, ValidationError
from agent_core.reasoning.lifecycle import ReasoningDecisionModel, ReasoningLifecycleEngine
from agent_core.reasoning.lifecycle_models import (
    CompletionVerdict,
    ReasoningOutcome,
    ReasoningSession,
    ReasoningState,
)
from agent_core.reasoning.session_store import SqliteReasoningSessionStore

if TYPE_CHECKING:
    from agent_core.persistence.repositories import SqliteUnitOfWork
    from agent_core.providers.intelligence import BudgetLedger
    from agent_core.tasks.approvals import ApprovalService


class ReasoningLifecycleService:
    """Single canonical service boundary for managing iterative reasoning sessions."""

    def __init__(
        self,
        store: SqliteReasoningSessionStore,
        engine: ReasoningLifecycleEngine,
        *,
        default_model: ReasoningDecisionModel | None = None,
        approvals: ApprovalService | None = None,
        budget_ledger: BudgetLedger | None = None,
        uow: SqliteUnitOfWork | None = None,
    ) -> None:
        self._store = store
        self._engine = engine
        self._default_model = default_model
        self._approvals = approvals
        self._budget = budget_ledger
        self._uow = uow

    def _resolve_model(self, model: ReasoningDecisionModel | None) -> ReasoningDecisionModel:
        chosen = model if model is not None else self._default_model
        if chosen is None:
            raise ConfigurationError(
                "No ReasoningDecisionModel or ModelRouter is configured for reasoning execution"
            )
        return chosen

    # ---- Session lifecycle operations ----
    def create_session(
        self,
        *,
        request: str,
        agent_id: str,
        task_id: str | None = None,
        session_id: str | None = None,
        conversation_session_id: str | None = None,
        objective: str | None = None,
        constraints: Sequence[str] = (),
        context: Mapping[str, Any] | None = None,
        max_iterations: int | None = None,
        max_tool_calls: int | None = None,
        deadline_seconds: float | None = None,
        deadline_at: float | None = None,
        metadata: Mapping[str, Any] | None = None,
        auto_start: bool = False,
        model: ReasoningDecisionModel | None = None,
        cancellation_event: threading.Event | None = None,
    ) -> ReasoningSession:
        session = self._engine.create_session(
            request=request,
            agent_id=agent_id,
            task_id=task_id,
            session_id=session_id,
            conversation_session_id=conversation_session_id,
            objective=objective,
            constraints=constraints,
            context=context,
            max_iterations=max_iterations,
            max_tool_calls=max_tool_calls,
            deadline_seconds=deadline_seconds,
            deadline_at=deadline_at,
            metadata=metadata,
        )
        if auto_start:
            return self._engine.run(
                session.session_id,
                self._resolve_model(model),
                cancellation_event=cancellation_event,
            )
        return session

    def get_session(self, session_id: str) -> ReasoningSession:
        return self._store.get(session_id)

    def list_sessions(
        self,
        *,
        agent_id: str | None = None,
        task_id: str | None = None,
        state: str | ReasoningState | None = None,
        limit: int = 100,
    ) -> list[ReasoningSession]:
        parsed_state: ReasoningState | None = None
        if isinstance(state, ReasoningState):
            parsed_state = state
        elif isinstance(state, str) and state.strip():
            try:
                parsed_state = ReasoningState(state.strip())
            except ValueError as exc:
                raise ValidationError(f"Unknown reasoning state: {state!r}") from exc
        return self._store.list_sessions(
            task_id=task_id,
            agent_id=agent_id,
            state=parsed_state,
            limit=limit,
        )

    def continue_session(
        self,
        session_id: str,
        *,
        model: ReasoningDecisionModel | None = None,
        cancellation_event: threading.Event | None = None,
    ) -> ReasoningSession:
        return self._engine.run(
            session_id,
            self._resolve_model(model),
            cancellation_event=cancellation_event,
        )

    def submit_clarification(
        self,
        session_id: str,
        *,
        answer: str,
        model: ReasoningDecisionModel | None = None,
        cancellation_event: threading.Event | None = None,
    ) -> ReasoningSession:
        return self._engine.resume(
            session_id,
            answer=answer,
            model=self._resolve_model(model),
            cancellation_event=cancellation_event,
        )

    def submit_approval_decision(
        self,
        session_id: str,
        *,
        approval_id: str,
        approve: bool,
        actor: str,
        reason: str | None = None,
        trace_id: str | None = None,
        resume: bool = False,
        model: ReasoningDecisionModel | None = None,
    ) -> dict[str, Any]:
        """Decide a canonical ApprovalService record scoped to this reasoning session."""
        if self._approvals is None:
            raise ConfigurationError("ApprovalService is not configured")
        session = self._store.get(session_id)
        approval = self._approvals.get(approval_id)
        if approval.task_id != session.task_id or approval.agent_id != session.agent_id:
            raise ValidationError(
                f"Approval {approval_id!r} does not belong to reasoning session {session_id!r}"
            )
        if session.pending_approval_id and session.pending_approval_id != approval_id:
            raise ValidationError(
                f"Approval {approval_id!r} does not match pending approval "
                f"{session.pending_approval_id!r} for reasoning session {session_id!r}"
            )
        decided = self._approvals.decide(
            approval_id,
            approve=approve,
            actor=actor,
            decision_reason=reason,
            trace_id=trace_id or session.task_id,
        )
        if not approve and session.state == ReasoningState.AWAITING_APPROVAL:
            deny_msg = f"approval_denied:{decided.id}"
            verdict = CompletionVerdict(
                outcome=ReasoningOutcome.BLOCKED,
                objective_achieved=False,
                confidence=0.0,
                required_actions_met=False,
                tool_evidence_present=any(tr.ok for tr in session.tool_results),
                constraints_satisfied=False,
                unresolved_errors=(deny_msg,),
                rationale=reason or f"Approval {decided.id} denied by {actor}",
            )
            blocked = session.transition(
                ReasoningState.BLOCKED,
                outcome=ReasoningOutcome.BLOCKED,
                pending_approval_id=None,
                approval_refs=(
                    session.approval_refs
                    if decided.id in session.approval_refs
                    else (*session.approval_refs, decided.id)
                ),
                completion_verdict=verdict,
                errors=(*session.errors, deny_msg),
                recovery_notes=(
                    *session.recovery_notes,
                    f"approval {decided.id} denied by {actor}",
                ),
                active_attempt_id=None,
            )
            session = self._store.save(blocked, expected_revision=session.revision)
            from agent_core.events.contracts import EventType

            self._engine._emit(
                EventType.REASONING_FAILED,
                session,
                {"outcome": "blocked", "reason": deny_msg},
            )
        elif resume and approve and session.state == ReasoningState.AWAITING_APPROVAL:
            session = self._engine.resume_after_approval(
                session_id,
                model=self._resolve_model(model),
                approval_id=decided.id,
            )
        return {
            "approval": {
                "id": decided.id,
                "status": decided.status.value,
                "task_id": decided.task_id,
                "agent_id": decided.agent_id,
                "tool_name": decided.tool_name,
                "decided_by": decided.decided_by,
                "decision_reason": decided.decision_reason,
            },
            "session": session.to_snapshot(),
        }

    def cancel_session(
        self, session_id: str, *, reason: str = "cancelled via service"
    ) -> ReasoningSession:
        return self._engine.cancel(session_id, reason=reason)

    def recover_session(
        self,
        session_id: str,
        *,
        model: ReasoningDecisionModel | None = None,
        cancellation_event: threading.Event | None = None,
    ) -> ReasoningSession:
        return self._engine.recover(
            session_id,
            self._resolve_model(model),
            cancellation_event=cancellation_event,
        )

    # ---- Monitoring & observability queries ----
    def get_tool_history(self, session_id: str) -> list[dict[str, Any]]:
        session = self._store.get(session_id)
        return [tr.to_dict() for tr in session.tool_results]

    def get_iteration_history(self, session_id: str) -> list[dict[str, Any]]:
        session = self._store.get(session_id)
        return [dict(item) for item in session.iteration_history]

    def get_events(
        self, session_id: str, *, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        self._store.get(session_id)  # Ensure session exists
        if self._uow is None:
            return []
        rows = self._uow.events.list(
            aggregate_id=session_id,
            aggregate_type="reasoning_session",
            limit=max(1, min(limit, 500)),
            offset=max(0, offset),
        )
        return [
            {
                "id": r.id,
                "event_type": r.event_type,
                "aggregate_type": r.aggregate_type,
                "aggregate_id": r.aggregate_id,
                "payload": dict(r.payload),
                "trace_id": r.trace_id,
                "occurred_at": r.occurred_at.isoformat()
                if hasattr(r.occurred_at, "isoformat")
                else str(r.occurred_at),
            }
            for r in rows
        ]

    def get_budget_status(self, session_id: str) -> dict[str, Any]:
        session = self._store.get(session_id)
        live: dict[str, Any] = {}
        if self._budget is not None:
            scopes = (f"agent:{session.agent_id}", f"task:{session.task_id or session.session_id}")
            live = dict(self._budget.report(scopes))
        return {
            "session_id": session.session_id,
            "iteration": session.iteration,
            "max_iterations": session.max_iterations,
            "tool_calls": len(session.tool_results),
            "max_tool_calls": session.max_tool_calls,
            "deadline_at": session.deadline_at,
            "persisted_budget_state": dict(session.budget_state),
            "live_budget_report": live,
        }

    def get_progress(self, session_id: str) -> dict[str, Any]:
        session = self._store.get(session_id)
        blocked_steps: list[dict[str, Any]] = []
        failed_steps: list[dict[str, Any]] = []
        completed_steps = 0
        total_steps = 0
        if session.plan is not None:
            total_steps = len(session.plan.steps)
            for s in session.plan.steps:
                if s.status == "succeeded":
                    completed_steps += 1
                elif s.status == "failed":
                    failed_steps.append(s.to_dict())
                elif s.status == "blocked":
                    blocked_steps.append(s.to_dict())
        return {
            "session_id": session.session_id,
            "task_id": session.task_id,
            "state": session.state.value,
            "outcome": session.outcome.value if session.outcome is not None else None,
            "iteration": session.iteration,
            "max_iterations": session.max_iterations,
            "completed_steps": completed_steps,
            "total_steps": total_steps,
            "blocked_steps": blocked_steps,
            "failed_steps": failed_steps,
            "pending_approval_id": session.pending_approval_id,
            "errors": list(session.errors),
            "cancel_requested": session.cancel_requested,
        }
