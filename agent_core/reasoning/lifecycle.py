"""Complete iterative, stateful, evidence-based reasoning lifecycle engine."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from agent_core.errors import BudgetExceededError, ConflictError, ValidationError
from agent_core.events.bus import EventBus
from agent_core.events.contracts import Event, EventType
from agent_core.reasoning._validators import SecretRedactor
from agent_core.reasoning.completion import CompletionEvaluator
from agent_core.reasoning.lifecycle_models import (
    ClarificationCategory,
    ClarificationRequest,
    CompletionVerdict,
    EvidenceItem,
    ReasoningAction,
    ReasoningOutcome,
    ReasoningPlan,
    ReasoningSession,
    ReasoningState,
    ToolCallProposal,
    redact_value,
)
from agent_core.reasoning.session_store import SqliteReasoningSessionStore
from agent_core.reasoning.tool_feedback import ToolFeedbackExecutor

if TYPE_CHECKING:
    from agent_core.memory.service import MemoryService
    from agent_core.providers.intelligence import BudgetLedger

logger = logging.getLogger(__name__)


@runtime_checkable
class ReasoningDecisionModel(Protocol):
    """Provider-independent interface supplying structured plans and next-step decisions."""

    def build_plan(self, session: ReasoningSession) -> ReasoningPlan | None:
        """Create an initial structured plan for the session (or None for direct step selection)."""
        ...

    def decide_next(self, session: ReasoningSession) -> ReasoningAction:
        """Inspect session state, results, and evidence; choose the next action."""
        ...


class ReasoningLifecycleEngine:
    """Drives a stateful iterative reasoning loop persisted via SqliteReasoningSessionStore.

    All tool executions route through ``ToolFeedbackExecutor`` (wrapping the canonical
    ``ToolRegistry`` with schema, permission, fail-closed approval, budget, idempotency,
    timeout, truncation, and duplicate controls). Completion is always verified by
    ``CompletionEvaluator`` rather than trusting a model-generated success message.
    """

    def __init__(
        self,
        store: SqliteReasoningSessionStore,
        tool_executor: ToolFeedbackExecutor,
        *,
        completion_evaluator: CompletionEvaluator | None = None,
        events: EventBus | None = None,
        budget_ledger: BudgetLedger | None = None,
        memory_service: MemoryService | None = None,
        clock: Callable[[], float] = time.time,
        default_max_iterations: int = 8,
        max_plan_revisions: int = 3,
    ) -> None:
        self._store = store
        self._tools = tool_executor
        self._evaluator = (
            completion_evaluator if completion_evaluator is not None else CompletionEvaluator()
        )
        self._events = events
        self._budget = budget_ledger
        self._memory = memory_service
        self._clock = clock
        self._default_max_iterations = max(1, default_max_iterations)
        self._max_plan_revisions = max(0, max_plan_revisions)

    def _emit(
        self,
        event_type: str,
        session: ReasoningSession,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        """Emit a canonical EventBus event without letting publish errors corrupt state."""
        if self._events is None:
            return
        safe_payload = redact_value(
            {
                "session_id": session.session_id,
                "task_id": session.task_id,
                "agent_id": session.agent_id,
                "state": session.state.value,
                "iteration": session.iteration,
                **(dict(payload) if payload else {}),
            },
            max_str_len=2048,
        )
        try:
            self._events.emit(
                Event(
                    event_type=event_type,
                    aggregate_type="reasoning_session",
                    aggregate_id=session.session_id,
                    payload=safe_payload,
                    trace_id=session.task_id,
                )
            )
        except Exception as exc:
            logger.warning(
                "reasoning.event_emit_failed",
                extra={
                    "session_id": session.session_id,
                    "event_type": event_type,
                    "error_type": type(exc).__name__,
                },
            )

    def _budget_snapshot(self, session: ReasoningSession) -> dict[str, Any]:
        if self._budget is None:
            return dict(session.budget_state)
        try:
            scopes = (f"agent:{session.agent_id}", f"task:{session.task_id or session.session_id}")
            return dict(self._budget.report(scopes))
        except Exception:
            return dict(session.budget_state)

    def _retrieve_memory(self, session: ReasoningSession) -> tuple[dict[str, Any], tuple[str, ...]]:
        if self._memory is None:
            return dict(session.context), session.memory_refs
        try:
            from agent_core.memory.permissions import MemoryActor, MemoryScope

            mem_sid = session.conversation_session_id or session.session_id
            actor = MemoryActor(agent_id=session.agent_id, session_id=mem_sid)
            agent_hits = self._memory.search(
                actor=actor,
                query=session.objective[:256],
                owner_agent_id=session.agent_id,
                scopes=(MemoryScope.AGENT,),
                limit=5,
            )
            session_hits = self._memory.search(
                actor=actor,
                query=session.objective[:256],
                owner_agent_id=session.agent_id,
                session_id=mem_sid,
                scopes=(MemoryScope.SESSION,),
                limit=5,
            )
            seen_ids: set[str] = set()
            hits = []
            for scored in (*session_hits, *agent_hits):
                if scored.record.id not in seen_ids:
                    seen_ids.add(scored.record.id)
                    hits.append(scored)
            if not hits:
                return dict(session.context), session.memory_refs
            ctx = dict(session.context)
            refs = list(session.memory_refs)
            summaries: list[str] = []
            for scored in hits:
                rec = scored.record
                if rec.id not in refs:
                    refs.append(rec.id)
                summaries.append(SecretRedactor.redact(str(rec.content)[:512]))
            ctx["retrieved_memory"] = summaries
            return ctx, tuple(refs)
        except Exception as exc:
            logger.warning(
                "reasoning.memory_retrieve_failed",
                extra={"session_id": session.session_id, "error_type": type(exc).__name__},
            )
            return dict(session.context), session.memory_refs

    def _store_verified_memory(self, session: ReasoningSession) -> tuple[str, ...]:
        if self._memory is None or session.outcome != ReasoningOutcome.COMPLETED:
            return session.memory_refs
        if not session.final_response:
            return session.memory_refs
        try:
            from agent_core.memory.permissions import MemoryActor, MemoryScope

            mem_sid = session.conversation_session_id or session.session_id
            actor = MemoryActor(agent_id=session.agent_id, session_id=mem_sid)
            res = self._memory.remember(
                agent_id=session.agent_id,
                content=SecretRedactor.redact(session.final_response[:2048]),
                actor=actor,
                kind="verified_outcome",
                scope=MemoryScope.SESSION,
                session_id=mem_sid,
                key=f"reasoning_outcome:{session.session_id}",
                source="reasoning_lifecycle",
                confidence=(
                    session.completion_verdict.confidence
                    if session.completion_verdict is not None
                    else 0.8
                ),
                on_conflict="keep_existing",
                trace_id=session.task_id,
            )
            rec = getattr(res, "record", None)
            if rec is not None and rec.id not in session.memory_refs:
                return (*session.memory_refs, rec.id)
        except Exception as exc:
            if type(exc).__name__ == "ConflictError":
                return session.memory_refs
            logger.warning(
                "reasoning.memory_store_failed",
                extra={"session_id": session.session_id, "error_type": type(exc).__name__},
            )
        return session.memory_refs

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
    ) -> ReasoningSession:
        """Create and persist a new reasoning session."""
        if not isinstance(request, str) or not request.strip():
            raise ValidationError("request must be a non-empty string")
        now = float(self._clock())
        effective_deadline = deadline_at
        if effective_deadline is None and deadline_seconds is not None:
            if deadline_seconds <= 0:
                raise ValidationError("deadline_seconds must be positive")
            effective_deadline = now + float(deadline_seconds)

        session = ReasoningSession(
            session_id=session_id or f"rsn_{uuid.uuid4().hex[:12]}",
            task_id=task_id or f"tsk_{uuid.uuid4().hex[:12]}",
            agent_id=agent_id,
            conversation_session_id=conversation_session_id,
            original_request=request.strip(),
            objective=(objective.strip() if objective and objective.strip() else request.strip()),
            constraints=tuple(str(c) for c in constraints if str(c).strip()),
            context=redact_value(dict(context or {})),
            state=ReasoningState.CREATED,
            max_iterations=max(1, max_iterations or self._default_max_iterations),
            max_tool_calls=max_tool_calls,
            deadline_at=effective_deadline,
            created_at=now,
            updated_at=now,
            metadata=redact_value(dict(metadata or {})),
        )
        return self._store.create(session)

    def run(
        self,
        session_id: str,
        model: ReasoningDecisionModel,
        *,
        cancellation_event: threading.Event | None = None,
    ) -> ReasoningSession:
        """Run or continue an iterative reasoning session until pause or terminal outcome."""
        session = self._store.get(session_id)
        if session.is_terminal:
            return session
        if session.state in (
            ReasoningState.AWAITING_CLARIFICATION,
            ReasoningState.AWAITING_APPROVAL,
        ):
            return session

        attempt_id = f"att_{uuid.uuid4().hex[:12]}"
        if session.cancel_requested or (cancellation_event and cancellation_event.is_set()):
            return self._finalize_cancelled(session, reason="cancelled before start")

        session = self._store.save(
            replace(session, active_attempt_id=attempt_id),
            expected_revision=session.revision,
        )

        seen_fingerprints: set[str] = set()
        for item in session.completed_actions:
            if ":" in item:
                _, maybe_fp = item.rsplit(":", 1)
                if len(maybe_fp) == 24:
                    seen_fingerprints.add(maybe_fp)

        # Phase: ANALYZING -> PLANNING (only on fresh session)
        if session.state == ReasoningState.CREATED:
            ctx, mem_refs = self._retrieve_memory(session)
            session = self._save(
                session.transition(
                    ReasoningState.ANALYZING,
                    context=ctx,
                    memory_refs=mem_refs,
                    budget_state=self._budget_snapshot(session),
                ),
                attempt_id=attempt_id,
            )
            self._emit(EventType.REASONING_STARTED, session, {"objective": session.objective[:256]})
            if self._is_cancelled(session.session_id, cancellation_event):
                return self._finalize_cancelled(session, attempt_id=attempt_id)
            if self._is_past_deadline(session):
                return self._finalize_deadline(session, attempt_id=attempt_id)

            try:
                plan = model.build_plan(session)
            except BudgetExceededError as exc:
                self._emit(EventType.REASONING_BUDGET_EXCEEDED, session, {"error": str(exc)})
                return self._finalize_error(
                    session, f"budget_exceeded: {exc}", attempt_id=attempt_id
                )
            except Exception as exc:
                return self._finalize_error(
                    session,
                    f"planning_error: {SecretRedactor.redact(str(exc) or type(exc).__name__)}",
                    attempt_id=attempt_id,
                )

            if plan is not None:
                try:
                    plan.validate()
                except Exception as exc:
                    return self._finalize_error(
                        session,
                        f"invalid_plan: {SecretRedactor.redact(str(exc))}",
                        attempt_id=attempt_id,
                    )
                session = self._save(
                    session.transition(
                        ReasoningState.PLANNING,
                        plan=plan,
                        plan_history=(*session.plan_history, plan),
                        budget_state=self._budget_snapshot(session),
                    ),
                    attempt_id=attempt_id,
                )
                self._emit(
                    EventType.REASONING_PLAN_CREATED,
                    session,
                    {"plan_id": plan.plan_id, "step_count": len(plan.steps)},
                )
            else:
                session = self._save(
                    session.transition(
                        ReasoningState.PLANNING,
                        budget_state=self._budget_snapshot(session),
                    ),
                    attempt_id=attempt_id,
                )

        # Main iterative reasoning loop
        revisions_used = max(0, len(session.plan_history) - 1)
        while True:
            if self._is_cancelled(session.session_id, cancellation_event):
                return self._finalize_cancelled(session, attempt_id=attempt_id)
            if self._is_past_deadline(session):
                return self._finalize_deadline(session, attempt_id=attempt_id)

            if session.iteration >= session.max_iterations:
                self._emit(
                    EventType.REASONING_BUDGET_EXCEEDED,
                    session,
                    {"reason": f"max_iterations ({session.max_iterations}) reached"},
                )
                return self._finalize_with_verdict(
                    session,
                    proposed_response=session.final_response,
                    proposed_confidence=0.4,
                    extra_reason=f"max_iterations ({session.max_iterations}) reached",
                    attempt_id=attempt_id,
                )

            iter_started = float(self._clock())
            session = self._save(
                session.transition(
                    ReasoningState.SELECTING_ACTION,
                    iteration=session.iteration + 1,
                ),
                attempt_id=attempt_id,
            )
            self._emit(EventType.REASONING_ITERATION_STARTED, session)

            try:
                action = model.decide_next(session)
            except BudgetExceededError as exc:
                self._emit(EventType.REASONING_BUDGET_EXCEEDED, session, {"error": str(exc)})
                return self._finalize_error(
                    session, f"budget_exceeded: {exc}", attempt_id=attempt_id
                )
            except Exception as exc:
                return self._finalize_error(
                    session,
                    f"model_error: {SecretRedactor.redact(str(exc) or type(exc).__name__)}",
                    attempt_id=attempt_id,
                )

            if not isinstance(action, ReasoningAction):
                return self._finalize_error(
                    session,
                    "invalid_model_output: expected ReasoningAction",
                    attempt_id=attempt_id,
                )

            iter_record = {
                "iteration": session.iteration,
                "action_kind": action.kind,
                "confidence": action.confidence,
                "started_at": iter_started,
                "finished_at": float(self._clock()),
            }
            session = self._save(
                replace(
                    session,
                    iteration_history=(*session.iteration_history, iter_record),
                    budget_state=self._budget_snapshot(session),
                ),
                attempt_id=attempt_id,
            )
            self._emit(
                EventType.REASONING_DECISION_CREATED,
                session,
                {"action_kind": action.kind, "confidence": action.confidence},
            )

            if self._is_cancelled(session.session_id, cancellation_event):
                return self._finalize_cancelled(
                    session,
                    reason="cancelled after model decision",
                    attempt_id=attempt_id,
                )
            if self._is_past_deadline(session):
                return self._finalize_deadline(session, attempt_id=attempt_id)

            kind = action.kind
            if kind == "tool_call":
                if action.tool_call is None or not isinstance(action.tool_call, ToolCallProposal):
                    return self._finalize_error(
                        session,
                        "invalid_model_output: tool_call action missing ToolCallProposal",
                        attempt_id=attempt_id,
                    )
                if (
                    session.max_tool_calls is not None
                    and len(session.tool_results) >= session.max_tool_calls
                ):
                    self._emit(
                        EventType.REASONING_BUDGET_EXCEEDED,
                        session,
                        {"reason": f"max_tool_calls ({session.max_tool_calls}) reached"},
                    )
                    return self._finalize_with_verdict(
                        session,
                        proposed_response=session.final_response,
                        proposed_confidence=0.4,
                        extra_reason=f"max_tool_calls ({session.max_tool_calls}) reached",
                        attempt_id=attempt_id,
                    )
                session = self._handle_tool_call(
                    session,
                    action.tool_call,
                    seen_fingerprints=seen_fingerprints,
                    attempt_id=attempt_id,
                    cancellation_event=cancellation_event,
                )
                self._emit(
                    EventType.REASONING_ITERATION_COMPLETED,
                    session,
                    {"action_kind": "tool_call"},
                )
                if session.is_terminal or session.state == ReasoningState.AWAITING_APPROVAL:
                    return session
                continue

            if kind == "replan":
                if action.plan_revision is None:
                    session = self._save(
                        session.transition(
                            ReasoningState.REPLANNING,
                            errors=(*session.errors, "replan_missing_plan"),
                        ),
                        attempt_id=attempt_id,
                    )
                    continue
                if revisions_used >= self._max_plan_revisions:
                    return self._finalize_with_verdict(
                        session,
                        proposed_response=session.final_response,
                        proposed_confidence=0.35,
                        extra_reason=f"max_plan_revisions ({self._max_plan_revisions}) exceeded",
                        attempt_id=attempt_id,
                    )
                try:
                    action.plan_revision.validate()
                except Exception as exc:
                    session = self._save(
                        session.transition(
                            ReasoningState.REPLANNING,
                            errors=(*session.errors, f"invalid_replan: {exc}"),
                        ),
                        attempt_id=attempt_id,
                    )
                    continue
                revisions_used += 1
                revised_plan = replace(
                    action.plan_revision,
                    revision=revisions_used + 1,
                    objective=session.objective,
                    constraints=session.constraints or action.plan_revision.constraints,
                )
                session = self._save(
                    session.transition(
                        ReasoningState.REPLANNING,
                        plan=revised_plan,
                        plan_history=(*session.plan_history, revised_plan),
                        recovery_notes=(
                            *session.recovery_notes,
                            action.rationale or f"plan revised to v{revised_plan.revision}",
                        ),
                    ),
                    attempt_id=attempt_id,
                )
                self._emit(
                    EventType.REASONING_PLAN_REVISED,
                    session,
                    {"plan_id": revised_plan.plan_id, "revision": revised_plan.revision},
                )
                self._emit(
                    EventType.REASONING_ITERATION_COMPLETED,
                    session,
                    {"action_kind": "replan"},
                )
                continue

            if kind == "clarify":
                clarification = action.clarification
                if clarification is None:
                    clarification = ClarificationRequest(
                        id=f"clr_{uuid.uuid4().hex[:12]}",
                        category=ClarificationCategory.MISSING_INFO,
                        question="Additional information is required to continue.",
                        context_summary=session.objective,
                    )
                session = self._save(
                    session.transition(
                        ReasoningState.AWAITING_CLARIFICATION,
                        outcome=ReasoningOutcome.AWAITING_CLARIFICATION,
                        clarification=clarification,
                        clarification_history=(*session.clarification_history, clarification),
                        active_attempt_id=None,
                    ),
                    attempt_id=attempt_id,
                )
                self._emit(
                    EventType.REASONING_CLARIFICATION_REQUESTED,
                    session,
                    {
                        "clarification_id": clarification.id,
                        "category": clarification.category.value,
                    },
                )
                return session

            if kind == "respond":
                final = self._finalize_with_verdict(
                    session,
                    proposed_response=action.response,
                    proposed_confidence=action.confidence,
                    assumptions=action.assumptions,
                    constraints_checked=action.constraints_checked,
                    attempt_id=attempt_id,
                )
                self._emit(
                    EventType.REASONING_ITERATION_COMPLETED,
                    final,
                    {"action_kind": "respond"},
                )
                return final

            if kind == "block":
                verdict = CompletionVerdict(
                    outcome=ReasoningOutcome.BLOCKED,
                    objective_achieved=False,
                    confidence=0.0,
                    required_actions_met=False,
                    tool_evidence_present=any(tr.ok for tr in session.tool_results),
                    constraints_satisfied=False,
                    rationale=action.rationale
                    or action.error
                    or "Blocked by missing prerequisite or policy",
                )
                blocked = self._save(
                    session.transition(
                        ReasoningState.BLOCKED,
                        outcome=ReasoningOutcome.BLOCKED,
                        final_response=action.response,
                        completion_verdict=verdict,
                        errors=session.errors + ((action.error,) if action.error else ()),
                        active_attempt_id=None,
                    ),
                    attempt_id=attempt_id,
                )
                self._emit(EventType.REASONING_FAILED, blocked, {"outcome": "blocked"})
                return blocked

            if kind == "fail":
                return self._finalize_error(
                    session,
                    action.error or action.rationale or "model declared failure",
                    attempt_id=attempt_id,
                )

            return self._finalize_error(
                session,
                f"invalid_model_output: unknown action kind {kind!r}",
                attempt_id=attempt_id,
            )

    def resume(
        self,
        session_id: str,
        *,
        answer: str,
        model: ReasoningDecisionModel,
        cancellation_event: threading.Event | None = None,
    ) -> ReasoningSession:
        """Resume a paused clarification session without restarting completed work."""
        session = self._store.get(session_id)
        if session.state != ReasoningState.AWAITING_CLARIFICATION:
            raise ValidationError(
                f"Cannot resume session {session_id!r} in state {session.state.value!r}; "
                "expected 'awaiting_clarification'"
            )
        if not isinstance(answer, str) or not answer.strip():
            raise ValidationError("clarification answer must be a non-empty string")

        now = float(self._clock())
        clean_answer = SecretRedactor.redact(answer.strip())
        answered_clr = (
            replace(session.clarification, answer=clean_answer, answered_at=now)
            if session.clarification is not None
            else None
        )
        new_evidence = EvidenceItem(
            evidence_id=f"ev_{uuid.uuid4().hex[:12]}",
            source="user_clarification",
            kind="user_input",
            summary=clean_answer[:1024],
            verified=True,
            timestamp=now,
        )
        updated_history = list(session.clarification_history)
        if answered_clr is not None and updated_history:
            updated_history[-1] = answered_clr

        updated_context = dict(session.context)
        updated_context["last_clarification_answer"] = clean_answer
        resumed = session.transition(
            ReasoningState.ANALYZING,
            outcome=None,
            clarification=None,
            clarification_history=tuple(updated_history),
            context=updated_context,
            evidence=(*session.evidence, new_evidence),
            recovery_notes=(*session.recovery_notes, "resumed after user clarification"),
        )
        saved = self._store.save(resumed, expected_revision=session.revision)
        self._emit(EventType.REASONING_RESUMED, saved, {"reason": "clarification_answered"})
        return self.run(session_id, model, cancellation_event=cancellation_event)

    def resume_after_approval(
        self,
        session_id: str,
        *,
        model: ReasoningDecisionModel,
        approval_id: str | None = None,
        cancellation_event: threading.Event | None = None,
    ) -> ReasoningSession:
        """Resume a session paused in ``awaiting_approval`` without restarting completed work."""
        session = self._store.get(session_id)
        if session.state != ReasoningState.AWAITING_APPROVAL:
            raise ValidationError(
                f"Cannot resume approval for session {session_id!r} in state "
                f"{session.state.value!r}; "
                "expected 'awaiting_approval'"
            )
        refs = session.approval_refs
        if approval_id and approval_id not in refs:
            refs = (*refs, approval_id)
        resumed = session.transition(
            ReasoningState.SELECTING_ACTION,
            outcome=None,
            pending_approval_id=None,
            approval_refs=refs,
            recovery_notes=(*session.recovery_notes, "resumed after approval decision"),
        )
        saved = self._store.save(resumed, expected_revision=session.revision)
        self._emit(EventType.REASONING_RESUMED, saved, {"reason": "approval_decided"})
        return self.run(session_id, model, cancellation_event=cancellation_event)

    def recover(
        self,
        session_id: str,
        model: ReasoningDecisionModel,
        *,
        cancellation_event: threading.Event | None = None,
    ) -> ReasoningSession:
        """Recover an interrupted non-terminal session from persisted state."""
        session = self._store.get(session_id)
        if session.is_terminal or session.state in (
            ReasoningState.AWAITING_CLARIFICATION,
            ReasoningState.AWAITING_APPROVAL,
        ):
            return session
        self._emit(EventType.REASONING_RECOVERY_STARTED, session)
        recovered = replace(
            session,
            active_attempt_id=None,
            recovery_notes=(*session.recovery_notes, "recovered from persisted state"),
        )
        saved = self._store.save(recovered, expected_revision=session.revision)
        self._emit(EventType.REASONING_RECOVERY_COMPLETED, saved)
        return self.run(session_id, model, cancellation_event=cancellation_event)

    def cancel(self, session_id: str, *, reason: str = "cancelled by caller") -> ReasoningSession:
        saved = self._store.request_cancel(session_id, reason=reason)
        if saved.state == ReasoningState.CANCELLED:
            self._emit(EventType.REASONING_CANCELLED, saved, {"reason": reason})
        return saved

    def _handle_tool_call(
        self,
        session: ReasoningSession,
        proposal: ToolCallProposal,
        *,
        seen_fingerprints: set[str],
        attempt_id: str,
        cancellation_event: threading.Event | None,
    ) -> ReasoningSession:
        if proposal.step_id:
            self._emit(EventType.REASONING_STEP_STARTED, session, {"step_id": proposal.step_id})
        if session.plan is not None and proposal.step_id is not None:
            by_id = {s.step_id: s for s in session.plan.steps}
            target_step = by_id.get(proposal.step_id)
            if target_step is not None and target_step.dependencies:
                unmet = [
                    dep_id
                    for dep_id in target_step.dependencies
                    if dep_id not in by_id or by_id[dep_id].status != "succeeded"
                ]
                if unmet:
                    msg = (
                        f"step {proposal.step_id!r} blocked by unmet dependencies: "
                        f"{', '.join(unmet)}"
                    )
                    updated_plan: ReasoningPlan | None = session.plan.update_step(
                        proposal.step_id,
                        status="blocked",
                        error=msg,
                    )
                    self._emit(
                        EventType.REASONING_STEP_FAILED,
                        session,
                        {
                            "step_id": proposal.step_id,
                            "reason": "unmet_dependencies",
                            "unmet": unmet,
                        },
                    )
                    return self._save(
                        session.transition(
                            ReasoningState.EXECUTING,
                            pending_tool_calls=(proposal,),
                        ).transition(
                            ReasoningState.EVALUATING,
                            pending_tool_calls=(),
                            plan=updated_plan,
                            errors=(*session.errors, f"{proposal.step_id}:blocked_dependency"),
                        ),
                        attempt_id=attempt_id,
                    )
        self._emit(
            EventType.REASONING_TOOL_REQUESTED,
            session,
            {"tool_name": proposal.tool_name, "call_id": proposal.call_id},
        )
        session = self._save(
            session.transition(
                ReasoningState.EXECUTING,
                pending_tool_calls=(proposal,),
            ),
            attempt_id=attempt_id,
        )

        remaining: float | None = None
        if session.deadline_at is not None:
            remaining = session.deadline_at - float(self._clock())
            if remaining <= 0:
                return self._finalize_deadline(session, attempt_id=attempt_id)

        result, evidence = self._tools.execute_proposal(
            proposal,
            task_id=session.task_id,
            agent_id=session.agent_id,
            session_id=session.session_id,
            seen_fingerprints=seen_fingerprints,
            timeout_seconds=remaining,
        )

        if result.status == "approval_required":
            self._emit(
                EventType.REASONING_TOOL_REJECTED,
                session,
                {"tool_name": proposal.tool_name, "reason": result.error_message},
            )
            updated_context = dict(session.context)
            updated_context["last_tool_result"] = result.to_dict()
            paused = self._save(
                session.transition(
                    ReasoningState.AWAITING_APPROVAL,
                    outcome=ReasoningOutcome.AWAITING_APPROVAL,
                    pending_tool_calls=(proposal,),
                    tool_results=(*session.tool_results, result),
                    evidence=(*session.evidence, evidence),
                    errors=(
                        *session.errors,
                        f"{proposal.tool_name}:{result.error_code or 'approval_required'}",
                    ),
                    context=updated_context,
                    budget_state=self._budget_snapshot(session),
                    active_attempt_id=None,
                ),
                attempt_id=attempt_id,
            )
            return paused
        elif result.ok:
            self._emit(
                EventType.REASONING_TOOL_COMPLETED,
                session,
                {"tool_name": proposal.tool_name, "call_id": proposal.call_id, "ok": True},
            )
        else:
            self._emit(
                EventType.REASONING_TOOL_COMPLETED,
                session,
                {
                    "tool_name": proposal.tool_name,
                    "call_id": proposal.call_id,
                    "ok": False,
                    "status": result.status,
                },
            )

        if self._is_cancelled(session.session_id, cancellation_event):
            return self._finalize_cancelled(
                session,
                reason=f"cancelled while executing tool {proposal.tool_name}",
                attempt_id=attempt_id,
            )

        completed_actions = session.completed_actions
        if result.ok:
            completed_actions = (
                *completed_actions,
                f"{proposal.tool_name}:{proposal.fingerprint()}",
            )

        retry_history = session.retry_history
        if result.attempts > 1:
            retry_history = (
                *retry_history,
                {
                    "tool_name": proposal.tool_name,
                    "call_id": proposal.call_id,
                    "attempts": result.attempts,
                    "ok": result.ok,
                },
            )

        updated_plan = session.plan
        if (
            updated_plan is not None
            and proposal.step_id is not None
            and any(s.step_id == proposal.step_id for s in updated_plan.steps)
        ):
            target_step = next(s for s in updated_plan.steps if s.step_id == proposal.step_id)
            updated_plan = updated_plan.update_step(
                proposal.step_id,
                status="succeeded" if result.ok else "failed",
                attempts=target_step.attempts + max(1, result.attempts),
                result_summary=(
                    str(result.output)[:1024]
                    if result.ok and result.output is not None
                    else target_step.result_summary
                ),
                evidence_refs=(*target_step.evidence_refs, evidence.evidence_id),
                error=None if result.ok else (result.error_message or result.error_code),
            )
            self._emit(
                EventType.REASONING_STEP_COMPLETED
                if result.ok
                else EventType.REASONING_STEP_FAILED,
                session,
                {"step_id": proposal.step_id, "ok": result.ok},
            )

        updated_errors = session.errors
        if result.ok and proposal.step_id is not None:
            resolved_tag = f"{proposal.step_id}:blocked_dependency"
            if resolved_tag in updated_errors:
                updated_errors = tuple(e for e in updated_errors if e != resolved_tag)
        elif not result.ok and result.status != "duplicate":
            updated_errors = (
                *updated_errors,
                f"{proposal.tool_name}:{result.error_code or result.status}",
            )

        updated_context = dict(session.context)
        updated_context["last_tool_result"] = result.to_dict()

        return self._save(
            session.transition(
                ReasoningState.EVALUATING,
                pending_tool_calls=(),
                tool_results=(*session.tool_results, result),
                evidence=(*session.evidence, evidence),
                completed_actions=completed_actions,
                retry_history=retry_history,
                plan=updated_plan,
                errors=updated_errors,
                context=updated_context,
                budget_state=self._budget_snapshot(session),
            ),
            attempt_id=attempt_id,
        )

    def _finalize_with_verdict(
        self,
        session: ReasoningSession,
        *,
        proposed_response: str | None,
        proposed_confidence: float = 0.8,
        assumptions: tuple[str, ...] = (),
        constraints_checked: tuple[str, ...] = (),
        extra_reason: str | None = None,
        attempt_id: str,
    ) -> ReasoningSession:
        session = self._save(
            session.transition(ReasoningState.EVALUATING),
            attempt_id=attempt_id,
        )
        verdict = self._evaluator.evaluate(
            session,
            proposed_response=proposed_response,
            proposed_confidence=proposed_confidence,
            assumptions=assumptions,
            constraints_checked=constraints_checked,
        )
        if extra_reason:
            verdict = replace(
                verdict,
                rationale=f"{extra_reason}; {verdict.rationale}",
                uncertainty_reasons=(*verdict.uncertainty_reasons, extra_reason),
            )

        outcome = verdict.outcome
        state_map = {
            ReasoningOutcome.COMPLETED: ReasoningState.COMPLETED,
            ReasoningOutcome.PARTIALLY_COMPLETED: ReasoningState.PARTIALLY_COMPLETED,
            ReasoningOutcome.BLOCKED: ReasoningState.BLOCKED,
            ReasoningOutcome.FAILED: ReasoningState.FAILED,
            ReasoningOutcome.CANCELLED: ReasoningState.CANCELLED,
            ReasoningOutcome.AWAITING_CLARIFICATION: ReasoningState.AWAITING_CLARIFICATION,
            ReasoningOutcome.AWAITING_APPROVAL: ReasoningState.AWAITING_APPROVAL,
        }
        target_state = state_map[outcome]
        final = self._save(
            session.transition(
                target_state,
                outcome=outcome,
                final_response=proposed_response,
                completion_verdict=verdict,
                active_attempt_id=None,
                budget_state=self._budget_snapshot(session),
            ),
            attempt_id=attempt_id,
        )
        if outcome == ReasoningOutcome.COMPLETED:
            mem_refs = self._store_verified_memory(final)
            if mem_refs != final.memory_refs:
                final = self._store.save(
                    replace(final, memory_refs=mem_refs), expected_revision=final.revision
                )
            self._emit(EventType.REASONING_COMPLETED, final, {"outcome": outcome.value})
        else:
            self._emit(EventType.REASONING_FAILED, final, {"outcome": outcome.value})
        return final

    def _finalize_cancelled(
        self,
        session: ReasoningSession,
        *,
        reason: str = "cancelled",
        attempt_id: str | None = None,
    ) -> ReasoningSession:
        latest = self._store.get(session.session_id)
        if latest.is_terminal:
            return latest
        verdict = CompletionVerdict(
            outcome=ReasoningOutcome.CANCELLED,
            objective_achieved=False,
            confidence=0.0,
            required_actions_met=False,
            tool_evidence_present=any(tr.ok for tr in latest.tool_results),
            constraints_satisfied=False,
            rationale=reason,
        )
        updated = latest.transition(
            ReasoningState.CANCELLED,
            outcome=ReasoningOutcome.CANCELLED,
            cancel_requested=True,
            completion_verdict=verdict,
            recovery_notes=(*latest.recovery_notes, reason),
            active_attempt_id=None,
        )
        saved = self._store.save(
            updated,
            expected_revision=latest.revision,
            fenced_attempt_id=attempt_id,
        )
        self._emit(EventType.REASONING_CANCELLED, saved, {"reason": reason})
        return saved

    def _finalize_deadline(
        self,
        session: ReasoningSession,
        *,
        attempt_id: str,
    ) -> ReasoningSession:
        outcome = (
            ReasoningOutcome.PARTIALLY_COMPLETED
            if session.completed_actions
            else ReasoningOutcome.FAILED
        )
        target_state = (
            ReasoningState.PARTIALLY_COMPLETED
            if session.completed_actions
            else ReasoningState.FAILED
        )
        verdict = CompletionVerdict(
            outcome=outcome,
            objective_achieved=False,
            confidence=0.0,
            required_actions_met=False,
            tool_evidence_present=any(tr.ok for tr in session.tool_results),
            constraints_satisfied=False,
            unresolved_errors=("deadline_exceeded",),
            rationale="Reasoning session deadline exceeded.",
        )
        saved = self._save(
            session.transition(
                target_state,
                outcome=outcome,
                completion_verdict=verdict,
                errors=(*session.errors, "deadline_exceeded"),
                active_attempt_id=None,
            ),
            attempt_id=attempt_id,
        )
        self._emit(
            EventType.REASONING_FAILED,
            saved,
            {"outcome": outcome.value, "reason": "deadline_exceeded"},
        )
        return saved

    def _finalize_error(
        self,
        session: ReasoningSession,
        error: str,
        *,
        attempt_id: str,
    ) -> ReasoningSession:
        clean_err = SecretRedactor.redact(error)
        outcome = (
            ReasoningOutcome.PARTIALLY_COMPLETED
            if session.completed_actions
            else ReasoningOutcome.FAILED
        )
        target_state = (
            ReasoningState.PARTIALLY_COMPLETED
            if session.completed_actions
            else ReasoningState.FAILED
        )
        verdict = CompletionVerdict(
            outcome=outcome,
            objective_achieved=False,
            confidence=0.0,
            required_actions_met=False,
            tool_evidence_present=any(tr.ok for tr in session.tool_results),
            constraints_satisfied=False,
            unresolved_errors=(clean_err,),
            rationale=clean_err,
        )
        saved = self._save(
            session.transition(
                target_state,
                outcome=outcome,
                completion_verdict=verdict,
                errors=(*session.errors, clean_err),
                active_attempt_id=None,
            ),
            attempt_id=attempt_id,
        )
        self._emit(
            EventType.REASONING_FAILED, saved, {"outcome": outcome.value, "error": clean_err[:256]}
        )
        return saved

    def _is_cancelled(self, session_id: str, cancellation_event: threading.Event | None) -> bool:
        if cancellation_event is not None and cancellation_event.is_set():
            return True
        try:
            current = self._store.get(session_id)
            return current.cancel_requested
        except Exception:
            return False

    def _is_past_deadline(self, session: ReasoningSession) -> bool:
        return session.deadline_at is not None and float(self._clock()) >= session.deadline_at

    def _save(self, session: ReasoningSession, *, attempt_id: str) -> ReasoningSession:
        try:
            return self._store.save(
                session,
                expected_revision=session.revision,
                fenced_attempt_id=attempt_id,
            )
        except ConflictError:
            raise
