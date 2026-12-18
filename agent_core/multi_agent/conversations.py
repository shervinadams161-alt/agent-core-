"""Persisted conversations for peer collaboration between agents.

A conversation is the only way two workers may exchange messages. The Supervisor creates it
with an explicit participant list. Every message in it must come from and go to a participant,
and the conversation bounds the discussion:

* ``max_turns`` caps how many messages (requests, replies, proposals, ...) it may carry.
  Each accepted message spends one turn in the same transaction that records it, so a
  concurrent sender cannot overspend the budget.
* ``deadline_at`` closes the conversation for all messages once it passes.
* ``status`` is ``open`` until the Supervisor closes it, its budget is spent, or its
  deadline passes.

The message log lives in ``agent_messages``. It is the durable record behind duplicate
detection, history, and rate limits, so a restarted process still refuses a replayed message
id. This module stores and checks state. It does not decide who may send; the bus does.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from ..clock import format_iso, parse_iso
from ..errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from ..persistence.database import SqliteDatabase

MAX_PARTICIPANTS = 16
DEFAULT_MAX_TURNS = 12
MAX_TURNS_LIMIT = 200
_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.:")


@dataclass(frozen=True, slots=True)
class Conversation:
    conversation_id: str
    created_by: str
    participants: tuple[str, ...]
    max_turns: int
    turns_used: int
    status: str
    deadline_at: str | None
    close_reason: str | None
    mission_id: str | None
    trace_id: str | None
    created_at: str

    @property
    def turns_left(self) -> int:
        return max(0, self.max_turns - self.turns_used)

    def includes(self, agent_id: str) -> bool:
        return agent_id in self.participants


def _check_id(value: str, field_name: str) -> str:
    if not value or len(value) > 128 or not set(value) <= _ID_CHARS:
        raise ValidationError(
            f"{field_name} must be 1-128 characters of letters, digits, -_.:",
            details={"field": field_name},
        )
    return value


def _row_to_conversation(row: Any) -> Conversation:
    return Conversation(
        conversation_id=row["conversation_id"],
        created_by=row["created_by"],
        participants=tuple(json.loads(row["participants"])),
        max_turns=int(row["max_turns"]),
        turns_used=int(row["turns_used"]),
        status=row["status"],
        deadline_at=row["deadline_at"],
        close_reason=row["close_reason"],
        mission_id=row["mission_id"],
        trace_id=row["trace_id"],
        created_at=row["created_at"],
    )


class ConversationStore:
    """Conversation and message persistence in the shared SQLite database."""

    def __init__(self, db: SqliteDatabase, *, now: Callable[[], str]) -> None:
        self._db = db
        self._now = now

    # ------------------------------------------------------------ conversations
    def create(
        self,
        *,
        created_by: str,
        participants: Iterable[str],
        max_turns: int = DEFAULT_MAX_TURNS,
        deadline_at: str | None = None,
        mission_id: str | None = None,
        trace_id: str | None = None,
        conversation_id: str | None = None,
    ) -> Conversation:
        members = tuple(participants)
        unique = tuple(sorted(set(members)))
        if len(unique) != len(members):
            raise ValidationError("participants must be distinct")
        if not 2 <= len(unique) <= MAX_PARTICIPANTS:
            raise ValidationError(
                f"a conversation needs 2 to {MAX_PARTICIPANTS} participants",
                details={"count": len(unique)},
            )
        for agent_id in unique:
            _check_id(agent_id, "participant")
        if not 1 <= max_turns <= MAX_TURNS_LIMIT:
            raise ValidationError(f"max_turns must be 1..{MAX_TURNS_LIMIT}")
        if deadline_at is not None:
            # Stored in the canonical format so SQL comparisons with the clock are exact.
            deadline_at = format_iso(parse_iso(deadline_at))
            if deadline_at <= self._now():
                raise ValidationError("deadline_at must be in the future")
        cid = conversation_id or f"conv_{uuid.uuid4().hex[:16]}"
        _check_id(cid, "conversation_id")
        now = self._now()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO agent_conversations (conversation_id, mission_id, created_by, "
                "participants, max_turns, turns_used, status, deadline_at, trace_id, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, 'open', ?, ?, ?, ?)",
                (
                    cid,
                    mission_id,
                    created_by,
                    json.dumps(list(unique)),
                    max_turns,
                    deadline_at,
                    trace_id,
                    now,
                    now,
                ),
            )
        return self.get(cid)

    def get(self, conversation_id: str) -> Conversation:
        row = self._db.query_one(
            "SELECT * FROM agent_conversations WHERE conversation_id = ?", (conversation_id,)
        )
        if row is None:
            raise NotFoundError(
                "conversation not found", details={"conversation_id": conversation_id}
            )
        return _row_to_conversation(row)

    def close(self, conversation_id: str, *, reason: str) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE agent_conversations SET status = 'closed', close_reason = ?, "
                "updated_at = ? WHERE conversation_id = ? AND status = 'open'",
                (reason, self._now(), conversation_id),
            )
            return cursor.rowcount == 1

    def spend_turn(self, conversation_id: str) -> Conversation:
        """Spend one turn, atomically, or raise ``ConflictError`` with the reason it cannot."""
        now = self._now()
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE agent_conversations SET turns_used = turns_used + 1, updated_at = ? "
                "WHERE conversation_id = ? AND status = 'open' AND turns_used < max_turns "
                "AND (deadline_at IS NULL OR deadline_at > ?)",
                (now, conversation_id, now),
            )
            spent = cursor.rowcount == 1
        if spent:
            return self.get(conversation_id)
        current = self.get(conversation_id)
        if current.status != "open":
            reason = "conversation_closed"
        elif current.turns_used >= current.max_turns:
            reason = "turn_budget_exhausted"
        else:
            reason = "conversation_expired"
        raise ConflictError(
            "conversation cannot take another message",
            details={"conversation_id": conversation_id, "reason": reason},
        )

    # ----------------------------------------------------------------- messages
    def lookup(self, message_id: str) -> dict[str, Any] | None:
        row = self._db.query_one(
            "SELECT message_id, sender_id, status, reply_json FROM agent_messages "
            "WHERE message_id = ?",
            (message_id,),
        )
        return None if row is None else dict(row)

    def record(
        self,
        *,
        message_id: str,
        conversation_id: str | None,
        sender_id: str,
        recipient_id: str,
        message_type: str,
        correlation_id: str,
        payload_json: str,
        status: str,
        deadline_at: str | None,
        trace_id: str | None,
        created_at: str,
        reply_json: str | None = None,
    ) -> None:
        """Insert a message row, or update its status and reply if it already exists."""
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO agent_messages (message_id, conversation_id, sender_id, "
                "recipient_id, message_type, correlation_id, payload_json, status, reply_json, "
                "deadline_at, trace_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(message_id) DO UPDATE SET status = excluded.status, "
                "reply_json = COALESCE(excluded.reply_json, agent_messages.reply_json)",
                (
                    message_id,
                    conversation_id,
                    sender_id,
                    recipient_id,
                    message_type,
                    correlation_id,
                    payload_json,
                    status,
                    reply_json,
                    deadline_at,
                    trace_id,
                    created_at,
                ),
            )

    def sent_since(self, sender_id: str, since: str) -> int:
        """Accepted (non-denied) messages from one sender since ``since``."""
        row = self._db.query_one(
            "SELECT COUNT(*) AS n FROM agent_messages WHERE sender_id = ? AND created_at >= ? "
            "AND status != 'denied'",
            (sender_id, since),
        )
        return int(row["n"]) if row is not None else 0

    def conversation_rows(self, conversation_id: str) -> list[dict[str, Any]]:
        """Every delivered message in a conversation. Callers must check who may read it.

        Denied and expired attempts are excluded. A message that was refused never entered the
        conversation, so a participant must not see it, even one an outsider addressed here.
        """
        rows = self._db.query_all(
            "SELECT * FROM agent_messages WHERE conversation_id = ? "
            "AND status NOT IN ('denied', 'expired') ORDER BY created_at, message_id",
            (conversation_id,),
        )
        return [dict(row) for row in rows]

    def visible_to(
        self, agent_id: str, *, conversation_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Messages an agent may see.

        A sender sees every attempt it made, including refused ones. A recipient sees only
        messages that were accepted for it. Refused and expired attempts never reach a recipient.
        With ``conversation_id`` the caller must be a participant, otherwise the read is refused.
        """
        if conversation_id is not None:
            conversation = self.get(conversation_id)
            if not conversation.includes(agent_id):
                raise PermissionDeniedError(
                    "agent is not a participant of this conversation",
                    details={"conversation_id": conversation_id},
                )
            return self.conversation_rows(conversation_id)
        rows = self._db.query_all(
            "SELECT * FROM agent_messages WHERE sender_id = ? "
            "OR (recipient_id = ? AND status NOT IN ('denied', 'expired')) "
            "ORDER BY created_at, message_id",
            (agent_id, agent_id),
        )
        return [dict(row) for row in rows]

    # ---------------------------------------------------------------- retention
    def prune(self, *, before: str, limit: int) -> int:
        """Delete closed conversations (with their messages) and direct messages older than
        ``before``. Open conversations are never removed. Returns the number of rows deleted.
        """
        if limit < 1:
            raise ValidationError("limit must be >= 1")
        with self._db.transaction() as conn:
            closed = [
                row["conversation_id"]
                for row in conn.execute(
                    "SELECT conversation_id FROM agent_conversations WHERE status = 'closed' "
                    "AND updated_at < ? ORDER BY updated_at LIMIT ?",
                    (before, limit),
                ).fetchall()
            ]
            deleted = 0
            for cid in closed:
                deleted += conn.execute(
                    "DELETE FROM agent_messages WHERE conversation_id = ?", (cid,)
                ).rowcount
                deleted += conn.execute(
                    "DELETE FROM agent_conversations WHERE conversation_id = ?", (cid,)
                ).rowcount
            remaining = max(0, limit - len(closed))
            if remaining:
                deleted += conn.execute(
                    "DELETE FROM agent_messages WHERE message_id IN (SELECT message_id FROM "
                    "agent_messages WHERE conversation_id IS NULL AND created_at < ? LIMIT ?)",
                    (before, remaining),
                ).rowcount
        return deleted
