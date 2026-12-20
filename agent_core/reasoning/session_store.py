"""Canonical SQLite-backed persistence for iterative reasoning sessions."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from typing import Any

from agent_core.errors import ConflictError, NotFoundError
from agent_core.persistence.database import SqliteDatabase
from agent_core.reasoning.lifecycle_models import (
    TERMINAL_REASONING_STATES,
    ReasoningOutcome,
    ReasoningSession,
    ReasoningState,
)


class SqliteReasoningSessionStore:
    """Persist ReasoningSession snapshots in the canonical SQLite database.

    Guarantees:
      - Optimistic concurrency control via ``revision``.
      - Late-result fencing via ``active_attempt_id``.
      - Terminal states cannot be overwritten by stale/late updates.
      - Sensitive keys/values are redacted via ``ReasoningSession.to_snapshot()``.
    """

    def __init__(self, db: SqliteDatabase) -> None:
        self._db = db

    def create(self, session: ReasoningSession) -> ReasoningSession:
        now = time.time()
        stored = replace(session, revision=1, created_at=session.created_at or now, updated_at=now)
        payload = json.dumps(stored.to_snapshot(), separators=(",", ":"), default=str)
        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT session_id FROM reasoning_sessions WHERE session_id = ?",
                (stored.session_id,),
            ).fetchone()
            if existing is not None:
                raise ConflictError(f"Reasoning session already exists: {stored.session_id}")
            conn.execute(
                """
                INSERT INTO reasoning_sessions (
                    session_id, task_id, agent_id, conversation_session_id,
                    state, outcome, iteration, revision, active_attempt_id,
                    cancel_requested, deadline_at, snapshot_json,
                    created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    stored.session_id,
                    stored.task_id,
                    stored.agent_id,
                    stored.conversation_session_id,
                    stored.state.value,
                    stored.outcome.value if stored.outcome is not None else None,
                    stored.iteration,
                    stored.revision,
                    stored.active_attempt_id,
                    1 if stored.cancel_requested else 0,
                    stored.deadline_at,
                    payload,
                    stored.created_at,
                    stored.updated_at,
                    stored.completed_at,
                ),
            )
        return stored

    def get(self, session_id: str) -> ReasoningSession:
        row = self._db.query_one(
            "SELECT snapshot_json FROM reasoning_sessions WHERE session_id = ?",
            (session_id,),
        )
        if row is None:
            raise NotFoundError(f"Reasoning session not found: {session_id}")
        return ReasoningSession.from_snapshot(json.loads(row["snapshot_json"]))

    def list_sessions(
        self,
        *,
        task_id: str | None = None,
        agent_id: str | None = None,
        state: ReasoningState | None = None,
        limit: int = 100,
    ) -> list[ReasoningSession]:
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if agent_id is not None:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        if state is not None:
            clauses.append("state = ?")
            params.append(state.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 1000)))
        rows = self._db.query_all(
            f"""
            SELECT snapshot_json FROM reasoning_sessions
            {where}
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            tuple(params),
        )
        return [ReasoningSession.from_snapshot(json.loads(r["snapshot_json"])) for r in rows]

    def save(
        self,
        session: ReasoningSession,
        *,
        expected_revision: int | None = None,
        fenced_attempt_id: str | None = None,
    ) -> ReasoningSession:
        """Persist updated session state with optimistic concurrency and attempt fencing."""
        now = time.time()
        rev_to_check = session.revision if expected_revision is None else expected_revision
        with self._db.transaction() as conn:
            row = conn.execute(
                """
                SELECT revision, state, active_attempt_id
                FROM reasoning_sessions
                WHERE session_id = ?
                """,
                (session.session_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Reasoning session not found: {session.session_id}")

            current_rev = int(row["revision"])
            current_state = ReasoningState(row["state"])
            current_attempt = row["active_attempt_id"]

            if current_state in TERMINAL_REASONING_STATES and session.state != current_state:
                raise ConflictError(
                    f"Cannot overwrite terminal reasoning state {current_state.value!r} "
                    f"with {session.state.value!r}"
                )
            if fenced_attempt_id is not None and current_attempt not in (None, fenced_attempt_id):
                raise ConflictError(
                    f"Stale attempt {fenced_attempt_id!r} rejected; "
                    f"active attempt is {current_attempt!r}"
                )
            if current_rev != rev_to_check:
                raise ConflictError(
                    f"Reasoning session {session.session_id!r} revision conflict: "
                    f"expected {rev_to_check}, current {current_rev}"
                )

            next_rev = current_rev + 1
            updated = replace(
                session,
                revision=next_rev,
                updated_at=now,
                completed_at=(
                    session.completed_at
                    if session.completed_at is not None
                    else (now if session.state in TERMINAL_REASONING_STATES else None)
                ),
            )
            payload = json.dumps(updated.to_snapshot(), separators=(",", ":"), default=str)
            cursor = conn.execute(
                """
                UPDATE reasoning_sessions
                SET state = ?, outcome = ?, iteration = ?, revision = ?,
                    active_attempt_id = ?, cancel_requested = ?, deadline_at = ?,
                    snapshot_json = ?, updated_at = ?, completed_at = ?
                WHERE session_id = ? AND revision = ?
                """,
                (
                    updated.state.value,
                    updated.outcome.value if updated.outcome is not None else None,
                    updated.iteration,
                    updated.revision,
                    updated.active_attempt_id,
                    1 if updated.cancel_requested else 0,
                    updated.deadline_at,
                    payload,
                    updated.updated_at,
                    updated.completed_at,
                    updated.session_id,
                    rev_to_check,
                ),
            )
            if cursor.rowcount != 1:
                raise ConflictError(
                    f"Reasoning session {session.session_id!r} concurrent modification detected"
                )
            return updated

    def request_cancel(
        self, session_id: str, *, reason: str = "cancelled by caller"
    ) -> ReasoningSession:
        """Persist cooperative cancellation flag; if paused or non-executing, transition cleanly."""
        current = self.get(session_id)
        if current.is_terminal:
            return current
        notes = (*current.recovery_notes, reason)
        if current.state in (
            ReasoningState.CREATED,
            ReasoningState.AWAITING_CLARIFICATION,
        ):
            updated = current.transition(
                ReasoningState.CANCELLED,
                outcome=ReasoningOutcome.CANCELLED,
                cancel_requested=True,
                active_attempt_id=None,
                recovery_notes=notes,
            )
        else:
            updated = replace(current, cancel_requested=True, recovery_notes=notes)
        return self.save(updated, expected_revision=current.revision)

    def delete(self, session_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM reasoning_sessions WHERE session_id = ?", (session_id,))
