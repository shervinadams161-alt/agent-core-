"""SQLite persistence for multi-step plans (migration v8, ``plans`` table).

The store persists whole :class:`~agent_core.planning.spec.PlanRecord`
documents: the current revision's steps, the verification report, the
revision history and the execution linkage (task, pending approval, error,
result).  Writes are optimistic on ``(id, revision, updated_at)``: a stale
writer (an executor racing a cancel or a concurrent revision) gets
``False`` back instead of silently overwriting newer state.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any

from ..clock import format_iso
from ..persistence.database import SqliteDatabase
from .spec import PlanRecord

_COLUMNS = (
    "id, goal, status, revision, strategy, steps_json, verification_json, history_json, "
    "owner_agent_id, agent_id, session_id, task_id, pending_approval_id, error, result, "
    "created_at, updated_at"
)


def _row_to_plan(row: sqlite3.Row) -> PlanRecord:
    return PlanRecord.from_dict(
        {
            "id": row["id"],
            "goal": row["goal"],
            "status": row["status"],
            "revision": int(row["revision"]),
            "strategy": row["strategy"],
            "steps": json.loads(row["steps_json"]),
            "verification": json.loads(row["verification_json"]),
            "history": json.loads(row["history_json"]),
            "owner_agent_id": row["owner_agent_id"],
            "agent_id": row["agent_id"],
            "session_id": row["session_id"],
            "task_id": row["task_id"],
            "pending_approval_id": row["pending_approval_id"],
            "error": json.loads(row["error"]) if row["error"] else None,
            "result": json.loads(row["result"]) if row["result"] else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
    )


class SqlitePlanStore:
    """Persist and query plan records."""

    def __init__(self, db: SqliteDatabase) -> None:
        self._db = db
        self._lock = threading.RLock()

    def add(self, plan: PlanRecord) -> None:
        with self._lock, self._db.transaction() as conn:
            conn.execute(
                f"""
                INSERT INTO plans ({_COLUMNS})
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                self._params(plan),
            )

    def save(
        self,
        plan: PlanRecord,
        *,
        expected_revision: int,
        expected_updated_at: Any | None = None,
    ) -> bool:
        """Compare-and-set update of ``plan``.

        The write wins when the stored row still matches ``expected_revision``
        and, when ``expected_updated_at`` is supplied, the exact ``updated_at``
        the caller read.  A new revision (new step list) is expected to bump
        ``revision``; a same-revision update (status, task, result, error,
        approval) relies on ``updated_at`` so two concurrent writers holding the
        same snapshot cannot both win.  Callers pass the ``updated_at`` of the
        record they based their change on.
        """
        sql = """
                UPDATE plans
                   SET goal = ?, status = ?, revision = ?, strategy = ?, steps_json = ?,
                       verification_json = ?, history_json = ?, owner_agent_id = ?, agent_id = ?,
                       session_id = ?, task_id = ?, pending_approval_id = ?, error = ?,
                       result = ?, updated_at = ?
                 WHERE id = ? AND revision = ?
                """
        params: list[Any] = [
            plan.goal,
            plan.status.value,
            plan.revision,
            plan.strategy,
            json.dumps([step.to_dict() for step in plan.steps], sort_keys=True),
            json.dumps(plan.verification.to_dict(), sort_keys=True),
            json.dumps([entry.to_dict() for entry in plan.history], sort_keys=True),
            plan.owner_agent_id,
            plan.agent_id,
            plan.session_id,
            plan.task_id,
            plan.pending_approval_id,
            json.dumps(plan.error, sort_keys=True) if plan.error is not None else None,
            json.dumps(plan.result, sort_keys=True) if plan.result is not None else None,
            format_iso(plan.updated_at),
            plan.id,
            expected_revision,
        ]
        if expected_updated_at is not None:
            sql += " AND updated_at = ?"
            params.append(format_iso(expected_updated_at))
        with self._lock, self._db.transaction() as conn:
            cursor = conn.execute(sql, tuple(params))
            return cursor.rowcount == 1

    def get(self, plan_id: str) -> PlanRecord | None:
        row = self._db.query_one(f"SELECT {_COLUMNS} FROM plans WHERE id = ?", (plan_id,))
        return _row_to_plan(row) if row else None

    def list(
        self,
        *,
        status: str | None = None,
        owner_agent_id: str | None = None,
        agent_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[PlanRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if owner_agent_id is not None:
            clauses.append("owner_agent_id = ?")
            params.append(owner_agent_id)
        if agent_id is not None:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT {_COLUMNS} FROM plans{where} ORDER BY created_at DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            params.append(offset)
        rows = self._db.query_all(sql, tuple(params))
        return [_row_to_plan(row) for row in rows]

    @staticmethod
    def _params(plan: PlanRecord) -> tuple[Any, ...]:
        return (
            plan.id,
            plan.goal,
            plan.status.value,
            plan.revision,
            plan.strategy,
            json.dumps([step.to_dict() for step in plan.steps], sort_keys=True),
            json.dumps(plan.verification.to_dict(), sort_keys=True),
            json.dumps([entry.to_dict() for entry in plan.history], sort_keys=True),
            plan.owner_agent_id,
            plan.agent_id,
            plan.session_id,
            plan.task_id,
            plan.pending_approval_id,
            json.dumps(plan.error, sort_keys=True) if plan.error is not None else None,
            json.dumps(plan.result, sort_keys=True) if plan.result is not None else None,
            format_iso(plan.created_at),
            format_iso(plan.updated_at),
        )


__all__ = ["SqlitePlanStore"]
