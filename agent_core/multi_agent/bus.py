"""Permission-controlled, idempotent inter-agent message bus.

Guarantees:

* **Authorized routes.** With ``default_deny=True`` (or once any route is granted) only
  explicitly allowed sender→recipient pairs can deliver.
* **Conversations for peers.** A message that names a ``conversation_id`` is authorized by
  that conversation instead of a route. Both parties must be participants of an open,
  unexpired conversation with turns left. Workers cannot message each other otherwise.
* **Identity checks.** A reply must come from the addressed recipient, go back to the sender,
  and carry the same correlation id.
* **Duplicate protection.** A re-sent ``message_id`` from the same sender is not dispatched
  again; the cached reply is returned instead. A message id reused by a different sender is
  rejected as a forgery attempt. With a :class:`ConversationStore` the protection survives a
  restart, because the message log is persisted.
* **Deadlines.** A message past its ``deadline_at`` is refused, and so is any message to a
  conversation past its deadline.
* **Rate limits.** Each sender may have at most ``rate_limit`` accepted messages per window.
* **Bounded discussions.** Each accepted message, reply included, spends one conversation turn
  in the same transaction that records it.
* **Visibility.** :meth:`history_for` returns only messages the agent sent or received.
  :meth:`conversation_history` is refused to anyone who is neither a participant nor the
  Supervisor.
* **Audit without content.** Events carry ids and types only, never payloads.
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict, defaultdict, deque
from collections.abc import Callable, Mapping
from datetime import timedelta
from enum import StrEnum
from typing import Any

from ..clock import format_iso, parse_iso, utcnow
from ..errors import (
    ConflictError,
    DelegationError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from .contracts import AgentMessage, MessageType
from .conversations import DEFAULT_MAX_TURNS, Conversation, ConversationStore

MessageHandler = Callable[[AgentMessage], AgentMessage | None]


class DeliveryStatus(StrEnum):
    DELIVERED = "delivered"
    REJECTED = "rejected"
    UNDELIVERED = "undelivered"
    #: A conversation message accepted and kept for its recipient, which reads it from the
    #: transcript. No in-process handler is needed. Distinct from ``undelivered``.
    STORED = "stored"
    DENIED = "denied"
    FAILED = "failed"
    DUPLICATE = "duplicate"
    PENDING = "pending"
    EXPIRED = "expired"


def _default_clock() -> str:
    return format_iso(utcnow())


def _past(deadline: str, now: str) -> bool:
    """True when ``deadline`` is at or before ``now``, compared as instants, not strings."""
    return parse_iso(deadline) <= parse_iso(now)


def plain_payload(value: Any) -> Any:
    """A JSON-ready copy of a frozen payload. Frozen payloads are ``MappingProxyType``, which
    ``json`` cannot encode, so every durable write goes through here."""
    if isinstance(value, Mapping):
        return {str(k): plain_payload(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [plain_payload(v) for v in value]
    return value


def _payload_json(payload: Any) -> str:
    return json.dumps(plain_payload(payload), sort_keys=True, separators=(",", ":"))


def _message_json(message: AgentMessage) -> str:
    return json.dumps(
        {
            "message_id": message.message_id,
            "sender_id": message.sender_id,
            "recipient_id": message.recipient_id,
            "message_type": message.message_type.value,
            "payload": plain_payload(message.payload),
            "correlation_id": message.correlation_id,
            "conversation_id": message.conversation_id,
            "deadline_at": message.deadline_at,
            "trace_id": message.trace_id,
            "created_at": message.created_at,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _message_from_row(row: Any) -> AgentMessage:
    """Rebuild a message from a ``agent_messages`` row. The row stores the payload alone."""
    return AgentMessage(
        sender_id=row["sender_id"],
        recipient_id=row["recipient_id"],
        message_type=MessageType(row["message_type"]),
        payload=json.loads(row["payload_json"]),
        correlation_id=row["correlation_id"],
        message_id=row["message_id"],
        conversation_id=row["conversation_id"],
        deadline_at=row["deadline_at"],
        trace_id=row["trace_id"],
        created_at=row["created_at"],
    )


def _message_from_json(text: str) -> AgentMessage:
    data = json.loads(text)
    return AgentMessage(
        sender_id=data["sender_id"],
        recipient_id=data["recipient_id"],
        message_type=MessageType(data["message_type"]),
        payload=data["payload"],
        correlation_id=data["correlation_id"],
        message_id=data["message_id"],
        conversation_id=data.get("conversation_id"),
        deadline_at=data.get("deadline_at"),
        trace_id=data.get("trace_id"),
        created_at=data["created_at"],
    )


class AgentMessageBus:
    """Validated, audited, idempotent message bus isolating private agent state."""

    def __init__(
        self,
        events: EventBus | None = None,
        *,
        default_deny: bool = False,
        history_limit: int = 10_000,
        dedupe_limit: int = 50_000,
        store: ConversationStore | None = None,
        supervisor_id: str = "supervisor",
        rate_limit: int = 120,
        rate_window_seconds: float = 60.0,
        clock: Callable[[], str] | None = None,
    ) -> None:
        if history_limit < 1 or dedupe_limit < 1:
            raise ValidationError("history_limit and dedupe_limit must be >= 1")
        if rate_limit < 1 or rate_window_seconds <= 0:
            raise ValidationError("rate_limit must be >= 1 and rate_window_seconds > 0")
        self._lock = threading.RLock()
        self._handlers: dict[str, MessageHandler] = {}
        self._history: deque[AgentMessage] = deque(maxlen=history_limit)
        self._allowed_routes: dict[str, set[str]] = defaultdict(set)
        self._default_deny = default_deny
        self._restrict_routes = default_deny
        self._events = events
        self._store = store
        self._supervisor_id = supervisor_id
        self._rate_limit = rate_limit
        self._rate_window = rate_window_seconds
        self._clock = clock or _default_clock
        # Used only without a store: message_id -> (sender_id, status, reply or None).
        self._seen: OrderedDict[str, tuple[str, DeliveryStatus, AgentMessage | None]] = (
            OrderedDict()
        )
        self._dedupe_limit = dedupe_limit
        # Used only without a store: sender_id -> accepted send times (ISO strings).
        self._sent_times: dict[str, deque[str]] = defaultdict(deque)

    # ----------------------------------------------------------------- routes
    @property
    def supervisor_id(self) -> str:
        return self._supervisor_id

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

    @property
    def store(self) -> ConversationStore | None:
        return self._store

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

    # ------------------------------------------------------------ conversations
    def create_conversation(
        self,
        *,
        created_by: str,
        participants: tuple[str, ...] | list[str],
        max_turns: int = DEFAULT_MAX_TURNS,
        deadline_at: str | None = None,
        mission_id: str | None = None,
        trace_id: str | None = None,
    ) -> Conversation:
        """Open a conversation with an explicit participant list. Supervisor only."""
        store = self._require_store()
        if created_by != self._supervisor_id:
            self._emit_plain(
                EventType.AGENT_MESSAGE_ACCESS_DENIED,
                created_by,
                {"action": "create_conversation"},
                trace_id,
            )
            raise PermissionDeniedError("only the supervisor may open a conversation")
        conversation = store.create(
            created_by=created_by,
            participants=participants,
            max_turns=max_turns,
            deadline_at=deadline_at,
            mission_id=mission_id,
            trace_id=trace_id,
        )
        self._emit_plain(
            EventType.AGENT_CONVERSATION_OPENED,
            conversation.conversation_id,
            {"participants": list(conversation.participants), "max_turns": max_turns},
            trace_id,
        )
        return conversation

    def close_conversation(self, conversation_id: str, *, actor: str, reason: str) -> bool:
        """Close a conversation. Supervisor only; closed conversations refuse all messages."""
        store = self._require_store()
        if actor != self._supervisor_id:
            raise PermissionDeniedError("only the supervisor may close a conversation")
        closed = store.close(conversation_id, reason=reason)
        if closed:
            self._emit_plain(
                EventType.AGENT_CONVERSATION_CLOSED,
                conversation_id,
                {"reason": reason},
                None,
            )
        return closed

    def conversation(self, conversation_id: str) -> Conversation:
        return self._require_store().get(conversation_id)

    # ------------------------------------------------------------------- send
    def send(self, message: AgentMessage) -> AgentMessage | None:
        with self._lock:
            now = self._clock()
            conversation: Conversation | None = None
            if message.conversation_id is not None:
                conversation = self._authorised_conversation(message, now)
                authorised = conversation is not None
            else:
                authorised = self.is_route_allowed(message.sender_id, message.recipient_id)
            if not authorised:
                self._remember(message, DeliveryStatus.DENIED, None)
                self._emit_status(message, DeliveryStatus.DENIED)
                raise DelegationError(
                    f"Route from {message.sender_id!r} to "
                    f"{message.recipient_id!r} is not authorized"
                )
            if message.deadline_at is not None and _past(message.deadline_at, now):
                self._remember(message, DeliveryStatus.EXPIRED, None)
                self._emit_status(message, DeliveryStatus.EXPIRED)
                raise DelegationError("message deadline has passed")

            prior = self._prior(message.message_id)
            if prior is not None:
                prior_sender, prior_status, prior_reply = prior
                if prior_sender != message.sender_id:
                    raise DelegationError(
                        f"message_id {message.message_id!r} already used by another sender"
                    )
                if prior_status is DeliveryStatus.PENDING:
                    raise DelegationError(f"message {message.message_id!r} is already in flight")
                if prior_status in (
                    DeliveryStatus.DELIVERED,
                    DeliveryStatus.REJECTED,
                    DeliveryStatus.STORED,
                ):
                    self._emit_status(message, DeliveryStatus.DUPLICATE)
                    return prior_reply

            if self._over_rate_limit(message.sender_id, now):
                self._remember(message, DeliveryStatus.DENIED, None)
                self._emit_status(message, DeliveryStatus.DENIED)
                raise DelegationError("sender exceeded the message rate limit")

            if conversation is not None:
                try:
                    self._spend(conversation.conversation_id)
                except DelegationError:
                    self._remember(message, DeliveryStatus.DENIED, None)
                    self._emit_status(message, DeliveryStatus.DENIED)
                    raise

            self._history.append(message)
            self._note_send(message.sender_id, now)
            self._remember(message, DeliveryStatus.PENDING, None)
            handler = self._handlers.get(message.recipient_id)

        if handler is None:
            # A conversation message is kept for the recipient, who reads it from the transcript.
            # Other routes have no reader, so they stay undelivered.
            outcome = (
                DeliveryStatus.STORED
                if message.conversation_id is not None
                else DeliveryStatus.UNDELIVERED
            )
            with self._lock:
                self._remember(message, outcome, None)
            self._emit_status(message, outcome)
            return None

        try:
            reply = handler(message)
            if reply is not None:
                self._validate_reply(message, reply)
        except Exception:
            # Allow an explicit re-send of the same message id after a failed dispatch.
            with self._lock:
                self._forget(message.message_id)
                self._remember(message, DeliveryStatus.FAILED, None)
            self._emit_status(message, DeliveryStatus.FAILED)
            raise

        with self._lock:
            if reply is not None and message.conversation_id is not None:
                # The reply is a turn too. If the budget is gone, the reply is withheld: the
                # request is recorded as delivered with no reply, so a re-send cannot run the
                # handler a second time.
                try:
                    self._spend(message.conversation_id)
                except DelegationError:
                    self._remember(message, DeliveryStatus.DELIVERED, None)
                    self._emit_status(message, DeliveryStatus.DELIVERED)
                    raise
            status = (
                DeliveryStatus.REJECTED
                if reply is not None and reply.message_type == MessageType.REJECTION
                else DeliveryStatus.DELIVERED
            )
            self._remember(message, status, reply)
            if reply is not None:
                self._history.append(reply)
                # The reply is a message in its own right: persisted, so it is visible to
                # history readers and the restart log.
                self._remember(reply, DeliveryStatus.DELIVERED, None)
        self._emit_status(message, status)
        return reply

    def status(self, message_id: str) -> DeliveryStatus | None:
        with self._lock:
            if self._store is not None:
                row = self._store.lookup(message_id)
                return None if row is None else DeliveryStatus(row["status"])
            entry = self._seen.get(message_id)
            return None if entry is None else entry[1]

    # ---------------------------------------------------------------- history
    def history(self, *, agent_id: str | None = None) -> tuple[AgentMessage, ...]:
        """In-process history. With ``agent_id``, only the messages that agent sent or received.

        This is an internal view for the process itself. Requests that come from an agent
        should use :meth:`history_for`, which reads the persisted log.
        """
        with self._lock:
            if agent_id is None:
                return tuple(self._history)
            return tuple(
                m for m in self._history if m.sender_id == agent_id or m.recipient_id == agent_id
            )

    def history_for(self, agent_id: str) -> tuple[AgentMessage, ...]:
        """Messages the agent sent or received, read from the persisted log when there is one."""
        with self._lock:
            if self._store is None:
                return self.history(agent_id=agent_id)
            return tuple(_message_from_row(row) for row in self._rows_for(agent_id))

    def conversation_for(self, requester_id: str, conversation_id: str) -> Conversation:
        """A conversation's metadata, for a participant or the supervisor only.

        A non-participant gets the same ``PermissionDenied`` whether or not the conversation
        exists, so the reply cannot be used to probe for conversation ids.
        """
        store = self._require_store()
        is_supervisor = requester_id == self._supervisor_id
        try:
            conversation = store.get(conversation_id)
        except NotFoundError:
            if is_supervisor:
                raise
            conversation = None
        if not is_supervisor and (conversation is None or not conversation.includes(requester_id)):
            self._emit_plain(
                EventType.AGENT_MESSAGE_ACCESS_DENIED,
                conversation_id,
                {"requester_id": requester_id},
                None,
            )
            raise PermissionDeniedError(
                "agent is not a participant of this conversation",
                details={"conversation_id": conversation_id},
            )
        assert conversation is not None
        return conversation

    def conversation_history(
        self, requester_id: str, conversation_id: str
    ) -> tuple[AgentMessage, ...]:
        """Every delivered message in a conversation: for a participant or the supervisor only."""
        self.conversation_for(requester_id, conversation_id)
        rows = self._require_store().conversation_rows(conversation_id)
        return tuple(_message_from_row(row) for row in rows)

    # ------------------------------------------------------------- retention
    def prune(self, *, before: str, limit: int = 100) -> int:
        """Delete closed conversations and direct messages older than ``before``, in one batch."""
        store = self._require_store()
        deleted = store.prune(before=before, limit=limit)
        if deleted:
            self._emit_plain(
                EventType.AGENT_MESSAGES_PRUNED, "agent_messages", {"rows": deleted}, None
            )
        return deleted

    # ---------------------------------------------------------------- helpers
    def _require_store(self) -> ConversationStore:
        if self._store is None:
            raise ConflictError("this bus has no conversation store")
        return self._store

    def _authorised_conversation(self, message: AgentMessage, now: str) -> Conversation | None:
        """The conversation, if both parties may use it now. ``None`` means not authorised."""
        if self._store is None or message.conversation_id is None:
            return None
        try:
            conversation = self._store.get(message.conversation_id)
        except NotFoundError:
            return None
        if conversation.status != "open":
            return None
        if conversation.deadline_at is not None and _past(conversation.deadline_at, now):
            return None
        if not (
            conversation.includes(message.sender_id) and conversation.includes(message.recipient_id)
        ):
            return None
        return conversation

    def _spend(self, conversation_id: str) -> None:
        """Spend one turn. Raises ``DelegationError`` when the conversation refuses it."""
        if self._store is None:
            return
        try:
            self._store.spend_turn(conversation_id)
        except ConflictError as exc:
            reason = (exc.details or {}).get("reason", "conversation_closed")
            raise DelegationError(f"conversation refused the message: {reason}") from exc

    def _prior(self, message_id: str) -> tuple[str, DeliveryStatus, AgentMessage | None] | None:
        if self._store is not None:
            row = self._store.lookup(message_id)
            if row is None:
                return None
            status = DeliveryStatus(row["status"])
            reply = _message_from_json(row["reply_json"]) if row["reply_json"] else None
            return (row["sender_id"], status, reply)
        return self._seen.get(message_id)

    def _forget(self, message_id: str) -> None:
        if self._store is None:
            self._seen.pop(message_id, None)

    def _over_rate_limit(self, sender_id: str, now: str) -> bool:
        since = format_iso(parse_iso(now) - timedelta(seconds=self._rate_window))
        if self._store is not None:
            return self._store.sent_since(sender_id, since) >= self._rate_limit
        times = self._sent_times[sender_id]
        while times and times[0] < since:
            times.popleft()
        return len(times) >= self._rate_limit

    def _note_send(self, sender_id: str, now: str) -> None:
        if self._store is None:
            self._sent_times[sender_id].append(now)

    def _rows_for(self, agent_id: str) -> list[dict[str, Any]]:
        assert self._store is not None
        return self._store.visible_to(agent_id)

    def _remember(
        self, message: AgentMessage, status: DeliveryStatus, reply: AgentMessage | None
    ) -> None:
        if self._store is not None:
            self._store.record(
                message_id=message.message_id,
                conversation_id=message.conversation_id,
                sender_id=message.sender_id,
                recipient_id=message.recipient_id,
                message_type=message.message_type.value,
                correlation_id=message.correlation_id,
                payload_json=_payload_json(message.payload),
                status=status.value,
                deadline_at=message.deadline_at,
                trace_id=message.trace_id,
                created_at=message.created_at,
                reply_json=_message_json(reply) if reply is not None else None,
            )
            return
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
        if reply.conversation_id != request.conversation_id:
            raise DelegationError("reply conversation_id does not match the request")

    def _emit_status(self, message: AgentMessage, status: DeliveryStatus) -> None:
        self._emit_plain(
            EventType.AGENT_MESSAGE_DELIVERED,
            message.message_id,
            {
                "correlation_id": message.correlation_id,
                "conversation_id": message.conversation_id,
                "sender_id": message.sender_id,
                "recipient_id": message.recipient_id,
                "message_type": message.message_type.value,
                "status": status.value,
            },
            message.trace_id,
        )

    def _emit_plain(
        self,
        event_type: str,
        aggregate_id: str,
        payload: dict[str, Any],
        trace_id: str | None,
    ) -> None:
        if self._events is None:
            return
        self._events.emit(
            Event(
                event_type=event_type,
                aggregate_type="agent_message",
                aggregate_id=aggregate_id,
                trace_id=trace_id,
                payload=payload,
            )
        )
