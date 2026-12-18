"""Durable mission requests: worker assignments, clarifications, and handoffs.

One table (``mission_requests``) holds three kinds of record, each with its own
state machine. Every transition is a compare-and-swap on ``(request_id, version,
state)`` in one transaction with its history row (``mission_request_events``), so a
duplicate, stale, or concurrent write is refused rather than applied twice.

Kinds and states::

    assignment   open -> completed | failed | cancelled | expired | handed_off
    clarification open -> answered -> delivered   (or open|answered -> cancelled, open -> expired)
    handoff       open -> accepted -> assigned    (or open -> cancelled, open -> expired)

Correlation IDs: a worker's mutating request must carry a correlation id. The pair
``(mission_id, correlation_id)`` is unique. A repeat with the same body returns the
original record (``replayed=True``). A repeat with a different body is a conflict.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ..errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..models import ApprovalStatus
from ..observability.mission_metrics import MissionMetrics
from ..persistence.database import SqliteDatabase
from .durable import _now, _parse_stamp, canonical_json
from .schedule import shift, wake

KIND_ASSIGNMENT = "assignment"
KIND_CLARIFICATION = "clarification"
KIND_HANDOFF = "handoff"
KINDS = frozenset({KIND_ASSIGNMENT, KIND_CLARIFICATION, KIND_HANDOFF})

OPEN = "open"
ANSWERED = "answered"
DELIVERED = "delivered"
ACCEPTED = "accepted"
ASSIGNED = "assigned"
COMPLETED = "completed"
FAILED = "failed"
CANCELLED = "cancelled"
EXPIRED = "expired"
HANDED_OFF = "handed_off"
STATES = frozenset(
    {
        OPEN,
        ANSWERED,
        DELIVERED,
        ACCEPTED,
        ASSIGNED,
        COMPLETED,
        FAILED,
        CANCELLED,
        EXPIRED,
        HANDED_OFF,
    }
)

#: Only ``open`` requests expire by deadline. An answered clarification waits for resume.
EXPIRABLE = frozenset({OPEN})

MAX_QUESTION = 1000
MAX_ANSWER = 2000
MAX_OUTPUT = 64 * 1024
MAX_ERROR = 2000
MAX_REASON = 500
MAX_CAPABILITY = 64
_CORRELATION = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_CAPABILITY = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


def correlation_id_valid(value: object) -> bool:
    return isinstance(value, str) and bool(_CORRELATION.match(value))


def _hash(body: Any) -> str:
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


class MissionRequestStore:
    """Durable state for worker assignments, clarifications, and handoffs."""

    def __init__(
        self,
        db: SqliteDatabase,
        *,
        ttl_seconds: int = 3600,
        max_handoffs: int = 3,
        events: EventBus | None = None,
        clock: Callable[[], str] = _now,
        id_factory: Callable[[], str] = lambda: uuid.uuid4().hex,
        lease_seconds: int = 60,
        metrics: Any | None = None,
        approvals: Any | None = None,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValidationError("request ttl_seconds must be positive")
        if max_handoffs < 0:
            raise ValidationError("max_handoffs must be zero or more")
        if lease_seconds <= 0:
            raise ValidationError("lease_seconds must be positive")
        self._db = db
        self._ttl = ttl_seconds
        self._lease = lease_seconds
        self._max_handoffs = max_handoffs
        self._events = events
        self._m = MissionMetrics(metrics)
        self._clock = clock
        self._new_id = id_factory
        # Optional at construction for legacy, non-gated stores.  A gated definition
        # without an ApprovalService is refused rather than silently bypassing approval.
        self._approvals = approvals

    @property
    def ttl_seconds(self) -> int:
        return self._ttl

    @property
    def lease_seconds(self) -> int:
        return self._lease

    # ------------------------------------------------------------ low level
    def _expiry(self) -> str:
        from datetime import timedelta

        from ..clock import format_iso

        return format_iso(_parse_stamp(self._clock()) + timedelta(seconds=self._ttl))

    @staticmethod
    def _decode(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = _json_obj(data.pop("payload_json"))
        return data

    def _load(self, request_id: str) -> dict[str, Any] | None:
        row = self._db.query_one(
            "SELECT * FROM mission_requests WHERE request_id = ?", (request_id,)
        )
        return self._decode(row) if row is not None else None

    def _expire_if_due(self, row: dict[str, Any]) -> dict[str, Any]:
        if row["state"] not in EXPIRABLE:
            return row
        if _parse_stamp(self._clock()) < _parse_stamp(row["expires_at"]):
            return row
        try:
            return self._transition(
                row,
                EXPIRED,
                from_states=(OPEN,),
                actor="system",
                detail={"reason": "deadline passed"},
            )
        except ConflictError:  # another writer moved it first: reload the truth
            return self._load(row["request_id"]) or row

    def get(self, request_id: str) -> dict[str, Any]:
        row = self._load(request_id)
        if row is None:
            raise NotFoundError("request not found", details={"request_id": request_id})
        return self._expire_if_due(row)

    def _append_event(
        self,
        conn: sqlite3.Connection,
        request_id: str,
        from_state: str | None,
        to_state: str,
        actor: str,
        detail: dict[str, Any],
        now: str,
    ) -> None:
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM mission_request_events WHERE "
            "request_id = ?",
            (request_id,),
        ).fetchone()["n"]
        conn.execute(
            "INSERT INTO mission_request_events (event_id, request_id, seq, from_state, to_state, "
            "actor, detail_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"mre_{self._new_id()}",
                request_id,
                int(seq),
                from_state,
                to_state,
                actor,
                canonical_json(detail),
                now,
            ),
        )

    def _emit(self, row: dict[str, Any], actor: str) -> None:
        if self._events is None:
            return
        payload: dict[str, Any] = {
            "mission_id": row["mission_id"],
            "step_id": row["step_id"],
            "kind": row["kind"],
            "state": row["state"],
            "actor": actor,
        }
        if row.get("approval_id"):
            payload["approval_id"] = row["approval_id"]
            try:
                binding = json.loads(row["approval_binding_json"])
            except (TypeError, ValueError):
                binding = None
            if isinstance(binding, dict):
                payload["approval_binding_sha256"] = _hash(binding)
        self._events.emit(
            Event(
                event_type=EventType.MISSION_REQUEST_CHANGED,
                aggregate_type="mission_request",
                aggregate_id=row["request_id"],
                payload=payload,
            )
        )

    def _transition(
        self,
        row: dict[str, Any],
        to_state: str,
        *,
        from_states: Sequence[str],
        actor: str,
        detail: dict[str, Any] | None = None,
        columns: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compare-and-swap one request. Raises ConflictError if it changed underneath."""
        if to_state not in STATES:
            raise ValidationError("unknown request state", details={"state": to_state})
        now = self._clock()
        sets = ["state = ?", "version = version + 1", "updated_at = ?"]
        params: list[Any] = [to_state, now]
        for column, value in (columns or {}).items():
            sets.append(f"{column} = ?")
            params.append(value)
        marks = ",".join("?" for _ in from_states)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                f"UPDATE mission_requests SET {', '.join(sets)} "
                f"WHERE request_id = ? AND version = ? AND state IN ({marks})",
                (*params, row["request_id"], row["version"], *from_states),
            )
            if cursor.rowcount != 1:
                self._m.conflict("stale_version")
                raise ConflictError(
                    "request changed concurrently; reload and retry",
                    details={"request_id": row["request_id"]},
                )
            self._append_event(
                conn, row["request_id"], row["state"], to_state, actor, detail or {}, now
            )
            # Same transaction as the state change: a worker report or answer always wakes
            # its mission, and a crash cannot separate the change from the wake.
            wake(conn, row["mission_id"], now)
        updated = self.get(row["request_id"])
        # Counted after the CAS commit, so only real transitions are recorded.
        self._m.request_state(row["kind"], to_state)
        self._emit(updated, actor)
        return updated

    def _insert(
        self,
        *,
        mission_id: str,
        step_id: str,
        kind: str,
        agent_id: str,
        correlation_id: str | None,
        payload: dict[str, Any],
        request_hash: str,
        actor: str,
        state: str = OPEN,
        lease: bool = False,
        approval_id: str | None = None,
        approval_binding: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        request_id = f"req_{self._new_id()}"
        now = self._clock()
        cid = correlation_id or request_id
        with self._db.transaction() as conn:
            try:
                conn.execute(
                    "INSERT INTO mission_requests (request_id, mission_id, step_id, kind, state, "
                    "agent_id, to_agent_id, correlation_id, request_hash, payload_json, "
                    "expires_at, version, created_at, updated_at, approval_id, "
                    "approval_binding_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 1, ?, ?, ?, ?)",
                    (
                        request_id,
                        mission_id,
                        step_id,
                        kind,
                        state,
                        agent_id,
                        cid,
                        request_hash,
                        canonical_json(payload),
                        self._expiry(),
                        now,
                        now,
                        approval_id,
                        (
                            canonical_json(dict(approval_binding))
                            if approval_binding is not None
                            else None
                        ),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                self._m.conflict("correlation_reused")
                raise ConflictError(
                    "correlation id already used in this mission",
                    details={"correlation_id": cid},
                ) from exc
            detail: dict[str, Any] = {"kind": kind}
            if approval_id is not None:
                detail["approval_id"] = approval_id
                if approval_binding is not None:
                    detail["approval_binding_sha256"] = _hash(dict(approval_binding))
            self._append_event(conn, request_id, None, state, actor, detail, now)
            if lease:
                conn.execute(
                    "UPDATE mission_requests SET lease_expires_at = ?, last_heartbeat_at = ? "
                    "WHERE request_id = ?",
                    (shift(now, self._lease), now, request_id),
                )
            wake(conn, mission_id, now)
        row = self.get(request_id)
        self._emit(row, actor)
        return row

    def _by_correlation(self, mission_id: str, correlation_id: str) -> dict[str, Any] | None:
        row = self._db.query_one(
            "SELECT * FROM mission_requests WHERE mission_id = ? AND correlation_id = ?",
            (mission_id, correlation_id),
        )
        return self._decode(row) if row is not None else None

    def _replay_or_conflict(
        self, existing: dict[str, Any], kind: str, request_hash: str
    ) -> tuple[dict[str, Any], bool]:
        if existing["kind"] != kind or existing["request_hash"] != request_hash:
            # Every reused-correlation refusal passes through here, so one count covers all.
            self._m.conflict("correlation_reused")
            raise ConflictError(
                "correlation id was already used for a different request",
                details={"correlation_id": existing["correlation_id"]},
            )
        return existing, True

    def _list_step(self, mission_id: str, step_id: str, kind: str) -> list[dict[str, Any]]:
        rows = self._db.query_all(
            "SELECT request_id FROM mission_requests "
            "WHERE mission_id = ? AND step_id = ? AND kind = ? ORDER BY rowid",
            (mission_id, step_id, kind),
        )
        return [self.get(row["request_id"]) for row in rows]

    def latest(self, mission_id: str, step_id: str, kind: str) -> dict[str, Any] | None:
        items = self._list_step(mission_id, step_id, kind)
        return items[-1] if items else None

    def _pending_block(self, mission_id: str, step_id: str) -> dict[str, Any] | None:
        """A live clarification or handoff that prevents the worker from reporting a result."""
        for item in self._list_step(mission_id, step_id, KIND_CLARIFICATION):
            if item["state"] in (OPEN, ANSWERED):
                return item
        for item in self._list_step(mission_id, step_id, KIND_HANDOFF):
            if item["state"] in (OPEN, ACCEPTED):
                return item
        return None

    def _assignment_for_worker(
        self, mission_id: str, step_id: str, agent_id: str
    ) -> dict[str, Any]:
        assignment = self.latest(mission_id, step_id, KIND_ASSIGNMENT)
        if assignment is None or assignment["state"] != OPEN:
            raise ConflictError(
                "step is not currently assigned",
                details={
                    "step_id": step_id,
                    "assignment_state": assignment["state"] if assignment else None,
                },
            )
        if assignment["agent_id"] != agent_id:
            raise PermissionDeniedError(
                "only the agent assigned to this step may report on it",
                details={"step_id": step_id, "reason": "not_assigned_agent"},
            )
        self.validate_assignment_authorization(
            assignment, mission_id=mission_id, step_id=step_id, agent_id=agent_id
        )
        # The lease is the fence. An 'open' assignment whose lease has lapsed (not yet swept
        # to 'expired') is no longer held, so this worker may not report on it. Same string
        # comparison as ``heartbeat``; both timestamps use the store's format.
        lease_until = assignment.get("lease_expires_at")
        if lease_until is not None and lease_until < self._clock():
            raise ConflictError(
                "lease has lapsed; the assignment is no longer held",
                details={"step_id": step_id, "reason": "lease_lapsed"},
            )
        return assignment

    # ------------------------------------------------------------ assignments
    def _stored_definition(self, mission_id: str, step_id: str) -> Mapping[str, Any] | None:
        """Read the immutable mission definition, refusing corrupted metadata."""
        row = self._db.query_one(
            "SELECT definition_json FROM mission_steps WHERE mission_id = ? AND step_id = ?",
            (mission_id, step_id),
        )
        if row is None:
            return None
        try:
            value = json.loads(row["definition_json"])
        except (TypeError, ValueError) as exc:
            raise PermissionDeniedError(
                "mission step definition is not valid JSON",
                details={"mission_id": mission_id, "step_id": step_id},
            ) from exc
        if not isinstance(value, dict):
            raise PermissionDeniedError(
                "mission step definition is not an object",
                details={"mission_id": mission_id, "step_id": step_id},
            )
        return value

    def _gated_definition(
        self, mission_id: str, step_id: str, definition: Mapping[str, Any] | None
    ) -> Mapping[str, Any] | None:
        """Resolve a definition without allowing a caller to downgrade the stored gate.

        Original mission steps are already persisted.  A supplied definition is only
        for generated steps; if a stored row exists it must be identical, never a
        caller-supplied substitute with ``requires_approval`` removed.
        """
        stored = self._stored_definition(mission_id, step_id)
        if stored is not None:
            if definition is not None and not self._same_json(stored, definition):
                raise PermissionDeniedError(
                    "assignment definition does not match the stored mission step",
                    details={"mission_id": mission_id, "step_id": step_id},
                )
            return stored
        return definition

    def definition_matches(
        self, mission_id: str, step_id: str, definition: Mapping[str, Any] | None
    ) -> bool:
        """Whether a transport definition is exactly the persisted mission definition."""
        try:
            stored = self._stored_definition(mission_id, step_id)
        except PermissionDeniedError:
            return False
        return stored is not None and definition is not None and self._same_json(stored, definition)

    @staticmethod
    def _same_json(left: Any, right: Any) -> bool:
        try:
            return canonical_json(left) == canonical_json(right)
        except (TypeError, ValueError):
            return False

    @classmethod
    def _binding_matches_definition(
        cls, definition: Mapping[str, Any] | None, binding: Mapping[str, Any]
    ) -> bool:
        """Check the immutable tool/payload portion of a delegated binding."""
        if definition is None:
            return True
        payload = definition.get("payload")
        if not isinstance(payload, Mapping) or not cls._same_json(binding.get("payload"), payload):
            return False
        actual_tool = (
            definition.get("required_tool")
            or payload.get("tool")
            or f"delegate:{definition.get('required_capability', '')}"
        )
        return binding.get("tool") == actual_tool

    def _durable_assignment_authorized(
        self, current: Mapping[str, Any], stored: Mapping[str, Any]
    ) -> bool:
        """Validate a consumed approval using only the shared SQLite database.

        Independent worker processes need the same fencing as the bootstrap process,
        but do not need to construct agents, sessions, events, or an ApprovalService.
        This is read-only; it can never consume or release an approval.
        """
        row = self._db.query_one(
            "SELECT agent_id, session_id, task_id, status, binding_json "
            "FROM approvals WHERE id = ?",
            (current["approval_id"],),
        )
        if row is None or row["status"] != ApprovalStatus.CONSUMED.value:
            return False
        try:
            approved = json.loads(row["binding_json"])
        except (TypeError, ValueError):
            return False
        if not isinstance(approved, dict) or not self._same_json(stored, approved):
            return False
        return all(
            stored.get(key) == row[column]
            for key, column in (
                ("requester_agent_id", "agent_id"),
                ("session_id", "session_id"),
                ("task_id", "task_id"),
            )
        )

    def _assignment_authorization_valid(
        self,
        current: Mapping[str, Any],
        *,
        mission_id: str,
        step_id: str,
        agent_id: str,
        binding: Mapping[str, Any] | None,
    ) -> bool:
        if not current.get("approval_id"):
            return False
        try:
            stored = json.loads(current["approval_binding_json"])
        except (TypeError, ValueError, KeyError):
            return False
        if not isinstance(stored, dict):
            return False
        if binding is not None and not self._same_json(stored, binding):
            return False
        for key, expected in (
            ("mission_id", mission_id),
            ("step_id", step_id),
            ("agent_id", agent_id),
        ):
            if stored.get(key) != expected:
                return False
        try:
            definition = self._gated_definition(mission_id, step_id, None)
        except PermissionDeniedError:
            return False
        # An approval-linked assignment is meaningful only while its immutable
        # definition is still durable.  Deleting or corrupting that row must not
        # turn the binding check into a match-everything fallback.
        if definition is None or not self._binding_matches_definition(definition, stored):
            return False
        if self._approvals is None:
            return self._durable_assignment_authorized(current, stored)
        return bool(self._approvals.assignment_authorized(current["approval_id"], binding=stored))

    def validate_assignment_authorization(
        self,
        current: Mapping[str, Any],
        *,
        mission_id: str,
        step_id: str,
        agent_id: str,
    ) -> None:
        """Fail closed before a worker can use a gated or approval-linked assignment."""
        definition = self._gated_definition(mission_id, step_id, None)
        gated = bool(
            (definition is not None and definition.get("requires_approval"))
            or current.get("approval_id")
        )
        if gated and not self._assignment_authorization_valid(
            current,
            mission_id=mission_id,
            step_id=step_id,
            agent_id=agent_id,
            binding=None,
        ):
            raise PermissionDeniedError(
                "assignment is not bound to a valid approval",
                details={"mission_id": mission_id, "step_id": step_id},
            )

    def open_assignment(
        self,
        mission_id: str,
        step_id: str,
        agent_id: str,
        *,
        actor: str = "supervisor",
        payload: dict[str, Any] | None = None,
        definition: Mapping[str, Any] | None = None,
        approval_id: str | None = None,
        approval_binding: Mapping[str, Any] | None = None,
        consumption_token: str | None = None,
    ) -> dict[str, Any]:
        """Assign a step to an agent without repeating completed work.

        ``payload`` carries what the worker is given to start with: artifact references.
        It is stored with the assignment, so a worker that polls the assignment sees them.
        ``definition`` is persisted for supervisor-generated review/revision steps.  The
        original mission steps remain the authority for the parent graph; these additional
        rows make the internal steps addressable by the same authenticated worker API.

        A completed/failed/cancelled assignment is returned rather than opened again.  This
        is the durable dedupe point for a retry that crashed after a worker reported but
        before its parent checkpoint was committed.
        """
        gated_definition = self._gated_definition(mission_id, step_id, definition)
        gated = bool(gated_definition and gated_definition.get("requires_approval"))
        approvals = self._approvals
        if gated and approvals is None:
            raise PermissionDeniedError(
                "approval service is required for an approval-gated assignment",
                details={"mission_id": mission_id, "step_id": step_id},
            )
        with self._db.transaction() as conn:
            current = self.latest(mission_id, step_id, KIND_ASSIGNMENT)
            if current is not None and current["state"] in (
                OPEN,
                COMPLETED,
                FAILED,
                CANCELLED,
            ):
                if current["agent_id"] != agent_id:
                    raise ConflictError(
                        "step is already assigned to another agent",
                        details={"step_id": step_id},
                    )
                if gated and not self._assignment_authorization_valid(
                    current,
                    mission_id=mission_id,
                    step_id=step_id,
                    agent_id=current["agent_id"],
                    binding=approval_binding,
                ):
                    raise PermissionDeniedError(
                        "existing assignment is not bound to a valid approval",
                        details={"mission_id": mission_id, "step_id": step_id},
                    )
                if definition is not None:
                    conn.execute(
                        "INSERT OR IGNORE INTO mission_steps "
                        "(mission_id, step_id, definition_json) VALUES (?, ?, ?)",
                        (mission_id, step_id, canonical_json(dict(definition))),
                    )
                return current

            token: str | None = None
            if gated:
                if not approval_id or approval_binding is None:
                    raise PermissionDeniedError(
                        "approval id and exact binding are required for this assignment",
                        details={"mission_id": mission_id, "step_id": step_id},
                    )
                if not isinstance(approval_binding, Mapping):
                    raise PermissionDeniedError(
                        "assignment approval binding must be an object",
                        details={"mission_id": mission_id, "step_id": step_id},
                    )
                for key, expected in (
                    ("mission_id", mission_id),
                    ("step_id", step_id),
                    ("agent_id", agent_id),
                ):
                    if approval_binding.get(key) != expected:
                        raise PermissionDeniedError(
                            "approval binding does not match the assignment identity",
                            details={
                                "mission_id": mission_id,
                                "step_id": step_id,
                                "field": key,
                            },
                        )
                if not self._binding_matches_definition(gated_definition, approval_binding):
                    raise PermissionDeniedError(
                        "approval binding does not match the mission tool and payload",
                        details={"mission_id": mission_id, "step_id": step_id},
                    )
                assert approvals is not None and approval_binding is not None
                token = approvals.authorize_assignment(
                    approval_id,
                    binding=approval_binding,
                    consumption_token=consumption_token,
                )
            if definition is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO mission_steps "
                    "(mission_id, step_id, definition_json) VALUES (?, ?, ?)",
                    (mission_id, step_id, canonical_json(dict(definition))),
                )
            assignment = self._insert(
                mission_id=mission_id,
                step_id=step_id,
                kind=KIND_ASSIGNMENT,
                agent_id=agent_id,
                correlation_id=None,
                payload=dict(payload or {}),
                request_hash=_hash({"agent_id": agent_id, "step_id": step_id}),
                actor=actor,
                lease=True,
                approval_id=approval_id if gated else None,
                approval_binding=approval_binding if gated else None,
            )
            if gated:
                assert approvals is not None and approval_binding is not None
                if not approvals.clear_assignment_token(approval_id, token or ""):
                    raise ConflictError(
                        "could not finalize approval assignment token",
                        details={"approval_id": approval_id},
                    )
            return self.get(assignment["request_id"]) if gated else assignment

    def latest_assignment(self, mission_id: str, step_id: str) -> dict[str, Any] | None:
        return self.latest(mission_id, step_id, KIND_ASSIGNMENT)

    def heartbeat(self, mission_id: str, step_id: str, agent_id: str) -> dict[str, Any]:
        """Renew the lease on the step's open assignment. Only the assigned worker may renew.

        Refused once the lease has lapsed. A worker that missed its window has lost the
        step and must not keep acting on it.
        """
        assignment = self._assignment_for_worker(mission_id, step_id, agent_id)
        now = self._clock()
        until = shift(now, self._lease)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE mission_requests SET lease_expires_at = ?, last_heartbeat_at = ? "
                "WHERE request_id = ? AND state = 'open' AND agent_id = ? "
                "AND (lease_expires_at IS NULL OR lease_expires_at >= ?)",
                (until, now, assignment["request_id"], agent_id, now),
            )
            if cursor.rowcount != 1:
                raise ConflictError(
                    "lease has lapsed; the assignment is no longer held",
                    details={"step_id": step_id},
                )
            conn.execute(
                "INSERT INTO worker_health (agent_id, last_heartbeat_at, heartbeats, "
                "lease_expiries, updated_at) VALUES (?, ?, 1, 0, ?) "
                "ON CONFLICT(agent_id) DO UPDATE SET "
                "last_heartbeat_at = excluded.last_heartbeat_at, "
                "heartbeats = worker_health.heartbeats + 1, updated_at = excluded.updated_at",
                (agent_id, now, now),
            )
        return {"request_id": assignment["request_id"], "lease_expires_at": until}

    def expire_overdue_leases(self) -> list[dict[str, Any]]:
        """Expire open assignments whose worker stopped heartbeating. Returns what moved.

        The assignment is closed as ``expired`` through the normal compare-and-swap, so a
        late result from that worker is refused afterwards (fencing). Whether the step is
        retried or reconciled is decided by the dispatcher, from the step's idempotency.
        """
        now = self._clock()
        rows = self._db.query_all(
            "SELECT * FROM mission_requests WHERE kind = 'assignment' AND state = 'open' "
            "AND lease_expires_at IS NOT NULL AND lease_expires_at < ?",
            (now,),
        )
        expired: list[dict[str, Any]] = []
        for row in rows:
            item = self._decode(row)
            try:
                self._transition(
                    item,
                    EXPIRED,
                    from_states=(OPEN,),
                    actor="scheduler",
                    detail={"reason": "lease_expired", "agent_id": item["agent_id"]},
                )
            except ConflictError:  # another writer moved it first
                continue
            with self._db.transaction() as conn:
                conn.execute(
                    "INSERT INTO worker_health (agent_id, last_heartbeat_at, heartbeats, "
                    "lease_expiries, last_expired_at, updated_at) VALUES (?, NULL, 0, 1, ?, ?) "
                    "ON CONFLICT(agent_id) DO UPDATE SET "
                    "lease_expiries = worker_health.lease_expiries + 1, "
                    "last_expired_at = excluded.last_expired_at, updated_at = excluded.updated_at",
                    (item["agent_id"], now, now),
                )
            expired.append(
                {
                    "mission_id": item["mission_id"],
                    "step_id": item["step_id"],
                    "request_id": item["request_id"],
                    "agent_id": item["agent_id"],
                }
            )
        return expired

    def count_expired(self, mission_id: str, step_id: str) -> int:
        """How many assignments of this step expired (lease or deadline). Bounds re-dispatch."""
        row = self._db.query_one(
            "SELECT COUNT(*) AS n FROM mission_requests WHERE mission_id = ? AND step_id = ? "
            "AND kind = 'assignment' AND state = 'expired'",
            (mission_id, step_id),
        )
        return int(row["n"]) if row is not None else 0

    def worker_health(self, agent_id: str) -> dict[str, Any] | None:
        row = self._db.query_one("SELECT * FROM worker_health WHERE agent_id = ?", (agent_id,))
        return dict(row) if row is not None else None

    def close_assignment(
        self, assignment: dict[str, Any], to_state: str, *, actor: str, detail: dict[str, Any]
    ) -> dict[str, Any]:
        return self._transition(
            assignment, to_state, from_states=(OPEN,), actor=actor, detail=detail
        )

    def record_worker_result(
        self,
        mission_id: str,
        step_id: str,
        agent_id: str,
        *,
        correlation_id: str,
        outcome: str,
        output: str = "",
        error: str = "",
    ) -> tuple[dict[str, Any], bool]:
        if not correlation_id_valid(correlation_id):
            raise ValidationError(
                "a valid correlation_id is required", details={"field": "correlation_id"}
            )
        if outcome not in ("succeeded", "failed"):
            raise ValidationError("outcome must be succeeded or failed")
        if outcome == "succeeded" and (not isinstance(output, str) or not output.strip()):
            raise ValidationError("a succeeded outcome requires non-empty output")
        if len(output.encode("utf-8")) > MAX_OUTPUT:
            raise ValidationError(
                "output exceeds the size limit", details={"limit_bytes": MAX_OUTPUT}
            )
        if len(error) > MAX_ERROR:
            raise ValidationError("error exceeds the size limit")
        body = {"outcome": outcome, "output": output, "error": error}
        request_hash = _hash(body)
        # The replay is served only to the agent that owns the stored row. Looking up the row
        # first would let any worker with mission:work learn the owner, step, and state of a
        # request it does not hold, by presenting a known correlation id. A foreign caller
        # falls through to the ownership check below and is refused the same way as any
        # other non-assignee.
        existing = self._by_correlation(mission_id, correlation_id)
        if existing is not None and existing["agent_id"] == agent_id:
            return self._replay_or_conflict(existing, KIND_ASSIGNMENT, request_hash)
        assignment = self._assignment_for_worker(mission_id, step_id, agent_id)
        if existing is not None:
            # The caller holds the assignment but the correlation id belongs to another row.
            raise ConflictError(
                "correlation id was already used for a different request",
                details={"correlation_id": correlation_id},
            )
        pending = self._pending_block(mission_id, step_id)
        if pending is not None:
            raise ConflictError(
                "step has a pending clarification or handoff; it cannot report a result",
                details={"step_id": step_id, "pending_kind": pending["kind"]},
            )
        to_state = COMPLETED if outcome == "succeeded" else FAILED
        done = self._transition(
            assignment,
            to_state,
            from_states=(OPEN,),
            actor=agent_id,
            detail={"outcome": outcome},
            columns={
                "payload_json": canonical_json(body),
                "correlation_id": correlation_id,
                "request_hash": request_hash,
            },
        )
        return done, False

    # ------------------------------------------------------------ clarifications
    def create_clarification(
        self,
        mission_id: str,
        step_id: str,
        agent_id: str,
        *,
        correlation_id: str,
        question: str,
    ) -> tuple[dict[str, Any], bool]:
        if not correlation_id_valid(correlation_id):
            raise ValidationError(
                "a valid correlation_id is required", details={"field": "correlation_id"}
            )
        if not isinstance(question, str) or not question.strip() or len(question) > MAX_QUESTION:
            raise ValidationError(f"question must be 1-{MAX_QUESTION} characters")
        request_hash = _hash({"question": question})
        existing = self._by_correlation(mission_id, correlation_id)
        if existing is not None:
            return self._replay_or_conflict(existing, KIND_CLARIFICATION, request_hash)
        assignment = self._assignment_for_worker(mission_id, step_id, agent_id)
        if self._pending_block(mission_id, step_id) is not None:
            raise ConflictError(
                "step already has a pending clarification or handoff",
                details={"step_id": step_id},
            )
        row = self._insert(
            mission_id=mission_id,
            step_id=step_id,
            kind=KIND_CLARIFICATION,
            agent_id=agent_id,
            correlation_id=correlation_id,
            payload={"question": question, "assignment_id": assignment["request_id"]},
            request_hash=request_hash,
            actor=agent_id,
        )
        return row, False

    def answer_clarification(
        self, request_id: str, *, answer: str, actor: str
    ) -> tuple[dict[str, Any], bool]:
        if not isinstance(answer, str) or not answer.strip() or len(answer) > MAX_ANSWER:
            raise ValidationError(f"answer must be 1-{MAX_ANSWER} characters")
        row = self.get(request_id)
        if row["kind"] != KIND_CLARIFICATION:
            raise ConflictError(
                "request is not a clarification", details={"request_id": request_id}
            )
        if row["state"] == OPEN:
            done = self._transition(
                row,
                ANSWERED,
                from_states=(OPEN,),
                actor=actor,
                detail={"answered": True},
                columns={"payload_json": canonical_json({**row["payload"], "answer": answer})},
            )
            return done, False
        if row["state"] in (ANSWERED, DELIVERED) and row["payload"].get("answer") == answer:
            return row, True
        raise ConflictError(
            "clarification is not open for an answer",
            details={"request_id": request_id, "state": row["state"]},
        )

    def cancel_request(self, request_id: str, *, actor: str, reason: str = "") -> dict[str, Any]:
        row = self.get(request_id)
        if row["state"] not in (OPEN, ANSWERED, ACCEPTED):
            raise ConflictError(
                "request is already closed",
                details={"request_id": request_id, "state": row["state"]},
            )
        return self._transition(
            row,
            CANCELLED,
            from_states=(OPEN, ANSWERED, ACCEPTED),
            actor=actor,
            detail={"reason": reason[:MAX_REASON]},
        )

    def deliver_clarification(
        self, request_id: str, assignment_id: str, *, actor: str
    ) -> dict[str, Any]:
        """Mark an answered clarification delivered and attach the answer to the assignment.

        One transaction: the answer reaches the assignment's payload exactly when the
        clarification is marked delivered, so a crash cannot leave one without the other.
        """
        row = self.get(request_id)
        if row["state"] != ANSWERED:
            raise ConflictError(
                "clarification has no answer to deliver", details={"state": row["state"]}
            )
        assignment = self.get(assignment_id)
        if assignment["state"] != OPEN:
            raise ConflictError(
                "assignment is no longer open", details={"state": assignment["state"]}
            )
        now = self._clock()
        new_assignment_payload = {
            **assignment["payload"],
            "clarification": row["payload"]["answer"],
        }
        with self._db.transaction() as conn:
            moved = conn.execute(
                "UPDATE mission_requests SET state = ?, version = version + 1, updated_at = ? "
                "WHERE request_id = ? AND version = ? AND state = ?",
                (DELIVERED, now, request_id, row["version"], ANSWERED),
            ).rowcount
            if moved != 1:
                raise ConflictError(
                    "clarification changed concurrently", details={"request_id": request_id}
                )
            updated = conn.execute(
                "UPDATE mission_requests SET payload_json = ?, version = version + 1, "
                "updated_at = ? "
                "WHERE request_id = ? AND version = ? AND state = ?",
                (
                    canonical_json(new_assignment_payload),
                    now,
                    assignment_id,
                    assignment["version"],
                    OPEN,
                ),
            ).rowcount
            if updated != 1:
                raise ConflictError(
                    "assignment changed concurrently", details={"request_id": assignment_id}
                )
            self._append_event(conn, request_id, ANSWERED, DELIVERED, actor, {}, now)
        result = self.get(request_id)
        self._emit(result, actor)
        return result

    # ------------------------------------------------------------ handoffs
    def create_handoff(
        self,
        mission_id: str,
        step_id: str,
        agent_id: str,
        *,
        correlation_id: str,
        capability: str,
        reason: str,
        allowed_handoffs: Sequence[str],
        base_capability: str,
        known_capabilities: frozenset[str],
    ) -> tuple[dict[str, Any], bool]:
        if not correlation_id_valid(correlation_id):
            raise ValidationError(
                "a valid correlation_id is required", details={"field": "correlation_id"}
            )
        if not isinstance(capability, str) or not _CAPABILITY.match(capability):
            raise ValidationError("capability must be a short identifier")
        if not isinstance(reason, str) or len(reason) > MAX_REASON:
            raise ValidationError(f"reason must be at most {MAX_REASON} characters")
        request_hash = _hash({"capability": capability, "reason": reason})
        existing = self._by_correlation(mission_id, correlation_id)
        if existing is not None:
            return self._replay_or_conflict(existing, KIND_HANDOFF, request_hash)
        assignment = self._assignment_for_worker(mission_id, step_id, agent_id)
        if capability not in known_capabilities:
            raise ValidationError(
                "handoff target capability is not registered",
                details={"capability": capability},
            )
        if capability not in allowed_handoffs:
            raise PermissionDeniedError(
                "handoff to this capability is not allowed for this step",
                details={"capability": capability, "reason": "not_allowed"},
            )
        if self._pending_block(mission_id, step_id) is not None:
            raise ConflictError(
                "step already has a pending clarification or handoff",
                details={"step_id": step_id},
            )
        previous = self._list_step(mission_id, step_id, KIND_HANDOFF)
        used = {base_capability} | {h["payload"].get("capability") for h in previous}
        if capability in used:
            raise ConflictError(
                "handoff loop refused: capability already used for this step",
                details={"capability": capability, "reason": "loop"},
            )
        if len(previous) >= self._max_handoffs:
            raise ConflictError(
                "handoff limit reached for this step",
                details={"max_handoffs": self._max_handoffs, "reason": "hop_limit"},
            )
        row = self._insert(
            mission_id=mission_id,
            step_id=step_id,
            kind=KIND_HANDOFF,
            agent_id=agent_id,
            correlation_id=correlation_id,
            payload={
                "capability": capability,
                "reason": reason,
                "assignment_id": assignment["request_id"],
            },
            request_hash=request_hash,
            actor=agent_id,
        )
        return row, False

    def open_handoff(self, mission_id: str, step_id: str) -> dict[str, Any] | None:
        for item in reversed(self._list_step(mission_id, step_id, KIND_HANDOFF)):
            if item["state"] == OPEN:
                return item
        return None

    def accepted_handoff(self, mission_id: str, step_id: str) -> dict[str, Any] | None:
        for item in reversed(self._list_step(mission_id, step_id, KIND_HANDOFF)):
            if item["state"] == ACCEPTED:
                return item
        return None

    def accept_handoff(self, request_id: str, *, actor: str) -> dict[str, Any]:
        row = self.get(request_id)
        return self._transition(row, ACCEPTED, from_states=(OPEN,), actor=actor, detail={})

    def assign_handoff(self, request_id: str, to_agent_id: str, *, actor: str) -> dict[str, Any]:
        row = self.get(request_id)
        return self._transition(
            row,
            ASSIGNED,
            from_states=(ACCEPTED,),
            actor=actor,
            detail={"to_agent_id": to_agent_id},
            columns={"to_agent_id": to_agent_id},
        )

    def held_agents(self, mission_id: str, step_id: str) -> set[str]:
        """Every agent that has held this step (assignments and handoff requesters)."""
        agents = {a["agent_id"] for a in self._list_step(mission_id, step_id, KIND_ASSIGNMENT)}
        for handoff in self._list_step(mission_id, step_id, KIND_HANDOFF):
            agents.add(handoff["agent_id"])
            if handoff["to_agent_id"]:
                agents.add(handoff["to_agent_id"])
        return agents

    # ------------------------------------------------------------ sweeps and reads
    def expire_due(self) -> int:
        """Expire every open request past its deadline. Returns how many this call moved."""
        rows = self._db.query_all("SELECT request_id FROM mission_requests WHERE state = 'open'")
        moved = 0
        for row in rows:
            before = self._load(row["request_id"])
            if before is None or before["state"] != OPEN:
                continue
            after = self.get(row["request_id"])  # expires lazily when the deadline has passed
            if after["state"] == EXPIRED:
                moved += 1
        return moved

    def cancel_mission(self, mission_id: str, *, actor: str) -> int:
        rows = self._db.query_all(
            "SELECT request_id FROM mission_requests WHERE mission_id = ? "
            "AND state IN ('open', 'answered', 'accepted')",
            (mission_id,),
        )
        cancelled = 0
        for row in rows:
            current = self.get(row["request_id"])
            if current["state"] in (OPEN, ANSWERED, ACCEPTED):
                try:
                    self.cancel_request(
                        current["request_id"], actor=actor, reason="mission cancelled"
                    )
                    cancelled += 1
                except ConflictError:
                    continue
        return cancelled

    def answered_clarifications(self, mission_id: str) -> dict[str, dict[str, str]]:
        """Answered (not yet delivered) clarifications, keyed by step, for a resume."""
        out: dict[str, dict[str, str]] = {}
        rows = self._db.query_all(
            "SELECT request_id, step_id FROM mission_requests "
            "WHERE mission_id = ? AND kind = ? AND state = ? ORDER BY rowid",
            (mission_id, KIND_CLARIFICATION, ANSWERED),
        )
        for row in rows:
            item = self.get(row["request_id"])
            if item["state"] == ANSWERED:
                out[row["step_id"]] = {
                    "request_id": item["request_id"],
                    "answer": item["payload"]["answer"],
                }
        return out

    def list_for_mission(self, mission_id: str, *, kind: str | None = None) -> list[dict[str, Any]]:
        if kind is not None and kind not in KINDS:
            raise ValidationError("unknown request kind", details={"kind": kind})
        if kind is None:
            rows = self._db.query_all(
                "SELECT request_id FROM mission_requests WHERE mission_id = ? ORDER BY rowid",
                (mission_id,),
            )
        else:
            rows = self._db.query_all(
                "SELECT request_id FROM mission_requests WHERE mission_id = ? AND kind = ? "
                "ORDER BY rowid",
                (mission_id, kind),
            )
        return [self.get(row["request_id"]) for row in rows]

    def history(self, request_id: str) -> list[dict[str, Any]]:
        self.get(request_id)
        rows = self._db.query_all(
            "SELECT seq, from_state, to_state, actor, detail_json, created_at "
            "FROM mission_request_events WHERE request_id = ? ORDER BY seq",
            (request_id,),
        )
        return [
            {
                "seq": int(r["seq"]),
                "from_state": r["from_state"],
                "to_state": r["to_state"],
                "actor": r["actor"],
                "detail": _json_obj(r["detail_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]


def _json_obj(text: str) -> dict[str, Any]:
    import json

    value = json.loads(text)
    return value if isinstance(value, dict) else {}


__all__ = [
    "ACCEPTED",
    "ANSWERED",
    "ASSIGNED",
    "CANCELLED",
    "COMPLETED",
    "DELIVERED",
    "EXPIRED",
    "FAILED",
    "HANDED_OFF",
    "KIND_ASSIGNMENT",
    "KIND_CLARIFICATION",
    "KIND_HANDOFF",
    "MAX_ANSWER",
    "MAX_QUESTION",
    "OPEN",
    "MissionRequestStore",
    "correlation_id_valid",
]
