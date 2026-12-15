"""Model-generated tool-call proposals and their gated lifecycle.

A proposal is **only data** until the runtime runs it through the existing
permission and approval gate.  This service owns persistence and the atomic
status machine:

``pending`` → ``awaiting_approval`` (parked for an operator)
           → ``executed`` (permission allowed AND approval satisfied, then ran)
           → ``rejected`` (operator rejected the approval)
           → ``denied`` (permission denied / approval invalid)
           → ``cancelled`` (task ended before the proposal was evaluated)

Terminal states are immutable: transitions are compare-and-set updates and
raise :class:`ConflictError` when lost.
"""

from __future__ import annotations

from ..clock import Clock, SystemClock, format_iso
from ..errors import ConflictError, NotFoundError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType, proposal_event
from ..ids import proposal_id as new_proposal_id
from ..models import TERMINAL_PROPOSAL_STATUSES, ProposalStatus, ToolProposal
from ..persistence.repositories import UnitOfWork
from ..providers.base import ToolCallProposal

MAX_PROPOSALS_PER_TASK = 10


class ProposalService:
    def __init__(
        self,
        uow: UnitOfWork,
        *,
        events: EventBus,
        clock: Clock | None = None,
    ) -> None:
        self._uow = uow
        self._events = events
        self._clock = clock or SystemClock()

    # -- creation -----------------------------------------------------------
    def create_many(
        self,
        *,
        task_id: str,
        session_id: str,
        agent_id: str,
        model_invocation_id: str | None,
        proposals: tuple[ToolCallProposal, ...] | list[ToolCallProposal],
        trace_id: str | None = None,
    ) -> list[ToolProposal]:
        """Persist proposals for a task (one row per proposal, ordered)."""
        existing = self._uow.proposals.list(task_id=task_id)
        if existing:
            # Idempotent: proposals are created exactly once per task's model phase.
            return existing
        now = self._clock.now()
        created: list[ToolProposal] = []
        for position, proposal in enumerate(proposals):
            record = ToolProposal(
                id=new_proposal_id(),
                task_id=task_id,
                session_id=session_id,
                agent_id=agent_id,
                model_invocation_id=model_invocation_id,
                position=position,
                tool_name=proposal.tool_name,
                arguments=dict(proposal.arguments),
                status=ProposalStatus.PENDING,
                approval_id=None,
                execution_id=None,
                created_at=now,
                updated_at=now,
            )
            self._uow.proposals.add(record)
            self._events.emit(
                Event(
                    event_type=EventType.PROPOSAL_CREATED,
                    aggregate_type="task",
                    aggregate_id=task_id,
                    payload={
                        "proposal_id": record.id,
                        "tool": record.tool_name,
                        "position": position,
                    },
                    trace_id=trace_id,
                    occurred_at=now,
                )
            )
            created.append(record)
        return created

    # -- queries ------------------------------------------------------------
    def get(self, proposal_id: str) -> ToolProposal:
        proposal = self._uow.proposals.get(proposal_id)
        if proposal is None:
            raise NotFoundError(
                f"proposal not found: {proposal_id}", details={"proposal_id": proposal_id}
            )
        return proposal

    def list_for_task(self, task_id: str) -> list[ToolProposal]:
        return self._uow.proposals.list(task_id=task_id)

    def next_pending_task_id(self, task_id: str) -> ToolProposal | None:
        """Return the first non-terminal proposal for the task, if any."""
        for proposal in self.list_for_task(task_id):
            if proposal.status not in TERMINAL_PROPOSAL_STATUSES:
                return proposal
        return None

    # -- atomic transitions ---------------------------------------------------
    def transition(
        self,
        proposal_id: str,
        *,
        expected: ProposalStatus,
        target: ProposalStatus,
        approval_id: str | None = None,
        execution_id: str | None = None,
        trace_id: str | None = None,
    ) -> ToolProposal:
        now = self._clock.now()
        won = self._uow.proposals.transition_status(
            proposal_id,
            from_status=expected,
            to_status=target,
            approval_id=approval_id,
            execution_id=execution_id,
            updated_at=format_iso(now),
        )
        if not won:
            current = self._uow.proposals.get(proposal_id)
            raise ConflictError(
                f"proposal {proposal_id} changed concurrently "
                f"(expected {expected.value}, found "
                f"{current.status.value if current else 'missing'})",
                details={
                    "proposal_id": proposal_id,
                    "expected_status": expected.value,
                    "current_status": current.status.value if current else None,
                },
            )
        updated = self._uow.proposals.get(proposal_id)
        if updated is None:  # pragma: no cover - defensive
            raise NotFoundError(
                f"proposal not found: {proposal_id}", details={"proposal_id": proposal_id}
            )
        self._events.emit(
            Event(
                event_type=proposal_event(target),
                aggregate_type="task",
                aggregate_id=updated.task_id,
                payload={
                    "proposal_id": updated.id,
                    "tool": updated.tool_name,
                    "status": updated.status.value,
                    "approval_id": updated.approval_id,
                },
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return updated

    def cancel_pending_for_task(
        self, task_id: str, *, actor: str = "system", trace_id: str | None = None
    ) -> int:
        """Cancel every non-terminal proposal of a task (atomic CAS per row)."""
        now = self._clock.now()
        cancelled = 0
        for proposal in self.list_for_task(task_id):
            if proposal.status not in (ProposalStatus.PENDING, ProposalStatus.AWAITING_APPROVAL):
                continue
            if self._uow.proposals.transition_status(
                proposal.id,
                from_status=proposal.status,
                to_status=ProposalStatus.CANCELLED,
                updated_at=format_iso(now),
            ):
                cancelled += 1
                self._events.emit(
                    Event(
                        event_type=EventType.PROPOSAL_CANCELLED,
                        aggregate_type="task",
                        aggregate_id=task_id,
                        payload={
                            "proposal_id": proposal.id,
                            "tool": proposal.tool_name,
                            "status": ProposalStatus.CANCELLED.value,
                            "actor": actor,
                        },
                        trace_id=trace_id,
                        occurred_at=now,
                    )
                )
        return cancelled


__all__ = ["MAX_PROPOSALS_PER_TASK", "ProposalService"]
