"""Internal event contracts.

Events are the append-only record of what the runtime did.  They are
persisted in the ``events`` table and also fanned out to in-process
subscribers.  Event type names are stable strings so consumers can filter
without importing enums.
"""

from .bus import EventBus
from .contracts import Event, EventType

__all__ = ["Event", "EventBus", "EventType"]
