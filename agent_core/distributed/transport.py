"""Durable work transport for distributed workers.

A message moves ``ready -> leased -> done`` or, after its attempts are exhausted,
``-> dead`` (dead-letter). The transport is backed by the same database as the rest of
Agent Core, so every state change shares a transaction with the mission state it affects.

Guarantees, all enforced inside ``BEGIN IMMEDIATE`` transactions so they hold across
independent processes sharing one database file:

* **Dedupe:** ``message_id`` is the primary key. Re-enqueueing a message is a no-op.
* **Fencing:** each lease increments the message's ``fence``. ``renew``, ``nack``, and
  ``complete`` must present the current owner, fence, and an unexpired lease; otherwise
  they raise :class:`StaleLeaseError` and nothing is written.
* **Exactly one commit path:** :meth:`SqlTransport.complete` runs the caller's result
  write inside the same transaction as the ``done`` transition. A stale holder never
  reaches the write.
* **Duplicate delivery:** completing a message again with the same owner and fence returns
  ``"duplicate"`` and runs nothing.
* **Capacity:** ``lease`` refuses to exceed the node's capacity or the global in-flight
  limit. Draining or unavailable nodes receive no new work.
* **Retries:** failed or expired attempts retry with exponential backoff until
  ``max_attempts``, then dead-letter.

Timestamps are stored with a fixed-width format so SQL string comparison is correct.
Note that :func:`agent_core.clock.format_iso` omits microseconds when they are zero, so it
must not be used for stored comparison keys.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ..clock import Clock, SystemClock
from ..errors import AuthenticationError, ConflictError, NotFoundError, ValidationError

_NODE_STATES = frozenset({"active", "draining", "unavailable", "retired"})


class StaleLeaseError(ConflictError):
    """The caller does not hold the current lease (wrong owner, fence, or expired)."""


def _stamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_stamp(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


def _token_hash(token: str) -> str:
    # Node tokens are random secrets (see generate_node_token), not passwords, so a plain
    # SHA-256 digest is sufficient; the token itself is never stored.
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_node_token() -> str:
    """Return a new high-entropy node credential. Give it to the node once; store nothing."""
    return secrets.token_urlsafe(32)


@dataclass(frozen=True, slots=True)
class Lease:
    message_id: str
    queue: str
    body: dict[str, Any]
    attempts: int
    fence: int
    owner: str
    expires_at: str


class SqlTransport:
    """Durable, fenced, dead-lettering work queue on the shared Agent Core database."""

    def __init__(
        self,
        db: Any,
        *,
        clock: Clock | None = None,
        lease_seconds: float = 30.0,
        max_attempts: int = 5,
        backoff_base_seconds: float = 1.0,
        backoff_cap_seconds: float = 300.0,
    ) -> None:
        if lease_seconds <= 0:
            raise ValidationError("lease_seconds must be positive")
        if max_attempts < 1:
            raise ValidationError("max_attempts must be at least 1")
        if backoff_base_seconds < 0 or backoff_cap_seconds < backoff_base_seconds:
            raise ValidationError("backoff must satisfy 0 <= base <= cap")
        self._db = db
        self._clock = clock or SystemClock()
        self._lease_seconds = lease_seconds
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base_seconds
        self._backoff_cap = backoff_cap_seconds

    # ------------------------------------------------------------------ helpers
    def _now(self) -> datetime:
        return self._clock.now()

    def _backoff(self, attempts: int) -> float:
        return min(self._backoff_base * (2 ** max(attempts - 1, 0)), self._backoff_cap)

    def _authenticate(self, conn: Any, node_id: str, token: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM worker_nodes WHERE node_id = ?", (node_id,)).fetchone()
        if row is None or not hmac.compare_digest(row["token_hash"], _token_hash(token)):
            # The same message for unknown node and wrong token: no node enumeration.
            raise AuthenticationError("node authentication failed")
        return dict(row)

    def _retry_or_dead(
        self,
        conn: Any,
        row: Any,
        now: datetime,
        error: str,
        *,
        failed_at: datetime | None = None,
    ) -> str:
        """Retry or dead-letter an attempt. Backoff counts from ``failed_at`` (default: now)."""
        attempts = int(row["attempts"])
        if attempts >= int(row["max_attempts"]):
            conn.execute(
                """
                UPDATE transport_messages
                SET state = 'dead', lease_owner = NULL, lease_expires_at = NULL,
                    last_error = ?, updated_at = ?
                WHERE message_id = ?
                """,
                (error, _stamp(now), row["message_id"]),
            )
            return "dead"
        base = failed_at or now
        visible = base + timedelta(seconds=self._backoff(attempts))
        conn.execute(
            """
            UPDATE transport_messages
            SET state = 'ready', lease_owner = NULL, lease_expires_at = NULL,
                visible_at = ?, last_error = ?, updated_at = ?
            WHERE message_id = ?
            """,
            (_stamp(visible), error, _stamp(now), row["message_id"]),
        )
        return "retry"

    def _reap_expired(self, conn: Any, now: datetime, queue: str | None) -> list[str]:
        sql = "SELECT * FROM transport_messages WHERE state = 'leased' AND lease_expires_at <= ?"
        params: tuple[Any, ...] = (_stamp(now),)
        if queue is not None:
            sql += " AND queue = ?"
            params = (*params, queue)
        reaped: list[str] = []
        for row in conn.execute(sql, params).fetchall():
            # Backoff counts from when the lease expired, not from when it was reaped.
            expired_at = _parse_stamp(str(row["lease_expires_at"]))
            self._retry_or_dead(conn, row, now, "lease_expired", failed_at=expired_at)
            reaped.append(str(row["message_id"]))
        return reaped

    def _owned_row(
        self, conn: Any, message_id: str, node_id: str, fence: int, now: datetime
    ) -> Any:
        row = conn.execute(
            "SELECT * FROM transport_messages WHERE message_id = ?", (message_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError("transport message not found")
        if (
            row["state"] != "leased"
            or row["lease_owner"] != node_id
            or int(row["fence"]) != fence
            or row["lease_expires_at"] is None
            or row["lease_expires_at"] <= _stamp(now)
        ):
            raise StaleLeaseError(
                "caller does not hold the current lease",
                details={"message_id": message_id, "fence": fence},
            )
        return row

    # ------------------------------------------------------------------ nodes
    def register_node(self, node_id: str, *, token: str, capacity: int) -> None:
        """Create or update a node. Rotating the token invalidates the previous one."""
        if not node_id.strip():
            raise ValidationError("node_id must be non-empty")
        if not token or len(token) < 32:
            raise ValidationError("node token must be at least 32 characters")
        if capacity < 0:
            raise ValidationError("node capacity must be zero or more")
        now = _stamp(self._now())
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO worker_nodes
                    (node_id, token_hash, capacity, state, last_heartbeat_at, registered_at,
                     updated_at)
                VALUES (?, ?, ?, 'active', ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    token_hash = excluded.token_hash,
                    capacity = excluded.capacity,
                    state = 'active',
                    last_heartbeat_at = excluded.last_heartbeat_at,
                    updated_at = excluded.updated_at
                """,
                (node_id, _token_hash(token), capacity, now, now, now),
            )

    def heartbeat(self, node_id: str, *, token: str) -> str:
        """Record liveness. An unavailable node that heartbeats again becomes active."""
        now = self._now()
        with self._db.transaction() as conn:
            node = self._authenticate(conn, node_id, token)
            state = node["state"]
            if state == "unavailable":
                state = "active"
            if state == "retired":
                raise StaleLeaseError("node is retired", details={"node_id": node_id})
            conn.execute(
                "UPDATE worker_nodes SET state = ?, last_heartbeat_at = ?, updated_at = ? "
                "WHERE node_id = ?",
                (state, _stamp(now), _stamp(now), node_id),
            )
        return str(state)

    def set_node_state(self, node_id: str, state: str) -> None:
        """Operator control: ``draining`` stops new leases; ``retired`` also refuses heartbeats."""
        if state not in _NODE_STATES - {"unavailable"}:
            raise ValidationError("node state must be active, draining, or retired")
        now = _stamp(self._now())
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE worker_nodes SET state = ?, updated_at = ? WHERE node_id = ?",
                (state, now, node_id),
            )
            if cur.rowcount == 0:
                raise NotFoundError("node not found")

    def bind_agent(self, node_id: str, agent_id: str) -> None:
        """Allow ``node_id`` to execute work for ``agent_id``. Idempotent."""
        if not agent_id.strip():
            raise ValidationError("agent_id must be non-empty")
        now = _stamp(self._now())
        with self._db.transaction() as conn:
            if (
                conn.execute("SELECT 1 FROM worker_nodes WHERE node_id = ?", (node_id,)).fetchone()
                is None
            ):
                raise NotFoundError("node not found")
            conn.execute(
                "INSERT OR IGNORE INTO worker_node_agents (node_id, agent_id, bound_at) "
                "VALUES (?, ?, ?)",
                (node_id, agent_id, now),
            )

    def unbind_agent(self, node_id: str, agent_id: str) -> None:
        """Withdraw a binding. A node that loses it can no longer lease or complete that work."""
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM worker_node_agents WHERE node_id = ? AND agent_id = ?",
                (node_id, agent_id),
            )

    def is_bound(self, node_id: str, agent_id: str) -> bool:
        row = self._db.query_one(
            "SELECT 1 FROM worker_node_agents WHERE node_id = ? AND agent_id = ?",
            (node_id, agent_id),
        )
        return row is not None

    def mark_unavailable_nodes(self, *, older_than_seconds: float) -> list[str]:
        """Mark nodes with stale heartbeats unavailable and expire their leases.

        Expiring the leases makes the work reclaimable at once. The old holder cannot commit
        because its fence no longer matches an unexpired lease.
        """
        now = self._now()
        cutoff = _stamp(now - timedelta(seconds=older_than_seconds))
        marked: list[str] = []
        with self._db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT node_id FROM worker_nodes
                WHERE state IN ('active', 'draining') AND last_heartbeat_at < ?
                """,
                (cutoff,),
            ).fetchall()
            for row in rows:
                node_id = str(row["node_id"])
                conn.execute(
                    "UPDATE worker_nodes SET state = 'unavailable', updated_at = ? "
                    "WHERE node_id = ?",
                    (_stamp(now), node_id),
                )
                conn.execute(
                    """
                    UPDATE transport_messages SET lease_expires_at = ?, updated_at = ?
                    WHERE state = 'leased' AND lease_owner = ?
                    """,
                    (_stamp(now), _stamp(now), node_id),
                )
                marked.append(node_id)
        return marked

    # ------------------------------------------------------------------ messages
    def enqueue(
        self,
        queue: str,
        body: dict[str, Any],
        *,
        message_id: str,
        priority: int = 0,
        max_attempts: int | None = None,
    ) -> bool:
        """Add a message. Returns False when ``message_id`` already exists (deduplicated)."""
        if not queue.strip() or not message_id.strip():
            raise ValidationError("queue and message_id must be non-empty")
        attempts_cap = self._max_attempts if max_attempts is None else max_attempts
        if attempts_cap < 1:
            raise ValidationError("max_attempts must be at least 1")
        try:
            body_json = json.dumps(body, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise ValidationError("message body must be JSON-serializable") from exc
        now = _stamp(self._now())
        with self._db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO transport_messages
                    (message_id, queue, body_json, state, priority, attempts, max_attempts,
                     fence, visible_at, created_at, updated_at)
                VALUES (?, ?, ?, 'ready', ?, 0, ?, 0, ?, ?, ?)
                """,
                (message_id, queue, body_json, priority, attempts_cap, now, now, now),
            )
            return bool(cur.rowcount == 1)

    def lease(
        self,
        queue: str,
        node_id: str,
        *,
        token: str,
        limit: int = 1,
        global_limit: int | None = None,
        require_binding: bool = False,
    ) -> list[Lease]:
        """Lease up to ``limit`` ready messages to an authenticated, active node.

        Capacity is checked in the same transaction as the claim, so independent processes
        cannot oversubscribe the node or the global limit. With ``require_binding`` the node
        may claim only messages whose ``body.agent_id`` is bound to it (see :meth:`bind_agent`),
        so a node never receives work, or artifact references, meant for another agent.
        """
        if limit < 1:
            raise ValidationError("limit must be at least 1")
        if global_limit is not None and global_limit < 0:
            raise ValidationError("global_limit must be zero or more")
        now = self._now()
        now_s = _stamp(now)
        expires = _stamp(now + timedelta(seconds=self._lease_seconds))
        with self._db.transaction() as conn:
            node = self._authenticate(conn, node_id, token)
            # Reclaim expired leases first so their capacity is free and they can be retried.
            self._reap_expired(conn, now, queue)
            if node["state"] != "active":
                return []
            in_flight_node = int(
                conn.execute(
                    "SELECT COUNT(*) FROM transport_messages "
                    "WHERE state = 'leased' AND lease_owner = ?",
                    (node_id,),
                ).fetchone()[0]
            )
            allowed = min(limit, int(node["capacity"]) - in_flight_node)
            if global_limit is not None:
                in_flight_all = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM transport_messages WHERE state = 'leased'"
                    ).fetchone()[0]
                )
                allowed = min(allowed, global_limit - in_flight_all)
            if allowed <= 0:
                return []
            binding_sql = ""
            binding_params: tuple[Any, ...] = ()
            if require_binding:
                binding_sql = (
                    " AND json_extract(body_json, '$.agent_id') IN "
                    "(SELECT agent_id FROM worker_node_agents WHERE node_id = ?)"
                )
                binding_params = (node_id,)
            candidates = conn.execute(
                f"""
                SELECT message_id FROM transport_messages
                WHERE queue = ? AND state = 'ready' AND visible_at <= ?{binding_sql}
                ORDER BY priority DESC, created_at, message_id
                LIMIT ?
                """,
                (queue, now_s, *binding_params, allowed),
            ).fetchall()
            leases: list[Lease] = []
            for candidate in candidates:
                message_id = str(candidate["message_id"])
                conn.execute(
                    """
                    UPDATE transport_messages
                    SET state = 'leased', attempts = attempts + 1, fence = fence + 1,
                        lease_owner = ?, lease_expires_at = ?, updated_at = ?
                    WHERE message_id = ? AND state = 'ready'
                    """,
                    (node_id, expires, now_s, message_id),
                )
                row = conn.execute(
                    "SELECT * FROM transport_messages WHERE message_id = ?", (message_id,)
                ).fetchone()
                leases.append(
                    Lease(
                        message_id=message_id,
                        queue=str(row["queue"]),
                        body=json.loads(row["body_json"]),
                        attempts=int(row["attempts"]),
                        fence=int(row["fence"]),
                        owner=node_id,
                        expires_at=expires,
                    )
                )
            return leases

    def renew(self, message_id: str, node_id: str, *, token: str, fence: int) -> str:
        """Extend a live lease. Returns the new expiry; raises if the lease was lost."""
        now = self._now()
        expires = _stamp(now + timedelta(seconds=self._lease_seconds))
        with self._db.transaction() as conn:
            self._authenticate(conn, node_id, token)
            self._owned_row(conn, message_id, node_id, fence, now)
            conn.execute(
                "UPDATE transport_messages SET lease_expires_at = ?, updated_at = ? "
                "WHERE message_id = ?",
                (expires, _stamp(now), message_id),
            )
        return expires

    def complete(
        self,
        message_id: str,
        node_id: str,
        *,
        token: str,
        fence: int,
        apply: Callable[[], None] | None = None,
    ) -> str:
        """Commit a result and mark the message done, atomically.

        ``apply`` runs inside the same transaction, only after the fence check passes. A
        stale holder raises :class:`StaleLeaseError` before ``apply`` runs. Returns
        ``"completed"``, or ``"duplicate"`` when this owner and fence already completed the
        message (``apply`` is not run again).
        """
        now = self._now()
        with self._db.transaction() as conn:
            self._authenticate(conn, node_id, token)
            row = conn.execute(
                "SELECT * FROM transport_messages WHERE message_id = ?", (message_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError("transport message not found")
            if row["state"] == "done":
                if row["lease_owner"] == node_id and int(row["fence"]) == fence:
                    return "duplicate"
                raise StaleLeaseError(
                    "message already completed by another lease",
                    details={"message_id": message_id},
                )
            self._owned_row(conn, message_id, node_id, fence, now)
            if apply is not None:
                apply()
            conn.execute(
                "UPDATE transport_messages SET state = 'done', lease_expires_at = NULL, "
                "last_error = NULL, updated_at = ? WHERE message_id = ?",
                (_stamp(now), message_id),
            )
        return "completed"

    def nack(
        self,
        message_id: str,
        node_id: str,
        *,
        token: str,
        fence: int,
        error: str,
    ) -> str:
        """Report a failed attempt. Returns ``"retry"`` or ``"dead"``."""
        now = self._now()
        with self._db.transaction() as conn:
            self._authenticate(conn, node_id, token)
            row = self._owned_row(conn, message_id, node_id, fence, now)
            return self._retry_or_dead(conn, row, now, error[:500])

    def reap_expired(self, queue: str | None = None) -> list[str]:
        """Reclaim expired leases now (also run automatically on every ``lease``)."""
        now = self._now()
        with self._db.transaction() as conn:
            return self._reap_expired(conn, now, queue)

    # ------------------------------------------------------------------ inspection
    def get(self, message_id: str) -> dict[str, Any] | None:
        row = self._db.query_one(
            "SELECT * FROM transport_messages WHERE message_id = ?", (message_id,)
        )
        if row is None:
            return None
        out = dict(row)
        out["body"] = json.loads(out.pop("body_json"))
        return out

    def dead_letters(self, queue: str) -> list[dict[str, Any]]:
        rows = self._db.query_all(
            "SELECT message_id, attempts, last_error, updated_at FROM transport_messages "
            "WHERE queue = ? AND state = 'dead' ORDER BY updated_at, message_id",
            (queue,),
        )
        return [dict(row) for row in rows]

    def counts(self, queue: str) -> dict[str, int]:
        rows = self._db.query_all(
            "SELECT state, COUNT(*) AS n FROM transport_messages WHERE queue = ? GROUP BY state",
            (queue,),
        )
        return {str(row["state"]): int(row["n"]) for row in rows}

    def node(self, node_id: str) -> dict[str, Any] | None:
        row = self._db.query_one("SELECT * FROM worker_nodes WHERE node_id = ?", (node_id,))
        if row is None:
            return None
        out = dict(row)
        out.pop("token_hash", None)
        return out
