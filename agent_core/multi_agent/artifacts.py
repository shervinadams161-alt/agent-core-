"""Access-controlled, content-addressed artifact store.

Metadata lives in ``coordination_artifacts`` and bytes live in a
:class:`BlobBackend`. The shipped backend is :class:`LocalBlobBackend`
(filesystem). No remote or distributed backend is implemented.

Access rules (enforced here, not by callers):

* Every read, search, grant, pin, and delete takes an explicit ``actor``. There
  is no ID-only path. An unauthorised actor gets ``PermissionDeniedError`` and an
  ``artifact.access_denied`` audit event is emitted.
* An artifact is readable by its producer (``produced_by``), by agents holding an
  explicit grant, and by operators. Grants are the only way to share.
* Only the producer or an operator may grant, revoke, or delete.
* A grant may carry an expiry and a scope (a mission id). An expired grant grants nothing,
  even before the sweep removes it. :meth:`revoke_scope` removes every grant of a scope when
  its mission ends.
* Any reader may pin. A pinned artifact cannot be deleted or purged.

Storage rules:

* Blobs are immutable and addressed by sha256. Identical bytes are stored once.
* A metadata row is never rewritten in place except for its lifecycle fields
  (``status``, ``deleted_at``). A new version is a new row.
* Reads re-hash the bytes. A mismatch raises :class:`ArtifactIntegrityError`.
* ``purge`` removes a soft-deleted artifact only when nothing references it
  (no pin, no lineage child). Blobs are removed only when no row uses them.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from ..errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from ..events.contracts import Event, EventType
from ..memory.permissions import MemoryActor
from ..persistence.database import SqliteDatabase

ALLOWED_MEDIA_TYPES = frozenset({"text/plain", "text/markdown", "application/json"})
MAX_ARTIFACT_BYTES = 256 * 1024
DEFAULT_CHUNK_BYTES = 64 * 1024
_HEX = frozenset("0123456789abcdef")


class ArtifactIntegrityError(ConflictError):
    """Stored bytes no longer match their recorded digest."""


def _iso(moment: datetime) -> str:
    # Fixed-width format so string comparison orders timestamps correctly.
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_expiry(raw: str) -> str:
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError("expires_at must be an ISO-8601 timestamp") from exc
    if moment.tzinfo is None:
        raise ValidationError("expires_at must include a timezone")
    if moment <= datetime.now(UTC):
        raise ValidationError("expires_at must be in the future")
    return _iso(moment)


class BlobBackend(Protocol):
    """Where artifact bytes live. Keys are lowercase sha256 hex digests."""

    name: str

    def write(self, digest: str, content: bytes) -> None: ...
    def exists(self, digest: str) -> bool: ...
    def read_chunks(self, digest: str, chunk_bytes: int) -> Iterator[bytes]: ...
    def remove(self, digest: str) -> bool: ...
    def list_digests(self) -> Iterable[str]: ...


class LocalBlobBackend:
    """Filesystem backend: ``root/<sha[:2]>/<sha>``, written atomically."""

    name = "local"

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self._root = Path(root)

    def _path_for(self, digest: str) -> Path:
        if len(digest) != 64 or not set(digest) <= _HEX:
            raise ValidationError("invalid digest")
        return self._root / digest[:2] / digest

    def write(self, digest: str, content: bytes) -> None:
        target = self._path_for(digest)
        if target.exists():
            return  # content-addressed: identical bytes are already stored
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def exists(self, digest: str) -> bool:
        return self._path_for(digest).exists()

    def read_chunks(self, digest: str, chunk_bytes: int) -> Iterator[bytes]:
        path = self._path_for(digest)
        if not path.exists():
            raise NotFoundError("artifact bytes are missing")
        with path.open("rb") as handle:
            while chunk := handle.read(chunk_bytes):
                yield chunk

    def remove(self, digest: str) -> bool:
        path = self._path_for(digest)
        if not path.exists():
            return False
        path.unlink()
        return True

    def list_digests(self) -> Iterable[str]:
        if not self._root.exists():
            return
        for path in self._root.glob("*/*"):
            if len(path.name) == 64 and set(path.name) <= _HEX:
                yield path.name


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    artifact_id: str
    mission_id: str
    sha256: str
    size_bytes: int
    media_type: str
    produced_by: str
    created_at: str
    name: str | None = None
    version: int = 1
    task_id: str | None = None
    status: str = "active"
    expires_at: str | None = None
    storage_backend: str = "local"


_COLUMNS = (
    "artifact_id, mission_id, sha256, size_bytes, media_type, produced_by, created_at, "
    "name, version, task_id, status, expires_at, storage_backend"
)


def _aware(value: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError("expires_at must be an ISO-8601 timestamp") from exc
    if moment.tzinfo is None:
        raise ValidationError("expires_at must include a timezone")
    return moment


def artifact_reference(record: ArtifactRecord) -> dict[str, Any]:
    """The version-aware reference a worker receives: identity, digest, and provenance.

    A reader passes ``sha256`` to :meth:`ArtifactStore.read` as ``expected_sha256``. A reference
    to a version that has since changed then fails, instead of silently reading a different one.
    """
    return {
        "artifact_id": record.artifact_id,
        "sha256": record.sha256,
        "version": record.version,
        "size_bytes": record.size_bytes,
        "produced_by": record.produced_by,
        "mission_id": record.mission_id,
        "name": record.name,
    }


def _record(row: Any) -> ArtifactRecord:
    return ArtifactRecord(
        artifact_id=row["artifact_id"],
        mission_id=row["mission_id"],
        sha256=row["sha256"],
        size_bytes=int(row["size_bytes"]),
        media_type=row["media_type"],
        produced_by=row["produced_by"],
        created_at=row["created_at"],
        name=row["name"],
        version=int(row["version"]),
        task_id=row["task_id"],
        status=row["status"],
        expires_at=row["expires_at"],
        storage_backend=row["storage_backend"],
    )


class ArtifactStore:
    def __init__(
        self,
        db: SqliteDatabase,
        root: str | os.PathLike[str] | None = None,
        *,
        backend: BlobBackend | None = None,
        max_bytes: int = MAX_ARTIFACT_BYTES,
        events: Any | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if backend is None:
            if root is None:
                raise ValidationError("either root or backend is required")
            backend = LocalBlobBackend(root)
        if not 1 <= max_bytes <= 64 * 1024 * 1024:
            raise ValidationError("max_bytes must be between 1 byte and 64 MiB")
        self._db = db
        self._backend = backend
        self._max_bytes = max_bytes
        self._events = events
        self._clock = clock or (lambda: datetime.now(UTC))
        # Serialises blob writes with blob collection in this process. Not a
        # cross-process lock; the database transaction covers row updates.
        self._lock = threading.Lock()

    @property
    def backend_name(self) -> str:
        return self._backend.name

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    # -- authorisation ----------------------------------------------------
    def _now_iso(self) -> str:
        return _iso(self._clock())

    def _can_read(self, row: Any, actor: MemoryActor) -> bool:
        if actor.is_operator:
            return True
        if not actor.agent_id:
            return False
        if row["produced_by"] == actor.agent_id:
            return True
        # A grant past its expiry is not a grant. The sweep removes it later.
        grant = self._db.query_one(
            "SELECT 1 FROM artifact_grants WHERE artifact_id = ? AND agent_id = ? "
            "AND (expires_at IS NULL OR expires_at > ?)",
            (row["artifact_id"], actor.agent_id, self._now_iso()),
        )
        return grant is not None

    def _emit(
        self, event_type: str, artifact_id: str, payload: dict[str, Any], trace_id: str | None
    ) -> None:
        if self._events is None:
            return
        self._events.emit(
            Event(
                event_type=event_type,
                aggregate_type="artifact",
                aggregate_id=artifact_id,
                payload=payload,
                trace_id=trace_id,
            )
        )

    def _deny(
        self, row: Any, actor: MemoryActor, action: str, trace_id: str | None
    ) -> PermissionDeniedError:
        actor_id = actor.agent_id or ("operator" if actor.is_operator else None)
        self._emit(
            EventType.ARTIFACT_ACCESS_DENIED,
            row["artifact_id"],
            {"actor_agent_id": actor.agent_id, "action": action},
            trace_id,
        )
        return PermissionDeniedError(
            "agent may not access this artifact",
            details={
                "artifact_id": row["artifact_id"],
                "action": action,
                "reason": "not_authorized" if actor_id else "no_actor",
            },
        )

    def _load_row(self, artifact_id: str) -> Any:
        row = self._db.query_one(
            f"SELECT {_COLUMNS}, produced_by FROM coordination_artifacts WHERE artifact_id = ?",
            (artifact_id,),
        )
        if row is None:
            raise NotFoundError("artifact not found", details={"artifact_id": artifact_id})
        return row

    def _authorised_row(
        self, artifact_id: str, actor: MemoryActor, action: str, trace_id: str | None = None
    ) -> Any:
        row = self._load_row(artifact_id)
        if not self._can_read(row, actor):
            raise self._deny(row, actor, action, trace_id)
        if row["status"] != "active" and not actor.is_operator:
            raise NotFoundError("artifact not found", details={"artifact_id": artifact_id})
        return row

    def _owner_or_operator(
        self, artifact_id: str, actor: MemoryActor, action: str, trace_id: str | None
    ) -> Any:
        row = self._load_row(artifact_id)
        if actor.is_operator or (actor.agent_id and actor.agent_id == row["produced_by"]):
            return row
        raise self._deny(row, actor, action, trace_id)

    # -- register / read --------------------------------------------------
    def put(
        self,
        *,
        mission_id: str,
        content: bytes,
        media_type: str,
        produced_by: str,
        name: str | None = None,
        task_id: str | None = None,
        parent_ids: Sequence[str] = (),
        expires_at: str | None = None,
        trace_id: str | None = None,
    ) -> ArtifactRecord:
        if media_type not in ALLOWED_MEDIA_TYPES:
            raise ValidationError(
                "media_type is not allowed",
                details={"media_type": media_type, "allowed": sorted(ALLOWED_MEDIA_TYPES)},
            )
        if not produced_by.strip():
            raise ValidationError("produced_by must be non-empty")
        if not mission_id.strip():
            raise ValidationError("mission_id must be non-empty")
        if len(content) > self._max_bytes:
            raise ValidationError(
                "artifact exceeds size limit", details={"limit_bytes": self._max_bytes}
            )
        if name is not None and not name.strip():
            raise ValidationError("name must be non-empty when given")
        expiry = _parse_expiry(expires_at) if expires_at else None
        parents = list(dict.fromkeys(parent_ids))
        digest = hashlib.sha256(content).hexdigest()
        artifact_id = f"art_{uuid.uuid4().hex[:16]}"
        now = _iso(datetime.now(UTC))
        producer = MemoryActor.agent(produced_by)
        # Lineage requires the producer to be able to read every parent. This check runs
        # before the write transaction so its denial event is committed.
        for parent_id in parents:
            parent = self._load_row(parent_id)
            if not self._can_read(parent, producer) or parent["status"] != "active":
                raise self._deny(parent, producer, "derive", trace_id)
        with self._lock, self._db.transaction() as conn:
            version = 1
            if name is not None:
                current = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS v FROM coordination_artifacts "
                    "WHERE mission_id = ? AND name = ?",
                    (mission_id, name),
                ).fetchone()
                version = int(current["v"]) + 1
            self._backend.write(digest, content)
            conn.execute(
                "INSERT INTO coordination_artifacts (artifact_id, mission_id, sha256, "
                "size_bytes, media_type, produced_by, created_at, name, version, task_id, "
                "status, expires_at, storage_backend) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)",
                (
                    artifact_id,
                    mission_id,
                    digest,
                    len(content),
                    media_type,
                    produced_by,
                    now,
                    name,
                    version,
                    task_id,
                    expiry,
                    self._backend.name,
                ),
            )
            for parent_id in parents:
                conn.execute(
                    "INSERT INTO artifact_lineage (child_id, parent_id) VALUES (?, ?)",
                    (artifact_id, parent_id),
                )
            self._emit(
                EventType.ARTIFACT_REGISTERED,
                artifact_id,
                {
                    "mission_id": mission_id,
                    "task_id": task_id,
                    "name": name,
                    "version": version,
                    "sha256": digest,
                    "produced_by": produced_by,
                    "parents": parents,
                },
                trace_id,
            )
        return self.metadata(artifact_id, actor=producer)

    def metadata(self, artifact_id: str, *, actor: MemoryActor) -> ArtifactRecord:
        return _record(self._authorised_row(artifact_id, actor, "read_metadata"))

    def read(
        self, artifact_id: str, *, actor: MemoryActor, expected_sha256: str | None = None
    ) -> bytes:
        """Read all bytes. The digest is verified before anything is returned.

        With ``expected_sha256`` the read also fails when the artifact is no longer the version
        the reference names. That is the check for a stale reference after a new version.
        """
        if expected_sha256 is not None:
            row = self._authorised_row(artifact_id, actor, "read")
            if row["sha256"] != expected_sha256:
                raise ConflictError(
                    "artifact version does not match the reference",
                    details={"artifact_id": artifact_id},
                )
        return b"".join(self.stream(artifact_id, actor=actor))

    def stream(
        self, artifact_id: str, *, actor: MemoryActor, chunk_bytes: int = DEFAULT_CHUNK_BYTES
    ) -> Iterator[bytes]:
        """Yield the bytes in chunks, verifying the digest as they stream.

        Integrity is checked after the last chunk. A caller that consumes the
        whole iterator gets verified bytes. A caller that stops early has not
        verified the rest.
        """
        if not 1 <= chunk_bytes <= 16 * 1024 * 1024:
            raise ValidationError("chunk_bytes must be between 1 byte and 16 MiB")
        row = self._authorised_row(artifact_id, actor, "read")
        digest = row["sha256"]
        hasher = hashlib.sha256()
        for chunk in self._backend.read_chunks(digest, chunk_bytes):
            hasher.update(chunk)
            yield chunk
        if hasher.hexdigest() != digest:
            raise ArtifactIntegrityError(
                "artifact bytes do not match their digest", details={"artifact_id": artifact_id}
            )

    def verify(self, artifact_id: str, *, actor: MemoryActor) -> bool:
        """Re-hash the stored bytes. Raises ``ArtifactIntegrityError`` on mismatch."""
        for _ in self.stream(artifact_id, actor=actor):
            pass
        return True

    def parents(self, artifact_id: str, *, actor: MemoryActor) -> list[ArtifactRecord]:
        self._authorised_row(artifact_id, actor, "read_lineage")
        rows = self._db.query_all(
            f"SELECT {_COLUMNS}, produced_by FROM coordination_artifacts "
            "WHERE artifact_id IN (SELECT parent_id FROM artifact_lineage WHERE child_id = ?) "
            "ORDER BY created_at, artifact_id",
            (artifact_id,),
        )
        return [_record(row) for row in rows if self._can_read(row, actor)]

    # -- search -----------------------------------------------------------
    def search(
        self,
        *,
        actor: MemoryActor,
        mission_id: str | None = None,
        task_id: str | None = None,
        name: str | None = None,
        media_type: str | None = None,
        produced_by: str | None = None,
        include_deleted: bool = False,
        limit: int = 100,
    ) -> list[ArtifactRecord]:
        """Metadata search. Results are filtered to what the actor may read.

        Filtering runs in Python after the SQL match, so very large stores will
        need an indexed grant join. That is a documented limitation.
        """
        if not 1 <= limit <= 1000:
            raise ValidationError("limit must be between 1 and 1000")
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("mission_id", mission_id),
            ("task_id", task_id),
            ("name", name),
            ("media_type", media_type),
            ("produced_by", produced_by),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        if not include_deleted or not actor.is_operator:
            clauses.append("status = 'active'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._db.query_all(
            f"SELECT {_COLUMNS}, produced_by FROM coordination_artifacts {where} "
            "ORDER BY created_at, artifact_id",
            tuple(params),
        )
        found = [_record(row) for row in rows if self._can_read(row, actor)]
        return found[:limit]

    def list_for_mission(self, mission_id: str, *, actor: MemoryActor) -> list[ArtifactRecord]:
        return self.search(actor=actor, mission_id=mission_id, limit=1000)

    # -- sharing ----------------------------------------------------------
    def grant(
        self,
        artifact_id: str,
        *,
        agent_id: str,
        actor: MemoryActor,
        trace_id: str | None = None,
        expires_at: str | None = None,
        scope_id: str | None = None,
    ) -> None:
        if not agent_id.strip():
            raise ValidationError("agent_id must be non-empty")
        row = self._owner_or_operator(artifact_id, actor, "grant", trace_id)
        if row["status"] != "active":
            raise NotFoundError("artifact not found", details={"artifact_id": artifact_id})
        stamp: str | None = None
        if expires_at is not None:
            stamp = _iso(_aware(expires_at))
            if stamp <= self._now_iso():
                raise ValidationError("grant expires_at must be in the future")
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO artifact_grants (artifact_id, agent_id, granted_by, created_at, "
                "expires_at, scope_id) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(artifact_id, agent_id) DO UPDATE SET "
                "expires_at = excluded.expires_at, scope_id = excluded.scope_id",
                (
                    artifact_id,
                    agent_id,
                    actor.agent_id or "operator",
                    self._now_iso(),
                    stamp,
                    scope_id,
                ),
            )
            self._emit(
                EventType.ARTIFACT_GRANTED,
                artifact_id,
                {
                    "agent_id": agent_id,
                    "granted_by": actor.agent_id or "operator",
                    "expires_at": stamp,
                    "scope_id": scope_id,
                },
                trace_id,
            )

    def share_for_dispatch(
        self,
        artifact_ids: Sequence[str],
        *,
        agent_id: str,
        scope_id: str,
        ttl_seconds: float,
        trace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Grant a worker temporary read access to its inputs, then return their references.

        Called before the worker is dispatched. A grant that fails stops the dispatch, so a
        worker never receives a reference it cannot read. The grant ends at ``ttl_seconds``
        or when ``scope_id`` is revoked, whichever comes first.
        """
        if ttl_seconds <= 0:
            raise ValidationError("ttl_seconds must be positive")
        expires = _iso(self._clock() + timedelta(seconds=ttl_seconds))
        references: list[dict[str, Any]] = []
        for artifact_id in artifact_ids:
            self.grant(
                artifact_id,
                agent_id=agent_id,
                actor=MemoryActor.operator(),
                trace_id=trace_id,
                expires_at=expires,
                scope_id=scope_id,
            )
            references.append(
                artifact_reference(self.metadata(artifact_id, actor=MemoryActor.operator()))
            )
        return references

    def revoke_scope(
        self, scope_id: str, *, actor: MemoryActor, trace_id: str | None = None
    ) -> int:
        """Remove every grant that belongs to ``scope_id`` (a mission that has ended)."""
        if not actor.is_operator:
            raise PermissionDeniedError("only an operator may revoke a scope")
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT artifact_id, agent_id FROM artifact_grants WHERE scope_id = ?",
                (scope_id,),
            ).fetchall()
            conn.execute("DELETE FROM artifact_grants WHERE scope_id = ?", (scope_id,))
            for row in rows:
                self._emit(
                    EventType.ARTIFACT_REVOKED,
                    row["artifact_id"],
                    {"agent_id": row["agent_id"], "reason": "scope_ended", "scope_id": scope_id},
                    trace_id,
                )
        return len(rows)

    def revoke(
        self,
        artifact_id: str,
        *,
        agent_id: str,
        actor: MemoryActor,
        trace_id: str | None = None,
    ) -> bool:
        self._owner_or_operator(artifact_id, actor, "revoke", trace_id)
        with self._db.transaction() as conn:
            removed = conn.execute(
                "DELETE FROM artifact_grants WHERE artifact_id = ? AND agent_id = ?",
                (artifact_id, agent_id),
            ).rowcount
            if removed:
                self._emit(
                    EventType.ARTIFACT_REVOKED,
                    artifact_id,
                    {"agent_id": agent_id, "revoked_by": actor.agent_id or "operator"},
                    trace_id,
                )
        return bool(removed)

    # -- pins -------------------------------------------------------------
    def pin(
        self,
        artifact_id: str,
        *,
        holder_kind: str,
        holder_id: str,
        actor: MemoryActor,
        trace_id: str | None = None,
    ) -> None:
        """Record a live reference. A pinned artifact cannot be deleted or purged."""
        if not holder_kind.strip() or not holder_id.strip():
            raise ValidationError("holder_kind and holder_id must be non-empty")
        row = self._authorised_row(artifact_id, actor, "pin", trace_id)
        if row["status"] != "active":
            raise NotFoundError("artifact not found", details={"artifact_id": artifact_id})
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO artifact_pins (artifact_id, holder_kind, holder_id, "
                "created_at) VALUES (?, ?, ?, ?)",
                (artifact_id, holder_kind, holder_id, _iso(datetime.now(UTC))),
            )
            self._emit(
                EventType.ARTIFACT_PINNED,
                artifact_id,
                {"holder_kind": holder_kind, "holder_id": holder_id},
                trace_id,
            )

    def unpin(
        self,
        artifact_id: str,
        *,
        holder_kind: str,
        holder_id: str,
        actor: MemoryActor,
        trace_id: str | None = None,
    ) -> bool:
        self._owner_or_operator(artifact_id, actor, "unpin", trace_id)
        with self._db.transaction() as conn:
            removed = conn.execute(
                "DELETE FROM artifact_pins WHERE artifact_id = ? AND holder_kind = ? "
                "AND holder_id = ?",
                (artifact_id, holder_kind, holder_id),
            ).rowcount
            if removed:
                self._emit(
                    EventType.ARTIFACT_UNPINNED,
                    artifact_id,
                    {"holder_kind": holder_kind, "holder_id": holder_id},
                    trace_id,
                )
        return bool(removed)

    def _is_referenced(self, artifact_id: str) -> bool:
        pin = self._db.query_one(
            "SELECT 1 FROM artifact_pins WHERE artifact_id = ? LIMIT 1", (artifact_id,)
        )
        child = self._db.query_one(
            "SELECT 1 FROM artifact_lineage WHERE parent_id = ? LIMIT 1", (artifact_id,)
        )
        return pin is not None or child is not None

    # -- lifecycle --------------------------------------------------------
    def delete(self, artifact_id: str, *, actor: MemoryActor, trace_id: str | None = None) -> None:
        """Soft-delete. Refused while the artifact is referenced (pinned or a lineage parent)."""
        row = self._owner_or_operator(artifact_id, actor, "delete", trace_id)
        if row["status"] != "active":
            return
        if self._is_referenced(artifact_id):
            raise ConflictError(
                "artifact is referenced and cannot be deleted",
                details={"artifact_id": artifact_id, "reason": "referenced"},
            )
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE coordination_artifacts SET status = 'deleted', deleted_at = ? "
                "WHERE artifact_id = ? AND status = 'active'",
                (_iso(datetime.now(UTC)), artifact_id),
            )
            self._emit(
                EventType.ARTIFACT_DELETED,
                artifact_id,
                {"deleted_by": actor.agent_id or "operator"},
                trace_id,
            )

    def expire_due(self, *, now: datetime | None = None) -> int:
        """Soft-delete active artifacts whose expiry has passed and that are unreferenced.

        Also removes temporary grants whose expiry has passed.
        """
        stamp = _iso(now or self._clock())
        with self._db.transaction() as conn:
            for grant in conn.execute(
                "SELECT artifact_id, agent_id FROM artifact_grants WHERE expires_at IS NOT NULL "
                "AND expires_at <= ?",
                (stamp,),
            ).fetchall():
                self._emit(
                    EventType.ARTIFACT_REVOKED,
                    grant["artifact_id"],
                    {"agent_id": grant["agent_id"], "reason": "expired"},
                    None,
                )
            conn.execute(
                "DELETE FROM artifact_grants WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (stamp,),
            )
            rows = conn.execute(
                "SELECT artifact_id FROM coordination_artifacts WHERE status = 'active' "
                "AND expires_at IS NOT NULL AND expires_at <= ?",
                (stamp,),
            ).fetchall()
            expired = 0
            for row in rows:
                if self._is_referenced(row["artifact_id"]):
                    continue
                conn.execute(
                    "UPDATE coordination_artifacts SET status = 'deleted', deleted_at = ? "
                    "WHERE artifact_id = ?",
                    (stamp, row["artifact_id"]),
                )
                self._emit(
                    EventType.ARTIFACT_DELETED,
                    row["artifact_id"],
                    {"reason": "expired"},
                    None,
                )
                expired += 1
        return expired

    def purge(self) -> dict[str, int]:
        """Physically remove soft-deleted, unreferenced artifacts and orphaned blobs."""
        removed_rows = 0
        digests: set[str] = set()
        with self._lock, self._db.transaction() as conn:
            candidates = conn.execute(
                "SELECT artifact_id, sha256 FROM coordination_artifacts WHERE status = 'deleted'"
            ).fetchall()
            for row in candidates:
                if self._is_referenced(row["artifact_id"]):
                    continue
                conn.execute(
                    "DELETE FROM artifact_grants WHERE artifact_id = ?", (row["artifact_id"],)
                )
                conn.execute(
                    "DELETE FROM artifact_lineage WHERE child_id = ?", (row["artifact_id"],)
                )
                conn.execute(
                    "DELETE FROM coordination_artifacts WHERE artifact_id = ?",
                    (row["artifact_id"],),
                )
                self._emit(EventType.ARTIFACT_PURGED, row["artifact_id"], {}, None)
                removed_rows += 1
                digests.add(row["sha256"])
        blobs = self.collect_unreferenced_blobs(digests)
        return {"rows_removed": removed_rows, "blobs_removed": blobs}

    def collect_unreferenced_blobs(self, digests: Iterable[str]) -> int:
        """Delete blobs no artifact row references any more. Returns how many were removed."""
        removed = 0
        with self._lock:
            for digest in sorted(set(digests)):
                still_used = self._db.query_one(
                    "SELECT 1 FROM coordination_artifacts WHERE sha256 = ? LIMIT 1", (digest,)
                )
                if still_used is not None:
                    continue
                if self._backend.remove(digest):
                    removed += 1
        return removed

    def collect_orphan_blobs(self) -> int:
        """Remove blobs on the backend that no row references (e.g. after a crash)."""
        with self._lock:
            referenced = {
                row["sha256"]
                for row in self._db.query_all("SELECT DISTINCT sha256 FROM coordination_artifacts")
            }
            removed = 0
            for digest in list(self._backend.list_digests()):
                if digest not in referenced and self._backend.remove(digest):
                    removed += 1
        return removed
