"""Explicit access decisions for memory records.

The rules are pure and total: every read, write and delete is decided here,
never by an implicit query filter alone.

* The owning agent reads and writes its own ``agent``- and ``session``-scoped
  records; a ``session``-scoped record is visible only inside its session.
* ``shared`` records are readable by every agent and writable only by an
  operator.
* An operator may read, write and delete any record.
* An agent may only create records it owns, and never ``shared`` ones.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ..errors import PermissionDeniedError
from ..models import MemoryRecord, MemoryScope


class MemoryAction(StrEnum):
    CREATE = "create"
    READ = "read"
    WRITE = "write"
    DELETE = "delete"


@dataclass(frozen=True, slots=True)
class MemoryActor:
    """Who is accessing memory: an agent (optionally inside a session) or an operator."""

    agent_id: str | None
    is_operator: bool = False
    session_id: str | None = None

    @classmethod
    def agent(cls, agent_id: str, *, session_id: str | None = None) -> MemoryActor:
        return cls(agent_id=agent_id, is_operator=False, session_id=session_id)

    @classmethod
    def operator(cls) -> MemoryActor:
        return cls(agent_id=None, is_operator=True)


def _denied(
    record: MemoryRecord, actor: MemoryActor, action: MemoryAction, reason: str
) -> PermissionDeniedError:
    return PermissionDeniedError(
        f"memory {action.value} denied: {reason}",
        details={
            "memory_id": record.id,
            "action": action.value,
            "scope": record.scope.value,
            "owner_agent_id": record.agent_id,
            "actor_agent_id": actor.agent_id,
            "reason": reason,
        },
    )


def check_memory_access(record: MemoryRecord, actor: MemoryActor, action: MemoryAction) -> None:
    """Raise :class:`PermissionDeniedError` when ``actor`` may not perform ``action``."""
    if actor.is_operator:
        return
    if action is MemoryAction.CREATE:
        # Creation is decided by the service (owner + scope rules); a record
        # does not exist yet, so there is nothing to check here.
        return
    if not actor.agent_id:
        raise _denied(record, actor, action, "no_agent_identity")
    if action is MemoryAction.READ:
        if record.scope is MemoryScope.SHARED:
            return
        if record.agent_id != actor.agent_id:
            raise _denied(record, actor, action, "not_owner")
        if record.scope is MemoryScope.SESSION and actor.session_id != record.session_id:
            raise _denied(record, actor, action, "session_mismatch")
        return
    if record.scope is MemoryScope.SHARED:
        raise _denied(record, actor, action, "shared_requires_operator")
    if record.agent_id != actor.agent_id:
        raise _denied(record, actor, action, "not_owner")


def can_read(record: MemoryRecord, actor: MemoryActor) -> bool:
    """Non-raising form of :func:`check_memory_access` for ``READ``."""
    try:
        check_memory_access(record, actor, MemoryAction.READ)
    except PermissionDeniedError:
        return False
    return True


__all__ = ["MemoryAction", "MemoryActor", "can_read", "check_memory_access"]
