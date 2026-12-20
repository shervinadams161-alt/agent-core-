"""Canonical bridge connecting durable Missions with iterative ReasoningLifecycleService.

No parallel database store, registry, or budget engine is created here. Mission linkage
metadata lives on the reasoning session's persisted ``metadata`` (under ``mission_id``),
budget attribution flows through the canonical ``BudgetLedger`` scopes, and lifecycle
events publish to the canonical ``EventBus``.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ..errors import ValidationError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..reasoning.lifecycle import ReasoningDecisionModel
from ..reasoning.lifecycle_models import ReasoningSession

if TYPE_CHECKING:
    from ..providers.intelligence import BudgetLedger
    from ..reasoning.service import ReasoningLifecycleService
    from .missions import MissionService


def _parse_mission_deadline(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, int | float):
        return float(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            from ..clock import parse_iso

            return parse_iso(raw).timestamp()
        except Exception:
            return None
    return None


class MissionReasoningCoordinator:
    """Links durable ``Mission`` records with ``ReasoningLifecycleService`` sessions."""

    def __init__(
        self,
        missions: MissionService,
        reasoning: ReasoningLifecycleService,
        *,
        budget_ledger: BudgetLedger | None = None,
        events: EventBus | None = None,
    ) -> None:
        self._missions = missions
        self._reasoning = reasoning
        self._budget = budget_ledger
        self._events = events

    def _get_mission(self, mission_id: str) -> Any:
        return self._missions.get(mission_id)

    def start_for_mission(
        self,
        mission_id: str,
        *,
        agent_id: str,
        request: str | None = None,
        constraints: Sequence[str] = (),
        context: Mapping[str, Any] | None = None,
        max_iterations: int | None = None,
        max_tool_calls: int | None = None,
        deadline_seconds: float | None = None,
        auto_start: bool = True,
        model: ReasoningDecisionModel | None = None,
        cancellation_event: threading.Event | None = None,
    ) -> ReasoningSession:
        """Create (and optionally run) a reasoning session bound to ``mission_id``."""
        mission = self._get_mission(mission_id)
        mget = (
            mission.get if isinstance(mission, dict) else (lambda k, d=None: getattr(mission, k, d))
        )
        objective = mget("goal") or mget("title") or mission_id
        req_text = (request or str(objective)).strip()
        if not req_text:
            raise ValidationError("mission reasoning request must be non-empty")

        meta: dict[str, Any] = {
            "mission_id": mission_id,
            "mission_trace_id": mget("trace_id"),
        }
        supervisor_id = mget("supervisor_id")
        if supervisor_id:
            meta["supervisor_id"] = str(supervisor_id)

        session = self._reasoning.create_session(
            request=req_text,
            agent_id=agent_id,
            objective=str(objective),
            constraints=tuple(constraints),
            context=dict(context or {}),
            max_iterations=max_iterations,
            max_tool_calls=max_tool_calls,
            deadline_seconds=deadline_seconds,
            deadline_at=(
                None
                if deadline_seconds is not None
                else _parse_mission_deadline(mget("deadline_at"))
            ),
            metadata=meta,
            auto_start=auto_start,
            model=model,
            cancellation_event=cancellation_event,
        )
        self._emit(
            EventType.REASONING_STARTED,
            mission_id=mission_id,
            trace_id=mget("trace_id"),
            payload={
                "mission_id": mission_id,
                "reasoning_session_id": session.session_id,
                "agent_id": agent_id,
                "state": session.state.value,
            },
        )
        return session

    def sessions_for_mission(self, mission_id: str, *, limit: int = 100) -> list[ReasoningSession]:
        """List all persisted reasoning sessions linked to ``mission_id``."""
        self._get_mission(mission_id)
        all_sessions = self._reasoning.list_sessions(limit=max(1, min(limit, 500)))
        return [s for s in all_sessions if s.metadata.get("mission_id") == mission_id]

    def cancel_for_mission(
        self, mission_id: str, *, reason: str = "mission cancelled"
    ) -> list[ReasoningSession]:
        """Propagate cancellation to every non-terminal reasoning session for ``mission_id``."""
        cancelled: list[ReasoningSession] = []
        for s in self.sessions_for_mission(mission_id):
            if not s.is_terminal:
                cancelled.append(self._reasoning.cancel_session(s.session_id, reason=reason))
        return cancelled

    def mission_budget_report(self, mission_id: str) -> dict[str, Any]:
        """Return canonical ``BudgetLedger`` attribution for ``mission:<mission_id>``."""
        self._get_mission(mission_id)
        if self._budget is None:
            return {"mission_id": mission_id, "available": False, "report": {}}
        return {
            "mission_id": mission_id,
            "available": True,
            "report": dict(self._budget.report((f"mission:{mission_id}",))),
        }

    def status_for_mission(self, mission_id: str) -> dict[str, Any]:
        """Return a combined mission + linked reasoning sessions status view."""
        mission = self._get_mission(mission_id)
        mget = (
            mission.get if isinstance(mission, dict) else (lambda k, d=None: getattr(mission, k, d))
        )
        raw_status = mget("status")
        status_value = getattr(raw_status, "value", raw_status)
        sessions = self.sessions_for_mission(mission_id)
        return {
            "mission_id": mission_id,
            "mission_status": str(status_value) if status_value is not None else "unknown",
            "trace_id": mget("trace_id"),
            "reasoning_sessions": [
                {
                    "session_id": s.session_id,
                    "agent_id": s.agent_id,
                    "state": s.state.value,
                    "outcome": s.outcome.value if s.outcome is not None else None,
                    "iteration": s.iteration,
                    "pending_approval_id": s.pending_approval_id,
                }
                for s in sessions
            ],
            "budget": self.mission_budget_report(mission_id),
        }

    def _emit(
        self,
        event_type: str,
        *,
        mission_id: str,
        trace_id: str | None,
        payload: dict[str, Any],
    ) -> None:
        if self._events is None:
            return
        with contextlib.suppress(Exception):
            self._events.emit(
                Event(
                    event_type=event_type,
                    aggregate_type="mission",
                    aggregate_id=mission_id,
                    payload=payload,
                    trace_id=trace_id,
                )
            )


__all__ = ["MissionReasoningCoordinator"]
