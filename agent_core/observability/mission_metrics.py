"""Bounded metric vocabulary for the durable mission path.

Every series emitted by the mission modules (scheduler, service, request store, transport)
goes through :class:`MissionMetrics`. That keeps two rules in one place:

* **Names** use the ``agent_core_`` namespace, base units (seconds), and the ``_total``
  suffix on counters. The legacy ``multi_agent_*`` series emitted by the coordinator are
  kept as they are (renaming would break existing dashboards); see OBSERVABILITY.md.
* **Labels** are drawn only from the fixed enums below. A label value outside its enum is
  dropped to ``other`` rather than creating a new series. Mission, step, agent, request,
  correlation, token, and trace ids are never labels: they belong in the mission report
  and in traces.

When no registry is supplied every method is a no-op, so the library runs unchanged.
"""

from __future__ import annotations

from typing import Any

#: Mission terminal and non-terminal states as stored (see durable.MissionStatus).
MISSION_STATUSES = frozenset({"active", "completed", "failed", "cancelled", "needs_reconciliation"})
#: Scheduler counter names (see MissionScheduler._counters).
SCHEDULER_COUNTERS = frozenset(
    {
        "advanced",
        "failed",
        "quarantined",
        "stale_skipped",
        "takeovers",
        "leases_expired",
        "deadlines_failed",
        "reservations_quarantined",
        "pruned_missions",
    }
)
#: Request kinds (requests.KINDS) and states.
REQUEST_KINDS = frozenset({"assignment", "clarification", "handoff"})
REQUEST_STATES = frozenset(
    {"open", "answered", "accepted", "completed", "failed", "cancelled", "expired", "superseded"}
)
#: Coarse step outcome, never a free-form error message.
STEP_OUTCOMES = frozenset({"succeeded", "failed", "blocked", "cancelled", "unknown", "none"})
#: Bounded reasons for retry, conflict, and recovery events.
RETRY_REASONS = frozenset(
    {"lease_lapsed", "node_lost", "transport_redelivery", "worker_failed", "other"}
)
CONFLICT_REASONS = frozenset(
    {"stale_version", "not_assigned", "already_answered", "correlation_reused", "capacity", "other"}
)
#: Dispatch and transport outcomes.
DISPATCH_OUTCOMES = frozenset({"dispatched", "refused", "replayed", "failed"})
#: Mission lifecycle events emitted to the audit log.
MISSION_EVENTS = frozenset(
    {"created", "started", "completed", "failed", "cancelled", "reconciliation_needed"}
)

_OTHER = "other"


def _bounded(value: object, allowed: frozenset[str]) -> str:
    text = str(value)
    return text if text in allowed else _OTHER


class MissionMetrics:
    """Emits mission-path series into a shared :class:`MetricsRegistry`, or does nothing."""

    def __init__(self, registry: Any | None = None) -> None:
        self._r = registry

    @property
    def enabled(self) -> bool:
        return self._r is not None

    @property
    def registry(self) -> Any | None:
        """The shared registry this handle writes to (``None`` when metrics are off)."""
        return self._r

    # -- counters ------------------------------------------------------------------------
    def _inc(self, name: str, amount: float = 1.0, **labels: str) -> None:
        if self._r is not None:
            self._r.increment(name, amount, **labels)

    def mission_status(self, status: object) -> None:
        self._inc("agent_core_mission_transitions_total", to=_bounded(status, MISSION_STATUSES))

    def scheduler_counter(self, name: str, amount: int = 1) -> None:
        if amount:
            self._inc(
                "agent_core_scheduler_events_total",
                amount,
                event=_bounded(name, SCHEDULER_COUNTERS),
            )

    def step_outcome(self, outcome: object) -> None:
        self._inc("agent_core_mission_steps_total", outcome=_bounded(outcome, STEP_OUTCOMES))

    def request_opened(self, kind: object) -> None:
        self._inc("agent_core_mission_requests_total", kind=_bounded(kind, REQUEST_KINDS))

    def request_state(self, kind: object, state: object) -> None:
        self._inc(
            "agent_core_mission_request_transitions_total",
            kind=_bounded(kind, REQUEST_KINDS),
            state=_bounded(state, REQUEST_STATES),
        )

    def retry(self, reason: object) -> None:
        self._inc("agent_core_mission_retries_total", reason=_bounded(reason, RETRY_REASONS))

    def conflict(self, reason: object) -> None:
        self._inc("agent_core_mission_conflicts_total", reason=_bounded(reason, CONFLICT_REASONS))

    def dispatch(self, outcome: object) -> None:
        self._inc("agent_core_mission_dispatch_total", outcome=_bounded(outcome, DISPATCH_OUTCOMES))

    def event(self, name: object) -> None:
        self._inc("agent_core_mission_events_total", event=_bounded(name, MISSION_EVENTS))

    # -- gauges --------------------------------------------------------------------------
    def set_gauge(self, name: str, value: float, **labels: str) -> None:
        if self._r is not None:
            self._r.set_gauge(name, value, **labels)

    # -- histograms ----------------------------------------------------------------------
    def observe(self, name: str, value: float, **labels: str) -> None:
        if self._r is not None:
            self._r.observe(name, value, **labels)


__all__ = [
    "CONFLICT_REASONS",
    "DISPATCH_OUTCOMES",
    "MISSION_EVENTS",
    "MISSION_STATUSES",
    "REQUEST_KINDS",
    "REQUEST_STATES",
    "RETRY_REASONS",
    "SCHEDULER_COUNTERS",
    "STEP_OUTCOMES",
    "MissionMetrics",
]
