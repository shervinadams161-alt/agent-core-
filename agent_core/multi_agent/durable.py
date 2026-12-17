"""Durable coordination state: missions, checkpoints and compare-and-swap updates.

A *mission* is one supervisor coordination run. Its state is stored as one
versioned JSON document. Every update must present the version it read; if
another writer has advanced the version, the update is rejected with
:class:`StaleMissionVersion` instead of silently overwriting it.

Checkpoints are append-only. Each carries a sha256 of its canonical payload,
so :meth:`MissionStore.load_checkpoint` can detect tampering or corruption
before a resume trusts the state.

A checkpoint records *what happened*; it does not make external side effects
safe on its own. Resume therefore never re-runs a step whose record says a
side effect was possible (see :mod:`agent_core.multi_agent.supervisor`).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from agent_core.errors import ConflictError, NotFoundError, ValidationError
from agent_core.multi_agent.contracts import DelegationResult, DelegationState, SpecialistReport
from agent_core.persistence.database import SqliteDatabase

MAX_STATE_BYTES = 256 * 1024


class StaleMissionVersion(ConflictError):
    """The mission was updated by someone else since it was read."""


class CheckpointIntegrityError(ConflictError):
    """A stored checkpoint does not match its recorded checksum."""


class MissionStatus:
    ACTIVE = "active"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    ALL = frozenset({ACTIVE, COMPLETED, FAILED, CANCELLED})
    TERMINAL = frozenset({COMPLETED, FAILED, CANCELLED})


@dataclass(frozen=True, slots=True)
class PruneReport:
    missions_deleted: int
    checkpoints_deleted: int
    artifacts_deleted: int
    blobs_deleted: int


def _validate_timestamp(value: str, field_name: str) -> None:
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            f"{field_name} must be a UTC timestamp like 2026-01-01T00:00:00Z",
            details={"field": field_name},
        ) from exc


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def canonical_json(payload: Any) -> str:
    """Stable JSON encoding used for both storage and checksums."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def checksum(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Mission:
    mission_id: str
    trace_id: str
    status: str
    version: int
    state: dict[str, Any]
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class Checkpoint:
    checkpoint_id: str
    mission_id: str
    seq: int
    mission_version: int
    payload: dict[str, Any]
    payload_sha256: str
    created_at: str


class MissionStore:
    """SQLite-backed mission and checkpoint store.

    ``clock`` and ``id_factory`` are injectable so tests are deterministic.
    """

    def __init__(
        self,
        db: SqliteDatabase,
        *,
        clock: Callable[[], str] = _now,
        id_factory: Callable[[], str] = lambda: uuid.uuid4().hex,
    ) -> None:
        self._db = db
        self._clock = clock
        self._new_id = id_factory

    # -- missions ---------------------------------------------------------
    def create(
        self, *, trace_id: str, state: dict[str, Any], mission_id: str | None = None
    ) -> Mission:
        encoded = canonical_json(state)
        if len(encoded.encode("utf-8")) > MAX_STATE_BYTES:
            raise ValidationError(
                "mission state exceeds size limit",
                details={"limit_bytes": MAX_STATE_BYTES},
            )
        mid = mission_id or f"mis_{self._new_id()}"
        now = self._clock()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO coordination_missions "
                "(mission_id, trace_id, status, version, state_json, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, ?, ?, ?)",
                (mid, trace_id, MissionStatus.ACTIVE, encoded, now, now),
            )
        return self.get(mid)

    def get(self, mission_id: str) -> Mission:
        row = self._db.query_one(
            "SELECT * FROM coordination_missions WHERE mission_id = ?", (mission_id,)
        )
        if row is None:
            raise NotFoundError(
                "mission not found",
                details={"mission_id": mission_id},
            )
        return _mission_from_row(row)

    def update(
        self,
        mission_id: str,
        *,
        expected_version: int,
        state: dict[str, Any],
        status: str | None = None,
    ) -> Mission:
        """Replace the state if ``expected_version`` is still current (CAS)."""
        if status is not None and status not in MissionStatus.ALL:
            raise ValidationError(
                "unknown mission status",
                details={"status": status},
            )
        encoded = canonical_json(state)
        if len(encoded.encode("utf-8")) > MAX_STATE_BYTES:
            raise ValidationError(
                "mission state exceeds size limit",
                details={"limit_bytes": MAX_STATE_BYTES},
            )
        with self._db.transaction() as conn:
            current = conn.execute(
                "SELECT status, version FROM coordination_missions WHERE mission_id = ?",
                (mission_id,),
            ).fetchone()
            if current is None:
                raise NotFoundError(
                    "mission not found",
                    details={"mission_id": mission_id},
                )
            if int(current["version"]) != expected_version:
                raise StaleMissionVersion(
                    "mission was modified concurrently",
                    details={
                        "mission_id": mission_id,
                        "expected_version": expected_version,
                        "current_version": int(current["version"]),
                    },
                )
            if current["status"] in MissionStatus.TERMINAL and status != current["status"]:
                raise ConflictError(
                    "terminal mission cannot change status",
                    details={"mission_id": mission_id, "status": current["status"]},
                )
            new_status = status or current["status"]
            cursor = conn.execute(
                "UPDATE coordination_missions SET state_json = ?, status = ?, "
                "version = version + 1, updated_at = ? "
                "WHERE mission_id = ? AND version = ?",
                (encoded, new_status, self._clock(), mission_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise StaleMissionVersion(
                    "mission was modified concurrently",
                    details={"mission_id": mission_id, "expected_version": expected_version},
                )
        return self.get(mission_id)

    def commit_progress(
        self,
        mission_id: str,
        *,
        expected_version: int,
        state: dict[str, Any],
        status: str | None = None,
    ) -> Mission:
        """Atomically advance the mission state and append a checkpoint.

        Both writes share one transaction, so a crash can never leave a state
        without its checkpoint (or the reverse).
        """
        with self._db.transaction():
            mission = self.update(
                mission_id, expected_version=expected_version, state=state, status=status
            )
            self.checkpoint(mission)
        return mission

    # -- checkpoints ------------------------------------------------------
    def checkpoint(self, mission: Mission) -> Checkpoint:
        """Append a checkpoint of the mission's current state."""
        payload = {"state": mission.state, "status": mission.status}
        encoded = canonical_json(payload)
        digest = checksum(encoded)
        now = self._clock()
        cid = f"ckp_{self._new_id()}"
        with self._db.transaction() as conn:
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq "
                "FROM coordination_checkpoints WHERE mission_id = ?",
                (mission.mission_id,),
            ).fetchone()
            seq = int(seq_row["next_seq"])
            conn.execute(
                "INSERT INTO coordination_checkpoints "
                "(checkpoint_id, mission_id, seq, mission_version, payload_json, "
                "payload_sha256, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cid, mission.mission_id, seq, mission.version, encoded, digest, now),
            )
        return Checkpoint(
            checkpoint_id=cid,
            mission_id=mission.mission_id,
            seq=seq,
            mission_version=mission.version,
            payload=payload,
            payload_sha256=digest,
            created_at=now,
        )

    def prune(
        self,
        *,
        updated_before: str,
        limit: int = 100,
        artifact_store: Any | None = None,
    ) -> PruneReport:
        """Delete finished missions last updated before ``updated_before``.

        Only terminal missions are eligible. An active mission is never removed,
        and a terminal mission cannot be resumed, so nothing resumable is lost.
        Each mission is re-checked inside its own write transaction, so a row
        that changed since it was selected is skipped. Checkpoints and artifact
        rows go with their mission. Artifact bytes are removed only when no
        remaining row references their digest (``artifact_store`` is optional).
        Missions are removed in batches of ``limit``, so one pass is bounded.
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValidationError("limit must be a positive integer", details={"field": "limit"})
        _validate_timestamp(updated_before, "updated_before")
        terminal = tuple(sorted(MissionStatus.TERMINAL))
        marks = ",".join("?" for _ in terminal)
        candidates = self._db.query_all(
            f"SELECT mission_id FROM coordination_missions WHERE status IN ({marks}) "
            "AND updated_at < ? ORDER BY updated_at, mission_id LIMIT ?",
            (*terminal, updated_before, limit),
        )
        missions = checkpoints = artifacts = 0
        digests: set[str] = set()
        for row in candidates:
            mission_id = row["mission_id"]
            with self._db.transaction() as conn:
                current = conn.execute(
                    "SELECT status, updated_at FROM coordination_missions WHERE mission_id = ?",
                    (mission_id,),
                ).fetchone()
                if (
                    current is None
                    or current["status"] not in MissionStatus.TERMINAL
                    or current["updated_at"] >= updated_before
                ):
                    continue  # changed since selection; leave it for a later pass
                # A pinned artifact, or one another mission derives from, is a live
                # reference. Keep the whole mission rather than break it.
                referenced = conn.execute(
                    "SELECT 1 FROM coordination_artifacts a WHERE a.mission_id = ? AND ("
                    " EXISTS (SELECT 1 FROM artifact_pins p WHERE p.artifact_id = a.artifact_id)"
                    " OR EXISTS (SELECT 1 FROM artifact_lineage l"
                    "   JOIN coordination_artifacts c ON c.artifact_id = l.child_id"
                    "   WHERE l.parent_id = a.artifact_id AND c.mission_id <> a.mission_id)"
                    ") LIMIT 1",
                    (mission_id,),
                ).fetchone()
                if referenced is not None:
                    continue
                digests.update(
                    r["sha256"]
                    for r in conn.execute(
                        "SELECT sha256 FROM coordination_artifacts WHERE mission_id = ?",
                        (mission_id,),
                    ).fetchall()
                )
                artifacts += conn.execute(
                    "DELETE FROM coordination_artifacts WHERE mission_id = ?", (mission_id,)
                ).rowcount
                checkpoints += conn.execute(
                    "DELETE FROM coordination_checkpoints WHERE mission_id = ?", (mission_id,)
                ).rowcount
                missions += conn.execute(
                    "DELETE FROM coordination_missions WHERE mission_id = ?", (mission_id,)
                ).rowcount
        blobs = 0
        if artifact_store is not None and digests:
            blobs = artifact_store.collect_unreferenced_blobs(digests)
        return PruneReport(
            missions_deleted=missions,
            checkpoints_deleted=checkpoints,
            artifacts_deleted=artifacts,
            blobs_deleted=blobs,
        )

    def latest_checkpoint(self, mission_id: str) -> Checkpoint | None:
        row = self._db.query_one(
            "SELECT * FROM coordination_checkpoints WHERE mission_id = ? "
            "ORDER BY seq DESC LIMIT 1",
            (mission_id,),
        )
        if row is None:
            return None
        return self._verified(row)

    def _verified(self, row: Any) -> Checkpoint:
        encoded = str(row["payload_json"])
        if checksum(encoded) != row["payload_sha256"]:
            raise CheckpointIntegrityError(
                "checkpoint checksum mismatch",
                details={"checkpoint_id": row["checkpoint_id"]},
            )
        return Checkpoint(
            checkpoint_id=row["checkpoint_id"],
            mission_id=row["mission_id"],
            seq=int(row["seq"]),
            mission_version=int(row["mission_version"]),
            payload=json.loads(encoded),
            payload_sha256=row["payload_sha256"],
            created_at=row["created_at"],
        )


def result_to_dict(result: DelegationResult) -> dict[str, Any]:
    """Serialise a step result into plain JSON types for durable storage."""
    return {
        "step_id": result.step_id,
        "agent_id": result.agent_id,
        "succeeded": result.succeeded,
        "output": result.output,
        "verified": result.verified,
        "error": result.error,
        "attempts": result.attempts,
        "state": result.state.value if result.state is not None else None,
        "error_code": result.error_code,
        "side_effects_possible": result.side_effects_possible,
        "coordination_id": result.coordination_id,
        "attempted_agents": list(result.attempted_agents),
        "duration_seconds": result.duration_seconds,
        "report": result.report.to_dict() if result.report is not None else None,
        "artifact_ids": list(result.artifact_ids),
    }


def result_from_dict(data: dict[str, Any]) -> DelegationResult:
    state = data.get("state")
    return DelegationResult(
        step_id=str(data["step_id"]),
        agent_id=str(data["agent_id"]),
        succeeded=bool(data["succeeded"]),
        output=str(data.get("output", "")),
        verified=bool(data.get("verified", False)),
        error=data.get("error"),
        attempts=int(data.get("attempts", 1)),
        state=DelegationState(state) if state is not None else None,
        error_code=data.get("error_code"),
        side_effects_possible=bool(data.get("side_effects_possible", False)),
        coordination_id=data.get("coordination_id"),
        attempted_agents=tuple(data.get("attempted_agents", ())),
        duration_seconds=float(data.get("duration_seconds", 0.0)),
        report=(
            SpecialistReport.from_dict(data["report"]) if data.get("report") is not None else None
        ),
        artifact_ids=tuple(str(a) for a in data.get("artifact_ids", ())),
    )


def _mission_from_row(row: Any) -> Mission:
    return Mission(
        mission_id=row["mission_id"],
        trace_id=row["trace_id"],
        status=row["status"],
        version=int(row["version"]),
        state=json.loads(row["state_json"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
