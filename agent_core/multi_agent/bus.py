"""Permission-controlled, idempotent inter-agent message bus.

Guarantees:

* **Authorized routes.** With ``default_deny=True`` (or once any route is
  granted) only explicitly allowed sender→recipient pairs can deliver.
* **Identity checks.** A reply must come from the addressed recipient, go back
  to the sender, and carry the same correlation id.
* **Duplicate protection.** A re-sent ``message_id`` from the same sender is not
  dispatched again; the cached reply is returned instead.  A message id reused by
  a different sender is rejected as a forgery attempt.
* **Bounded memory.** History and dedupe caches are bounded.
* **Delivery status.** Each message id has an observable status.
* **Audit without content.** Events carry ids and types only, never payloads.
"""

from __future__ import annotations

import threading
from collections import OrderedDict, defaultdict, deque
from collections.abc import Callable
from enum import StrEnum

from ..errors import DelegationError, ValidationError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from .contracts import AgentMessage, MessageType

MessageHandler = Callable[[AgentMessage], AgentMessage | None]


class DeliveryStatus(StrEnum):
    DELIVERED = "delivered"
    REJECTED = "rejected"
    UNDELIVERED = "undelivered"
    DENIED = "denied"
    FAILED = "failed"
    DUPLICATE = "duplicate"
    PENDING = "pending"


class AgentMessageBus:
    """Validated, audited, idempotent message bus isolating private agent state."""

    def __init__(
        self,
        events: EventBus | None = None,
        *,
        default_deny: bool = False,
        history_limit: int = 10_000,
        dedupe_limit: int = 50_000,
    ) -> None:
        if history_limit < 1 or dedupe_limit < 1:
            raise ValidationError("history_limit and dedupe_limit must be >= 1")
        self._lock = threading.RLock()
        self._handlers: dict[str, MessageHandler] = {}
        self._history: deque[AgentMessage] = deque(maxlen=history_limit)
        self._allowed_routes: dict[str, set[str]] = defaultdict(set)
        self._default_deny = default_deny
        self._restrict_routes = default_deny
        self._events = events
        # message_id -> (sender_id, status, reply or None)
        self._seen: OrderedDict[str, tuple[str, DeliveryStatus, AgentMessage | None]] = (
            OrderedDict()
        )
        self._dedupe_limit = dedupe_limit

    # ----------------------------------------------------------------- routes
    def allow_route(self, sender_id: str, recipient_id: str) -> None:
        with self._lock:
            self._restrict_routes = True
            self._allowed_routes[sender_id].add(recipient_id)

    def revoke_route(self, sender_id: str, recipient_id: str) -> None:
        with self._lock:
            self._allowed_routes.get(sender_id, set()).discard(recipient_id)

    @property
    def default_deny(self) -> bool:
        """True when unlisted sender->recipient pairs are refused from the start."""
        return self._default_deny

    def is_route_allowed(self, sender_id: str, recipient_id: str) -> bool:
        with self._lock:
            if not self._restrict_routes:
                return True
            return recipient_id in self._allowed_routes.get(sender_id, set())

    # --------------------------------------------------------------- handlers
    def subscribe(self, agent_id: str, handler: MessageHandler) -> None:
        with self._lock:
            self._handlers[agent_id] = handler

    def unsubscribe(self, agent_id: str) -> None:
        with self._lock:
            self._handlers.pop(agent_id, None)

    # ------------------------------------------------------------------- send
    def send(self, message: AgentMessage) -> AgentMessage | None:
        with self._lock:
            if not self.is_route_allowed(message.sender_id, message.recipient_id):
                self._remember(message, DeliveryStatus.DENIED, None)
                self._emit_status(message, DeliveryStatus.DENIED)
                raise DelegationError(
                    f"Route from {message.sender_id!r} to "
                    f"{message.recipient_id!r} is not authorized"
                )
            prior = self._seen.get(message.message_id)
            if prior is not None:
                prior_sender, prior_status, prior_reply = prior
                if prior_sender != message.sender_id:
                    raise DelegationError(
                        f"message_id {message.message_id!r} already used by another sender"
                    )
                if prior_status is DeliveryStatus.PENDING:
                    raise DelegationError(f"message {message.message_id!r} is already in flight")
                if (
                    prior_status is DeliveryStatus.DELIVERED
                    or prior_status is DeliveryStatus.REJECTED
                ):
                    self._emit_status(message, DeliveryStatus.DUPLICATE)
                    return prior_reply
            self._history.append(message)
            self._remember(message, DeliveryStatus.PENDING, None)
            handler = self._handlers.get(message.recipient_id)

        if handler is None:
            with self._lock:
                self._remember(message, DeliveryStatus.UNDELIVERED, None)
            self._emit_status(message, DeliveryStatus.UNDELIVERED)
            return None

        try:
            reply = handler(message)
            if reply is not None:
                self._validate_reply(message, reply)
        except Exception:
            # Allow an explicit re-send of the same message id after a failed dispatch.
            with self._lock:
                self._seen.pop(message.message_id, None)
            self._emit_status(message, DeliveryStatus.FAILED)
            raise

        status = (
            DeliveryStatus.REJECTED
            if reply is not None and reply.message_type == MessageType.REJECTION
            else DeliveryStatus.DELIVERED
        )
        with self._lock:
            self._remember(message, status, reply)
            if reply is not None:
                self._history.append(reply)
        self._emit_status(message, status)
        return reply

    def status(self, message_id: str) -> DeliveryStatus | None:
        with self._lock:
            entry = self._seen.get(message_id)
            return None if entry is None else entry[1]

    def history(self, *, agent_id: str | None = None) -> tuple[AgentMessage, ...]:
        with self._lock:
            if agent_id is None:
                return tuple(self._history)
            return tuple(
                m for m in self._history if m.sender_id == agent_id or m.recipient_id == agent_id
            )

    # ---------------------------------------------------------------- helpers
    def _remember(
        self, message: AgentMessage, status: DeliveryStatus, reply: AgentMessage | None
    ) -> None:
        self._seen[message.message_id] = (message.sender_id, status, reply)
        self._seen.move_to_end(message.message_id)
        while len(self._seen) > self._dedupe_limit:
            self._seen.popitem(last=False)

    @staticmethod
    def _validate_reply(request: AgentMessage, reply: AgentMessage) -> None:
        if reply.sender_id != request.recipient_id or reply.recipient_id != request.sender_id:
            raise DelegationError(
                "reply identity does not match the request's recipient and sender"
            )
        if reply.correlation_id != request.correlation_id:
            raise DelegationError("reply correlation_id does not match the request")

    def _emit_status(self, message: AgentMessage, status: DeliveryStatus) -> None:
        if self._events is None:
            return
        self._events.emit(
            Event(
                event_type=EventType.AGENT_MESSAGE_DELIVERED,
                aggregate_type="agent_message",
                aggregate_id=message.message_id,
                trace_id=message.trace_id,
                payload={
                    "correlation_id": message.correlation_id,
                    "sender_id": message.sender_id,
                    "recipient_id": message.recipient_id,
                    "message_type": message.message_type.value,
                    "status": status.value,
                },
            )
        )
