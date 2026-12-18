"""Namespaced shared memory for agents collaborating on a mission.

A thin layer over :class:`agent_core.memory.service.MemoryService`. Records,
TTL, and retention stay there. This layer adds:

* **Namespaces** with explicit membership and a role per member:
  ``reader`` (read), ``writer`` (read, publish), ``admin`` (read, publish,
  delete any entry, manage members). The namespace owner is an admin.
* **One active entry per key** per namespace, enforced by a unique index.
  Publishing to an existing key is a versioned update (compare-and-swap on
  ``expected_version``) or a ``ConflictError`` when ``on_conflict="error"``.
* **Attribution.** ``MemoryService`` only lets an operator create SHARED
  records, so the hub writes as the operator and records the real publisher
  in ``shared_memory_entries.written_by``.
* **Audit events** for namespace, publish, conflict, delete, member, and denial.

Read access to a namespace-bound SHARED record goes through
:func:`namespace_read_gate`, which ``MemoryService`` consults on every read and
search. Generic SHARED records (no namespace binding) keep the existing global
scope: any agent may read them by ID. That is a deliberate, documented exception,
not a namespace. Shared team data should be published through a namespace.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ..errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from ..events.contracts import Event, EventType
from ..memory.permissions import MemoryActor
from ..memory.service import MemoryService
from ..models import MemoryScope, MemoryStatus
from ..persistence.database import SqliteDatabase

MAX_NAMESPACE_LENGTH = 64
ROLES = frozenset({"reader", "writer", "admin"})
NAMESPACE_KINDS = frozenset({"team", "mission", "task", "private"})
_WRITE_ROLES = frozenset({"writer", "admin"})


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

    A record bound to a namespace is readable by an agent only when the agent is
    a member of every namespace it is bound to. A SHARED record with no binding is
    the generic global shared scope and is not restricted here. Membership is read
    from the database on each call, so revocation applies immediately.
    """

    def allowed(memory_id: str, agent_id: str) -> bool:
        bindings = db.query_all(
            "SELECT namespace FROM shared_memory_entries WHERE memory_id = ? "
            "AND status = 'active'",
            (memory_id,),
        )
        # No binding: a generic SHARED record (the global shared scope that every agent
        # may read, as before). Namespace membership only restricts bound records.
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
    def __init__(self, db: SqliteDatabase, memory: MemoryService, *, events: Any | None = None):
        self._db = db
        self._memory = memory
        self._events = events

    def _emit(
        self, event_type: str, namespace: str, payload: dict[str, Any], trace_id: str | None = None
    ) -> None:
        if self._events is None:
            return
        self._events.emit(
            Event(
                event_type=event_type,
                aggregate_type="shared_memory",
                aggregate_id=namespace,
                payload=payload,
                trace_id=trace_id,
            )
        )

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
        self,
        namespace: str,
        *,
        owner_agent_id: str,
        members: Iterable[str] = (),
        readers: Iterable[str] = (),
        kind: str = "team",
        scope_id: str | None = None,
        trace_id: str | None = None,
    ) -> None:
        """Create a namespace. ``members`` are writers; ``readers`` are read-only."""
        namespace = self._validate_namespace(namespace)
        if not owner_agent_id.strip():
            raise ValidationError("owner_agent_id must be non-empty")
        if kind not in NAMESPACE_KINDS:
            raise ValidationError(
                "kind is not allowed", details={"allowed": sorted(NAMESPACE_KINDS)}
            )
        roles: dict[str, str] = {owner_agent_id: "admin"}
        for agent_id in members:
            roles.setdefault(agent_id, "writer")
        for agent_id in readers:
            roles.setdefault(agent_id, "reader")
        try:
            with self._db.transaction() as conn:
                conn.execute(
                    "INSERT INTO shared_memory_namespaces (namespace, owner_agent_id, created_at, "
                    "kind, scope_id) VALUES (?, ?, ?, ?, ?)",
                    (namespace, owner_agent_id, _now(), kind, scope_id),
                )
                for agent_id, role in sorted(roles.items()):
                    conn.execute(
                        "INSERT INTO shared_memory_members (namespace, agent_id, role) "
                        "VALUES (?, ?, ?)",
                        (namespace, agent_id, role),
                    )
                self._emit(
                    EventType.SHARED_MEMORY_NAMESPACE_CREATED,
                    namespace,
                    {"owner_agent_id": owner_agent_id, "kind": kind, "members": roles},
                    trace_id,
                )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(
                "namespace already exists", details={"namespace": namespace}
            ) from exc

    def _role(self, namespace: str, agent_id: str) -> str | None:
        row = self._db.query_one(
            "SELECT role FROM shared_memory_members WHERE namespace = ? AND agent_id = ?",
            (namespace, agent_id),
        )
        return None if row is None else str(row["role"])

    def _require(
        self,
        namespace: str,
        agent_id: str,
        allowed: frozenset[str],
        action: str,
        trace_id: str | None = None,
    ) -> str:
        if (
            self._db.query_one(
                "SELECT 1 FROM shared_memory_namespaces WHERE namespace = ?", (namespace,)
            )
            is None
        ):
            raise NotFoundError("namespace not found", details={"namespace": namespace})
        role = self._role(namespace, agent_id)
        if role is None or role not in allowed:
            reason = "not_member" if role is None else "insufficient_role"
            self._emit(
                EventType.SHARED_MEMORY_ACCESS_DENIED,
                namespace,
                {"agent_id": agent_id, "action": action, "reason": reason},
                trace_id,
            )
            raise PermissionDeniedError(
                "agent may not perform this action in the namespace",
                details={
                    "namespace": namespace,
                    "agent_id": agent_id,
                    "action": action,
                    "reason": reason,
                },
            )
        return role

    def set_member(
        self,
        namespace: str,
        *,
        agent_id: str,
        role: str,
        actor_agent_id: str,
        trace_id: str | None = None,
    ) -> None:
        if role not in ROLES:
            raise ValidationError("role is not allowed", details={"allowed": sorted(ROLES)})
        self._require(namespace, actor_agent_id, frozenset({"admin"}), "manage_members", trace_id)
        owner = self._db.query_one(
            "SELECT owner_agent_id FROM shared_memory_namespaces WHERE namespace = ?",
            (namespace,),
        )
        if owner is not None and owner["owner_agent_id"] == agent_id and role != "admin":
            raise ValidationError("the namespace owner must remain an admin")
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO shared_memory_members (namespace, agent_id, role) VALUES (?, ?, ?) "
                "ON CONFLICT(namespace, agent_id) DO UPDATE SET role = excluded.role",
                (namespace, agent_id, role),
            )
            self._emit(
                EventType.SHARED_MEMORY_MEMBER_CHANGED,
                namespace,
                {"agent_id": agent_id, "role": role, "by": actor_agent_id},
                trace_id,
            )

    def remove_member(
        self, namespace: str, *, agent_id: str, actor_agent_id: str, trace_id: str | None = None
    ) -> None:
        self._require(namespace, actor_agent_id, frozenset({"admin"}), "manage_members", trace_id)
        owner = self._db.query_one(
            "SELECT owner_agent_id FROM shared_memory_namespaces WHERE namespace = ?",
            (namespace,),
        )
        if owner is not None and owner["owner_agent_id"] == agent_id:
            raise ValidationError("the namespace owner cannot be removed")
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM shared_memory_members WHERE namespace = ? AND agent_id = ?",
                (namespace, agent_id),
            )
            self._emit(
                EventType.SHARED_MEMORY_MEMBER_CHANGED,
                namespace,
                {"agent_id": agent_id, "role": None, "by": actor_agent_id},
                trace_id,
            )

    # -- publish / read / delete -------------------------------------------
    def publish(
        self,
        namespace: str,
        *,
        writer_agent_id: str,
        content: str,
        key: str | None = None,
        kind: str = "finding",
        on_conflict: str = "supersede",
        expected_version: int | None = None,
        trace_id: str | None = None,
    ) -> SharedEntry:
        """Publish an entry. Keys are unique per namespace.

        * New key: a new record is created and bound to the namespace.
        * Existing key, ``on_conflict="supersede"``: the record is updated in
          place (version + 1). If ``expected_version`` is given and differs from
          the stored version, ``ConflictError`` is raised, so a stale writer
          cannot overwrite a newer one.
        * Existing key, ``on_conflict="error"``: ``ConflictError``.

        Conflict and denial events are committed before the error is raised.
        """
        if on_conflict not in {"supersede", "error"}:
            raise ValidationError("on_conflict must be 'supersede' or 'error'")
        if expected_version is not None and (
            isinstance(expected_version, bool) or not isinstance(expected_version, int)
        ):
            raise ValidationError("expected_version must be an integer")
        # Denials are raised before the write transaction so their audit event survives.
        self._require(namespace, writer_agent_id, _WRITE_ROLES, "publish", trace_id)
        with self._db.transaction() as conn:
            outcome = self._publish_locked(
                conn,
                namespace,
                writer_agent_id=writer_agent_id,
                content=content,
                key=key,
                kind=kind,
                on_conflict=on_conflict,
                expected_version=expected_version,
                trace_id=trace_id,
            )
        if isinstance(outcome, ConflictError):
            raise outcome
        return outcome

    def _publish_locked(
        self,
        conn: sqlite3.Connection,
        namespace: str,
        *,
        writer_agent_id: str,
        content: str,
        key: str | None,
        kind: str,
        on_conflict: str,
        expected_version: int | None,
        trace_id: str | None,
    ) -> SharedEntry | ConflictError:
        operator = MemoryActor.operator()
        current = None
        if key is not None:
            current = conn.execute(
                "SELECT memory_id, written_by FROM shared_memory_entries WHERE namespace = ? "
                "AND key = ? AND status = 'active'",
                (namespace, key),
            ).fetchone()
        if current is None:
            if expected_version is not None:
                return ConflictError(
                    "expected_version given for a key that does not exist",
                    details={"namespace": namespace, "key": key},
                )
            result = self._memory.remember(
                agent_id=writer_agent_id,
                content=content,
                actor=operator,
                kind=kind,
                scope=MemoryScope.SHARED,
                key=key,
                source="shared_memory",
                on_conflict="supersede",
                trace_id=trace_id,
            )
            record = result.record
            conn.execute(
                "INSERT INTO shared_memory_entries (namespace, memory_id, written_by, "
                "trace_id, created_at, key, status) VALUES (?, ?, ?, ?, ?, ?, 'active')",
                (namespace, record.id, writer_agent_id, trace_id, _now(), key),
            )
            self._emit(
                EventType.SHARED_MEMORY_PUBLISHED,
                namespace,
                {
                    "memory_id": record.id,
                    "key": key,
                    "version": record.version,
                    "written_by": writer_agent_id,
                    "created": True,
                },
                trace_id,
            )
            return SharedEntry(
                namespace=namespace,
                memory_id=record.id,
                written_by=writer_agent_id,
                content=record.content,
                key=record.key,
                version=record.version,
            )
        memory_id = str(current["memory_id"])
        previous_writer = str(current["written_by"])
        existing = self._memory.get(memory_id, actor=operator)
        if on_conflict == "error":
            self._emit(
                EventType.SHARED_MEMORY_CONFLICT_RESOLVED,
                namespace,
                {
                    "memory_id": memory_id,
                    "key": key,
                    "resolution": "rejected",
                    "stored_version": existing.version,
                    "by": writer_agent_id,
                },
                trace_id,
            )
            return ConflictError(
                "key already has an active entry in this namespace",
                details={"namespace": namespace, "key": key, "version": existing.version},
            )
        if expected_version is not None and expected_version != existing.version:
            self._emit(
                EventType.SHARED_MEMORY_CONFLICT_RESOLVED,
                namespace,
                {
                    "memory_id": memory_id,
                    "key": key,
                    "resolution": "stale_rejected",
                    "stored_version": existing.version,
                    "expected_version": expected_version,
                    "by": writer_agent_id,
                },
                trace_id,
            )
            return ConflictError(
                "entry changed since it was read",
                details={
                    "namespace": namespace,
                    "key": key,
                    "expected_version": expected_version,
                    "stored_version": existing.version,
                },
            )
        updated = self._memory.update(
            memory_id,
            expected_version=existing.version,
            actor=operator,
            content=content,
            trace_id=trace_id,
        )
        conn.execute(
            "UPDATE shared_memory_entries SET written_by = ?, trace_id = ? "
            "WHERE namespace = ? AND memory_id = ?",
            (writer_agent_id, trace_id, namespace, memory_id),
        )
        self._emit(
            EventType.SHARED_MEMORY_CONFLICT_RESOLVED,
            namespace,
            {
                "memory_id": memory_id,
                "key": key,
                "resolution": "superseded",
                "previous_version": existing.version,
                "version": updated.version,
                "previous_written_by": previous_writer,
                "by": writer_agent_id,
            },
            trace_id,
        )
        return SharedEntry(
            namespace=namespace,
            memory_id=memory_id,
            written_by=writer_agent_id,
            content=updated.content,
            key=updated.key,
            version=updated.version,
        )

    def read(self, namespace: str, *, reader_agent_id: str) -> list[SharedEntry]:
        """Active entries in the namespace, read as the reader (memory policy applies)."""
        self._require(namespace, reader_agent_id, frozenset({"reader", "writer", "admin"}), "read")
        rows = self._db.query_all(
            "SELECT memory_id, written_by FROM shared_memory_entries WHERE namespace = ? "
            "AND status = 'active' ORDER BY created_at, memory_id",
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

    # -- references -------------------------------------------------------
    def reference(self, namespace: str, memory_id: str, *, agent_id: str) -> dict[str, Any]:
        """A reference to one active entry, for a namespace member.

        A reference is a pointer, not a copy. It names the namespace, the entry, and the entry's
        version. Anyone who reads it later must still be a member, and the version must still be
        current (see :meth:`read_reference`).
        """
        namespace = self._validate_namespace(namespace)
        self._require(namespace, agent_id, frozenset({"reader", "writer", "admin"}), "reference")
        row = self._db.query_one(
            "SELECT written_by FROM shared_memory_entries WHERE namespace = ? AND memory_id = ? "
            "AND status = 'active'",
            (namespace, memory_id),
        )
        if row is None:
            raise NotFoundError("shared entry not found", details={"memory_id": memory_id})
        record = self._memory.get(memory_id, actor=MemoryActor.agent(agent_id))
        return {
            "kind": "shared_memory",
            "namespace": namespace,
            "memory_id": memory_id,
            "version": record.version,
            "written_by": row["written_by"],
        }

    def read_reference(self, reference: dict[str, Any], *, reader_agent_id: str) -> SharedEntry:
        """Read what a reference names. Membership is checked now, not when it was made.

        Raises ``PermissionDeniedError`` if the reader has left the namespace, and
        ``ConflictError`` if the entry has changed since the reference was made.
        """
        if reference.get("kind") != "shared_memory":
            raise ValidationError("not a shared-memory reference")
        namespace = self._validate_namespace(str(reference.get("namespace", "")))
        memory_id = str(reference.get("memory_id", ""))
        self._require(namespace, reader_agent_id, frozenset({"reader", "writer", "admin"}), "read")
        record = self._memory.get(memory_id, actor=MemoryActor.agent(reader_agent_id))
        active = self._db.query_one(
            "SELECT written_by FROM shared_memory_entries WHERE namespace = ? AND memory_id = ? "
            "AND status = 'active'",
            (namespace, memory_id),
        )
        if active is None or record.status is not MemoryStatus.ACTIVE:
            raise NotFoundError(
                "shared entry is no longer active", details={"memory_id": memory_id}
            )
        if record.version != reference.get("version"):
            raise ConflictError(
                "shared entry changed since the reference was made",
                details={"memory_id": memory_id},
            )
        return SharedEntry(
            namespace=namespace,
            memory_id=record.id,
            written_by=active["written_by"],
            content=record.content,
            key=record.key,
            version=record.version,
        )

    def delete(
        self,
        namespace: str,
        *,
        memory_id: str,
        actor_agent_id: str,
        trace_id: str | None = None,
    ) -> None:
        """Delete an entry. Admins may delete any entry; writers only their own."""
        row = self._db.query_one(
            "SELECT written_by, status FROM shared_memory_entries WHERE namespace = ? "
            "AND memory_id = ?",
            (namespace, memory_id),
        )
        if row is None or row["status"] != "active":
            raise NotFoundError("entry not found", details={"namespace": namespace})
        role = self._require(
            namespace, actor_agent_id, frozenset({"writer", "admin"}), "delete", trace_id
        )
        if role != "admin" and row["written_by"] != actor_agent_id:
            self._emit(
                EventType.SHARED_MEMORY_ACCESS_DENIED,
                namespace,
                {"agent_id": actor_agent_id, "action": "delete", "reason": "not_author"},
                trace_id,
            )
            raise PermissionDeniedError(
                "only the author or an admin may delete this entry",
                details={"namespace": namespace, "reason": "not_author"},
            )
        with self._db.transaction() as conn:
            self._memory.delete(memory_id, actor=MemoryActor.operator(), trace_id=trace_id)
            conn.execute(
                "UPDATE shared_memory_entries SET status = 'deleted' "
                "WHERE namespace = ? AND memory_id = ?",
                (namespace, memory_id),
            )
            self._emit(
                EventType.SHARED_MEMORY_DELETED,
                namespace,
                {"memory_id": memory_id, "by": actor_agent_id},
                trace_id,
            )
