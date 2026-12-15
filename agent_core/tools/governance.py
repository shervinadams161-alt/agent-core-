"""Operator-facing tool governance: enable state with an audited change log.

The registry owns the enable state (it is a property of the tool); this
service is the audited door to it.  Every change emits ``tool.enabled`` or
``tool.disabled`` so the audit trail shows who turned a tool off or on, and
when.
"""

from __future__ import annotations

from typing import Any

from ..clock import Clock, SystemClock
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from .registry import ToolRegistry


class ToolGovernanceService:
    def __init__(
        self, registry: ToolRegistry, *, events: EventBus, clock: Clock | None = None
    ) -> None:
        self._registry = registry
        self._events = events
        self._clock = clock or SystemClock()

    def describe(self, name: str) -> dict[str, Any]:
        """Tool spec plus its current enable state."""
        spec = self._registry.spec(name)  # ToolNotFoundError for unknown names
        return {**spec.to_dict(), "enabled": self._registry.is_enabled(name)}

    def list_tools(self) -> list[dict[str, Any]]:
        return [self.describe(spec.name) for spec in self._registry.list_specs()]

    def set_enabled(
        self,
        name: str,
        *,
        enabled: bool,
        actor: str = "operator",
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        """Enable or disable a tool; the event is emitted only on a change."""
        spec = self._registry.spec(name)  # 404 before anything is changed
        changed = self._registry.set_enabled(name, enabled=enabled)
        if changed:
            self._events.emit(
                Event(
                    event_type=EventType.TOOL_ENABLED if enabled else EventType.TOOL_DISABLED,
                    aggregate_type="tool",
                    aggregate_id=name,
                    payload={
                        "tool_name": name,
                        "enabled": enabled,
                        "risk": spec.risk.value,
                        "actor": actor,
                    },
                    trace_id=trace_id,
                    occurred_at=self._clock.now(),
                )
            )
        return {**spec.to_dict(), "enabled": self._registry.is_enabled(name)}


__all__ = ["ToolGovernanceService"]
