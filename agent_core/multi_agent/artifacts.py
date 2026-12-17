"""Content-addressed artifact store for mission outputs.

Bytes are stored on the local filesystem under their sha256 digest; metadata
lives in ``coordination_artifacts``. Reads re-hash the bytes, so a corrupted
or replaced file is reported instead of being returned to a caller.

Only a small set of text media types is accepted, and size is capped. An
artifact is evidence for a decision, not a channel for arbitrary binaries.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ..errors import ConflictError, NotFoundError, ValidationError
from ..persistence.database import SqliteDatabase

ALLOWED_MEDIA_TYPES = frozenset({"text/plain", "text/markdown", "application/json"})
MAX_ARTIFACT_BYTES = 256 * 1024


class ArtifactIntegrityError(ConflictError):
    """Stored bytes no longer match their recorded digest."""


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    artifact_id: str
    mission_id: str
    sha256: str
    size_bytes: int
    media_type: str
    produced_by: str
    created_at: str


class ArtifactStore:
    def __init__(self, db: SqliteDatabase, root: str | os.PathLike[str]) -> None:
        self._db = db
        self._root = Path(root)
        # Serialises blob writes with blob garbage collection in this process, so
        # a blob is never unlinked between another put() writing it and recording
        # its row. Not a cross-process lock.
        self._lock = threading.Lock()

    def _path_for(self, digest: str) -> Path:
        return self._root / digest[:2] / digest

    def put(
        self,
        *,
        mission_id: str,
        content: bytes,
        media_type: str,
        produced_by: str,
    ) -> ArtifactRecord:
        if media_type not in ALLOWED_MEDIA_TYPES:
            raise ValidationError(
                "media_type is not allowed",
                details={"media_type": media_type, "allowed": sorted(ALLOWED_MEDIA_TYPES)},
            )
        if not produced_by.strip():
            raise ValidationError("produced_by must be non-empty")
        if len(content) > MAX_ARTIFACT_BYTES:
            raise ValidationError(
                "artifact exceeds size limit", details={"limit_bytes": MAX_ARTIFACT_BYTES}
            )
        digest = hashlib.sha256(content).hexdigest()
        artifact_id = f"art_{uuid.uuid4().hex[:16]}"
        now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        with self._lock, self._db.transaction() as conn:
            self._write_blob(digest, content)
            conn.execute(
                "INSERT INTO coordination_artifacts (artifact_id, mission_id, sha256, "
                "size_bytes, media_type, produced_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (artifact_id, mission_id, digest, len(content), media_type, produced_by, now),
            )
        return self.metadata(artifact_id)

    def _write_blob(self, digest: str, content: bytes) -> None:
        target = self._path_for(digest)
        if target.exists():
            return  # content-addressed: identical bytes are already stored
        target.parent.mkdir(parents=True, exist_ok=True)
        # Write to a temp file in the same directory, then rename atomically.
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def metadata(self, artifact_id: str) -> ArtifactRecord:
        row = self._db.query_one(
            "SELECT * FROM coordination_artifacts WHERE artifact_id = ?", (artifact_id,)
        )
        if row is None:
            raise NotFoundError("artifact not found", details={"artifact_id": artifact_id})
        return ArtifactRecord(
            artifact_id=row["artifact_id"],
            mission_id=row["mission_id"],
            sha256=row["sha256"],
            size_bytes=int(row["size_bytes"]),
            media_type=row["media_type"],
            produced_by=row["produced_by"],
            created_at=row["created_at"],
        )

    def read(self, artifact_id: str) -> bytes:
        record = self.metadata(artifact_id)
        path = self._path_for(record.sha256)
        if not path.exists():
            raise NotFoundError("artifact bytes are missing", details={"artifact_id": artifact_id})
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != record.sha256:
            raise ArtifactIntegrityError(
                "artifact bytes do not match their digest", details={"artifact_id": artifact_id}
            )
        return content

    def list_for_mission(self, mission_id: str) -> list[ArtifactRecord]:
        rows = self._db.query_all(
            "SELECT artifact_id FROM coordination_artifacts WHERE mission_id = ? "
            "ORDER BY created_at, artifact_id",
            (mission_id,),
        )
        return [self.metadata(row["artifact_id"]) for row in rows]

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
                path = self._path_for(digest)
                if path.exists():
                    path.unlink()
                    removed += 1
        return removed
