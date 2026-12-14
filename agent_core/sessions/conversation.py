"""Session conversation transcript: persisted, ordered, deduplicated messages.

The transcript is the only source of conversation history for model requests
(Phase 2 keeps a single session transcript — no long-term memory system).

Rules
-----
* Roles are ``user``, ``assistant`` and ``tool``.  ``system`` is **rejected**:
  system instructions live on the agent and are attached separately.
* Messages are returned oldest → newest and preserve insertion order.
* A ``dedupe_key`` makes appends idempotent per session (used by the runtime
  so retrying a step never duplicates a message in the transcript).
* Content is bounded in length to keep the transcript sane.
"""

from __future__ import annotations

from typing import Any

from ..clock import Clock, SystemClock, format_iso
from ..errors import ValidationError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..ids import message_id as new_message_id
from ..models import Message
from ..persistence.repositories import UnitOfWork
from ..providers.base import ToolCallProposal

ALLOWED_ROLES = frozenset({"user", "assistant", "tool"})
MAX_CONTENT_LENGTH = 32_000
DEFAULT_HISTORY_LIMIT = 500


class ConversationService:
    def __init__(
        self,
        uow: UnitOfWork,
        *,
        events: EventBus | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._uow = uow
        self._events = events
        self._clock = clock or SystemClock()

    def append(
        self,
        *,
        session_id: str,
        role: str,
        content: str,
        task_id: str | None = None,
        tool_calls: tuple[ToolCallProposal, ...] | list[dict[str, Any]] = (),
        tool_call_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
    ) -> Message:
        if role not in ALLOWED_ROLES:
            raise ValidationError(
                "message role must be one of user, assistant, tool "
                "(system instructions are not stored in the transcript)",
                details={"field": "role", "allowed": sorted(ALLOWED_ROLES)},
            )
        if not isinstance(content, str):
            raise ValidationError("message content must be a string", details={"field": "content"})
        if len(content) > MAX_CONTENT_LENGTH:
            raise ValidationError(
                f"message content too long (max {MAX_CONTENT_LENGTH})",
                details={"field": "content"},
            )
        serialized_calls: list[dict[str, Any]] = []
        for call in tool_calls:
            if isinstance(call, ToolCallProposal):
                serialized_calls.append(call.to_dict())
            elif isinstance(call, dict):
                serialized_calls.append(dict(call))
            else:
                raise ValidationError(
                    "tool_calls must be ToolCallProposal objects or dicts",
                    details={"field": "tool_calls"},
                )
        message_metadata = dict(metadata or {})
        if tool_call_id is not None:
            message_metadata["tool_call_id"] = tool_call_id
        message = Message(
            id=new_message_id(),
            session_id=session_id,
            task_id=task_id,
            role=role,
            content=content,
            tool_calls=serialized_calls,
            metadata=message_metadata,
            created_at=self._clock.now(),
            dedupe_key=dedupe_key,
        )
        added = self._uow.messages.add(message)
        if self._events is not None:
            self._events.emit(
                Event(
                    event_type=EventType.MESSAGE_APPENDED,
                    aggregate_type="session",
                    aggregate_id=session_id,
                    payload={
                        "message_id": added.id,
                        "role": added.role,
                        "task_id": task_id,
                        "tool_call_count": len(added.tool_calls),
                        "deduped": added.id != message.id,
                    },
                    occurred_at=self._clock.now(),
                )
            )
        return added

    def history(
        self, session_id: str, *, limit: int = DEFAULT_HISTORY_LIMIT, offset: int = 0
    ) -> list[Message]:
        """Return the session transcript oldest → newest.

        ``limit`` / ``offset`` count back from the newest message: the window
        ends ``offset`` messages before the end of the transcript, so page one
        is the most recent ``limit`` messages in conversation order.
        """
        return self._uow.messages.list(session_id=session_id, limit=limit, offset=offset)

    def find_by_dedupe(self, session_id: str, dedupe_key: str) -> Message | None:
        return self._uow.messages.get_by_dedupe(session_id=session_id, dedupe_key=dedupe_key)

    def count(self, session_id: str) -> int:
        return self._uow.messages.count(session_id=session_id)

    def to_public_dict(self, message: Message) -> dict[str, Any]:
        payload = message.to_dict()
        payload["created_at"] = format_iso(message.created_at)
        return payload


__all__ = ["ALLOWED_ROLES", "ConversationService"]
