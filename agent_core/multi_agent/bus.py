"""Permission-controlled inter-agent message bus."""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Callable

from ..errors import DelegationError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from .contracts import AgentMessage

MessageHandler = Callable[[AgentMessage], AgentMessage | None]


class AgentMessageBus:
    """Validated, audited message bus isolating private agent state."""

    def __init__(self, events: EventBus | None = None) -> None:
        self._lock = threading.RLock()
        self._handlers: dict[str, MessageHandler] = {}
        self._history: list[AgentMessage] = []
        self._allowed_routes: dict[str, set[str]] = defaultdict(set)
        self._restrict_routes = False
        self._events = events

    def allow_route(self, sender_id: str, recipient_id: str) -> None:
        with self._lock:
            self._restrict_routes = True
            self._allowed_routes[sender_id].add(recipient_id)

    def subscribe(self, agent_id: str, handler: MessageHandler) -> None:
        with self._lock:
            self._handlers[agent_id] = handler

    def send(self, message: AgentMessage) -> AgentMessage | None:
        with self._lock:
            if self._restrict_routes and message.recipient_id not in self._allowed_routes.get(
                message.sender_id, set()
            ):
                raise DelegationError(
                    f"Route from {message.sender_id!r} to "
                    f"{message.recipient_id!r} is not authorized"
                )
            self._history.append(message)
            handler = self._handlers.get(message.recipient_id)
        if self._events is not None:
            self._events.emit(
                Event(
                    event_type=EventType.AGENT_STATUS_CHANGED,
                    aggregate_type="agent_message",
                    aggregate_id=message.correlation_id,
                    payload={
                        "sender_id": message.sender_id,
                        "recipient_id": message.recipient_id,
                        "message_type": message.message_type.value,
                    },
                )
            )
        if handler is None:
            return None
        return handler(message)

    def history(self, *, agent_id: str | None = None) -> tuple[AgentMessage, ...]:
        with self._lock:
            if agent_id is None:
                return tuple(self._history)
            return tuple(
                m for m in self._history if m.sender_id == agent_id or m.recipient_id == agent_id
            )
