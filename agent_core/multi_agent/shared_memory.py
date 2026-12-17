"""Namespaced shared memory for agents collaborating on a mission.

This is a thin layer over :class:`agent_core.memory.service.MemoryService`:
the records, versioning, conflict policy, TTL, and retention all stay there.
What this layer adds:

* **Namespaces** with an explicit member list. Only members may publish or
  read through the hub.
* **Attribution.** ``MemoryService`` only lets an operator create ``SHARED``
  records, so the hub writes as the operator and records the real publisher
  in ``shared_memory_entries.written_by``.

Limitation (documented in docs/MULTI_AGENT_ARCHITECTURE.md): ``MemoryService``
lets any agent read a ``SHARED`` record by id. Namespace membership is enforced
by this hub's API, not by the memory service, so code that calls
``MemoryService.get`` directly bypasses it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from ..errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from ..memory.permissions import MemoryActor
from ..memory.service import MemoryService
from ..models import MemoryScope, MemoryStatus
from ..persistence.database import SqliteDatabase

MAX_NAMESPACE_LENGTH = 64


@dataclass(frozen=True, slots=True)
class SharedEntry:
    namespace: str
    memory_id: str
    written_by: str
    content: str
    key: str | None
    version: int


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def namespace_read_gate(db: SqliteDatabase) -> Callable[[str, str], bool]:
    """Build the gate ``MemoryService`` consults for SHARED records.

    A record published through a namespace is readable only by that namespace's
    members. A SHARED record with no namespace binding is not restricted here.
    Membership is read from the database on each call, so revocation applies
    immediately.
    """

    def allowed(memory_id: str, agent_id: str) -> bool:
        bindings = db.query_all(
            "SELECT namespace FROM shared_memory_entries WHERE memory_id = ?", (memory_id,)
        )
        for binding in bindings:
            member = db.query_one(
                "SELECT 1 FROM shared_memory_members WHERE namespace = ? AND agent_id = ?",
                (binding["namespace"], agent_id),
            )
            if member is None:
                return False
        return True

    return allowed


class SharedMemoryHub:
    def __init__(self, db: SqliteDatabase, memory: MemoryService) -> None:
        self._db = db
        self._memory = memory

    # -- namespaces -------------------------------------------------------
    @staticmethod
    def _validate_namespace(namespace: str) -> str:
        if not namespace or len(namespace) > MAX_NAMESPACE_LENGTH:
            raise ValidationError(
                f"namespace must be 1-{MAX_NAMESPACE_LENGTH} characters",
            )
        if not all(ch.isalnum() or ch in "-_.:" for ch in namespace):
            raise ValidationError("namespace may contain only letters, digits, -_.:")
        return namespace

    def create_namespace(
        self, namespace: str, *, owner_agent_id: str, members: Iterable[str] = ()
    ) -> None:
        namespace = self._validate_namespace(namespace)
        if not owner_agent_id.strip():
            raise ValidationError("owner_agent_id must be non-empty")
        member_set = {owner_agent_id, *members}
        try:
            with self._db.transaction() as conn:
                conn.execute(
                    "INSERT INTO shared_memory_namespaces (namespace, owner_agent_id, created_at) "
                    "VALUES (?, ?, ?)",
                    (namespace, owner_agent_id, _now()),
                )
                for agent_id in sorted(member_set):
                    conn.execute(
                        "INSERT INTO shared_memory_members (namespace, agent_id) VALUES (?, ?)",
                        (namespace, agent_id),
                    )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(
                "namespace already exists", details={"namespace": namespace}
            ) from exc

    def _require_member(self, namespace: str, agent_id: str) -> None:
        exists = self._db.query_one(
            "SELECT 1 FROM shared_memory_namespaces WHERE namespace = ?", (namespace,)
        )
        if exists is None:
            raise NotFoundError("namespace not found", details={"namespace": namespace})
        row = self._db.query_one(
            "SELECT 1 FROM shared_memory_members WHERE namespace = ? AND agent_id = ?",
            (namespace, agent_id),
        )
        if row is None:
            raise PermissionDeniedError(
                "agent is not a member of this namespace",
                details={"namespace": namespace, "agent_id": agent_id, "reason": "not_member"},
            )

    # -- publish / read ---------------------------------------------------
    def publish(
        self,
        namespace: str,
        *,
        writer_agent_id: str,
        content: str,
        key: str | None = None,
        kind: str = "finding",
        on_conflict: str = "supersede",
        trace_id: str | None = None,
    ) -> SharedEntry:
        self._require_member(namespace, writer_agent_id)
        result = self._memory.remember(
            agent_id=writer_agent_id,
            content=content,
            actor=MemoryActor(agent_id=None, is_operator=True),
            kind=kind,
            scope=MemoryScope.SHARED,
            key=key,
            source="shared_memory",
            on_conflict=on_conflict,
            trace_id=trace_id,
        )
        record = result.record
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO shared_memory_entries "
                "(namespace, memory_id, written_by, trace_id, created_at) VALUES (?, ?, ?, ?, ?)",
                (namespace, record.id, writer_agent_id, trace_id, _now()),
            )
        return SharedEntry(
            namespace=namespace,
            memory_id=record.id,
            written_by=writer_agent_id,
            content=record.content,
            key=record.key,
            version=record.version,
        )

    def read(self, namespace: str, *, reader_agent_id: str) -> list[SharedEntry]:
        """Active entries in the namespace, read as the reader (memory policy applies)."""
        self._require_member(namespace, reader_agent_id)
        rows = self._db.query_all(
            "SELECT memory_id, written_by FROM shared_memory_entries WHERE namespace = ? "
            "ORDER BY created_at, memory_id",
            (namespace,),
        )
        entries: list[SharedEntry] = []
        for row in rows:
            record = self._memory.get(row["memory_id"], actor=MemoryActor.agent(reader_agent_id))
            if record.status is not MemoryStatus.ACTIVE:
                continue
            entries.append(
                SharedEntry(
                    namespace=namespace,
                    memory_id=record.id,
                    written_by=row["written_by"],
                    content=record.content,
                    key=record.key,
                    version=record.version,
                )
            )
        return entries
