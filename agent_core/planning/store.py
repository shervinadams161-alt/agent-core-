"""Durable plan storage.

SQLite is the system of record for plans, revisions, per-step execution state,
delegation authority and replanning history (migrations v8-v10).  The store
exposes narrow, plan-specific operations; callers never use a generic write
escape hatch.
"""

from __future__ import annotations

import builtins
import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Protocol

from ..clock import format_iso, parse_iso
from ..errors import ConflictError, NotFoundError, ValidationError
from .spec import (
    ACTIVE_PLAN_STATUSES,
    TERMINAL_PLAN_STATUSES,
    PlanRecord,
    PlanRevisionSummary,
    PlanStatus,
    PlanStep,
    PlanStepRun,
    StepRunStatus,
    VerificationReport,
)


class PlanStore(Protocol):
    def create(self, record: PlanRecord) -> PlanRecord: ...

    def add(self, record: PlanRecord) -> PlanRecord: ...

    def get(self, plan_id: str) -> PlanRecord | None: ...

    def save(
        self,
        record: PlanRecord,
        *,
        expected_revision: int,
        expected_updated_at: datetime | None = None,
    ) -> bool: ...

    def list(
        self,
        *,
        status: str | None = None,
        owner_agent_id: str | None = None,
        agent_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[PlanRecord]: ...

    def count(
        self,
        *,
        status: str | None = None,
        owner_agent_id: str | None = None,
        agent_id: str | None = None,
    ) -> int: ...

    def delete(self, plan_id: str) -> bool: ...

    def replace_step_runs(
        self, plan_id: str, revision: int, runs: Sequence[PlanStepRun]
    ) -> None: ...

    def update_step_run(self, run: PlanStepRun, *, expected_status: str | None) -> PlanStepRun: ...

    def list_step_runs(
        self, plan_id: str, revision: int | None = None
    ) -> builtins.list[PlanStepRun]: ...

    def get_step_run(self, plan_id: str, step_id: str, revision: int) -> PlanStepRun | None: ...

    def save_with_step_runs(
        self,
        record: PlanRecord,
        runs: Sequence[PlanStepRun],
        *,
        expected_revision: int,
        expected_updated_at: datetime | None = None,
    ) -> bool: ...

    def count_step_runs(
        self,
        *,
        owner_agent_id: str | None = None,
        status: StepRunStatus | None = None,
        status_in: frozenset[StepRunStatus] | None = None,
        exclude_plan_id: str | None = None,
    ) -> int: ...


class SqlitePlanStore:
    """Plan repository over the shared SQLite database.

    ``save`` uses the documented compare-and-set contract
    ``(id, revision, updated_at)``: a stale snapshot at the same revision
    cannot overwrite a newer write.
    """

    def __init__(self, db: Any, *, clock: Any | None = None) -> None:
        self._db = db
        self._clock = clock

    def create(self, record: PlanRecord) -> PlanRecord:
        if self.get(record.id) is not None:
            raise ConflictError(f"plan already exists: {record.id}", details={"plan_id": record.id})
        self._db.execute(
            """
            INSERT INTO plans (id, goal, status, revision, strategy, owner_agent_id,
                               agent_id, session_id, task_id, pending_approval_id,
                               steps_json, verification_json, history_json,
                               execution_mode, max_concurrent, replanning_count,
                               evaluation_json, budget_json, deadline_at, goal_spec_json,
                               auto_replan, delegation_allowed, result, error,
                               created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            self._params(record),
        )
        return record

    def add(self, record: PlanRecord) -> PlanRecord:
        """Backward-compatible alias used by PlanningService."""
        return self.create(record)

    def get(self, plan_id: str) -> PlanRecord | None:
        row = self._db.query_one("SELECT * FROM plans WHERE id = ?", (plan_id,))
        return self._row_to_record(row) if row is not None else None

    def save(
        self,
        record: PlanRecord,
        *,
        expected_revision: int,
        expected_updated_at: datetime | None = None,
    ) -> bool:
        """CAS write; returns False when another writer won.

        The predicate is ``(id, revision, updated_at)`` where ``updated_at``
        is the snapshot's timestamp (``expected_updated_at``), not the new
        timestamp being written.  Two same-revision writers therefore cannot
        both report success.
        """
        expected_timestamp = expected_updated_at or record.updated_at
        return self._save_cas(
            record,
            expected_revision=expected_revision,
            expected_updated_at=expected_timestamp,
        )

    def save_with_step_runs(
        self,
        record: PlanRecord,
        runs: Sequence[PlanStepRun],
        *,
        expected_revision: int,
        expected_updated_at: datetime | None = None,
    ) -> bool:
        """Atomically persist a new plan revision and its per-step state.

        Dynamic replanning changes the revision and carries successful step
        checkpoints forward.  Those two writes must be one durable unit:
        otherwise a crash between them would make the new revision look fresh
        and could repeat successful external work.
        """
        expected_timestamp = expected_updated_at or record.updated_at
        with self._db.transaction() as conn:
            if not self._save_cas(
                record,
                expected_revision=expected_revision,
                expected_updated_at=expected_timestamp,
                connection=conn,
            ):
                return False
            conn.execute(
                "DELETE FROM plan_steps WHERE plan_id = ? AND revision = ?",
                (record.id, record.revision),
            )
            for run in runs:
                conn.execute(
                    """
                    INSERT INTO plan_steps (
                        plan_id, revision, step_id, status, task_id, agent_id, approval_id,
                        output_json, error_json, attempts, started_at, ended_at, preserved,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    self._step_run_params(run),
                )
        return True

    def _save_cas(
        self,
        record: PlanRecord,
        *,
        expected_revision: int,
        expected_updated_at: datetime,
        connection: Any | None = None,
    ) -> bool:
        sql = """
            UPDATE plans SET
                goal = ?, status = ?, revision = ?, strategy = ?, owner_agent_id = ?,
                agent_id = ?, session_id = ?, task_id = ?, pending_approval_id = ?,
                steps_json = ?, verification_json = ?, history_json = ?,
                execution_mode = ?, max_concurrent = ?, replanning_count = ?,
                evaluation_json = ?, budget_json = ?, deadline_at = ?, goal_spec_json = ?,
                auto_replan = ?, delegation_allowed = ?, result = ?, error = ?,
                created_at = ?, updated_at = ?
            WHERE id = ? AND revision = ? AND updated_at = ?
        """
        params = (
            *self._params(record)[1:],
            record.id,
            expected_revision,
            format_iso(expected_updated_at),
        )
        if connection is not None:
            cursor = connection.execute(sql, params)
        else:
            cursor = self._db.execute(sql, params)
        return bool(cursor.rowcount)

    def list(
        self,
        *,
        status: str | None = None,
        owner_agent_id: str | None = None,
        agent_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[PlanRecord]:
        if limit is not None and (limit < 1 or limit > 500):
            raise ValidationError("limit must be in [1, 500]", details={"limit": limit})
        if offset < 0:
            raise ValidationError("offset must be >= 0", details={"offset": offset})
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            try:
                status_value = PlanStatus(str(status)).value
            except ValueError as exc:
                raise ValidationError(
                    f"unknown plan status: {status}",
                    details={"status": status, "allowed": [s.value for s in PlanStatus]},
                ) from exc
            clauses.append("status = ?")
            params.append(status_value)
        if owner_agent_id is not None:
            clauses.append("owner_agent_id = ?")
            params.append(owner_agent_id)
        if agent_id is not None:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM plans{where} ORDER BY created_at DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            params.append(offset)
        rows = self._db.query_all(sql, tuple(params))
        return [self._row_to_record(row) for row in rows]

    def count(
        self,
        *,
        status: str | None = None,
        owner_agent_id: str | None = None,
        agent_id: str | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(PlanStatus(str(status)).value)
        if owner_agent_id is not None:
            clauses.append("owner_agent_id = ?")
            params.append(owner_agent_id)
        if agent_id is not None:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        row = self._db.query_one(f"SELECT COUNT(*) AS n FROM plans{where}", tuple(params))
        return int(row["n"]) if row is not None else 0

    def delete(self, plan_id: str) -> bool:
        cursor = self._db.execute("DELETE FROM plans WHERE id = ?", (plan_id,))
        return bool(cursor.rowcount)

    # -- per-step execution state --------------------------------------------

    def replace_step_runs(self, plan_id: str, revision: int, runs: Sequence[PlanStepRun]) -> None:
        self._db.execute(
            "DELETE FROM plan_steps WHERE plan_id = ? AND revision = ?",
            (plan_id, revision),
        )
        for run in runs:
            self._insert_step_run(run)

    def update_step_run(self, run: PlanStepRun, *, expected_status: str | None) -> PlanStepRun:
        values = (
            run.status.value,
            run.task_id,
            run.agent_id,
            run.approval_id,
            json.dumps(run.output) if run.output is not None else None,
            json.dumps(run.error) if run.error is not None else None,
            run.attempts,
            format_iso(run.started_at) if run.started_at else None,
            format_iso(run.ended_at) if run.ended_at else None,
            1 if run.preserved else 0,
            format_iso(run.updated_at),
            run.plan_id,
            run.revision,
            run.step_id,
        )
        if expected_status is None:
            cursor = self._db.execute(
                """
                UPDATE plan_steps SET
                    status = ?, task_id = ?, agent_id = ?, approval_id = ?, output_json = ?,
                    error_json = ?, attempts = ?, started_at = ?, ended_at = ?,
                    preserved = ?, updated_at = ?
                WHERE plan_id = ? AND revision = ? AND step_id = ?
                """,
                values,
            )
        else:
            cursor = self._db.execute(
                """
                UPDATE plan_steps SET
                    status = ?, task_id = ?, agent_id = ?, approval_id = ?, output_json = ?,
                    error_json = ?, attempts = ?, started_at = ?, ended_at = ?,
                    preserved = ?, updated_at = ?
                WHERE plan_id = ? AND revision = ? AND step_id = ? AND status = ?
                """,
                (*values, expected_status),
            )
        if cursor.rowcount != 1:
            current = self.get_step_run(run.plan_id, run.step_id, run.revision)
            if current is None:
                raise NotFoundError(
                    f"plan step state not found: {run.plan_id}/{run.revision}/{run.step_id}",
                    details={
                        "plan_id": run.plan_id,
                        "revision": run.revision,
                        "step_id": run.step_id,
                    },
                )
            raise ConflictError(
                "plan step state was modified concurrently",
                details={
                    "plan_id": run.plan_id,
                    "step_id": run.step_id,
                    "expected_status": expected_status,
                    "current_status": current.status.value,
                },
            )
        return run

    def list_step_runs(
        self, plan_id: str, revision: int | None = None
    ) -> builtins.list[PlanStepRun]:
        if revision is None:
            rows = self._db.query_all(
                "SELECT * FROM plan_steps WHERE plan_id = ? ORDER BY revision, rowid",
                (plan_id,),
            )
        else:
            rows = self._db.query_all(
                "SELECT * FROM plan_steps WHERE plan_id = ? AND revision = ? ORDER BY rowid",
                (plan_id, revision),
            )
        return [self._row_to_step_run(row) for row in rows]

    def get_step_run(self, plan_id: str, step_id: str, revision: int) -> PlanStepRun | None:
        row = self._db.query_one(
            "SELECT * FROM plan_steps WHERE plan_id = ? AND revision = ? AND step_id = ?",
            (plan_id, revision, step_id),
        )
        return self._row_to_step_run(row) if row is not None else None

    def count_step_runs(
        self,
        *,
        owner_agent_id: str | None = None,
        status: StepRunStatus | None = None,
        status_in: frozenset[StepRunStatus] | None = None,
        exclude_plan_id: str | None = None,
    ) -> int:
        clauses = ["p.status IN ('executing', 'running')"]
        params: list[Any] = []
        if owner_agent_id is not None:
            clauses.append("p.owner_agent_id = ?")
            params.append(owner_agent_id)
        statuses = list(status_in) if status_in is not None else ([status] if status else [])
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"ps.status IN ({placeholders})")
            params.extend(item.value for item in statuses)
        if exclude_plan_id is not None:
            clauses.append("p.id != ?")
            params.append(exclude_plan_id)
        row = self._db.query_one(
            f"""
            SELECT COUNT(*) AS n FROM plan_steps ps
            JOIN plans p ON p.id = ps.plan_id
            WHERE {' AND '.join(clauses)}
            """,
            tuple(params),
        )
        return int(row["n"]) if row is not None else 0

    # -- serialization --------------------------------------------------------

    def _params(self, record: PlanRecord) -> tuple[Any, ...]:
        return (
            record.id,
            record.goal,
            record.status.value,
            record.revision,
            record.strategy,
            record.owner_agent_id,
            record.agent_id,
            record.session_id,
            record.task_id,
            record.pending_approval_id,
            json.dumps([step.to_dict() for step in record.steps]),
            json.dumps(record.verification.to_dict()),
            json.dumps([entry.to_dict() for entry in record.history]),
            record.execution_mode,
            record.max_concurrent,
            record.replanning_count,
            json.dumps(record.evaluation) if record.evaluation is not None else None,
            json.dumps(record.budget),
            format_iso(record.deadline_at) if record.deadline_at else None,
            json.dumps(dict(record.goal_spec)),
            1 if record.auto_replan else 0,
            1 if record.delegation_allowed else 0,
            json.dumps(record.result) if record.result is not None else None,
            json.dumps(record.error) if record.error is not None else None,
            format_iso(record.created_at),
            format_iso(record.updated_at),
        )

    @staticmethod
    def _step_run_params(run: PlanStepRun) -> tuple[Any, ...]:
        return (
            run.plan_id,
            run.revision,
            run.step_id,
            run.status.value,
            run.task_id,
            run.agent_id,
            run.approval_id,
            json.dumps(run.output) if run.output is not None else None,
            json.dumps(run.error) if run.error is not None else None,
            run.attempts,
            format_iso(run.started_at) if run.started_at else None,
            format_iso(run.ended_at) if run.ended_at else None,
            1 if run.preserved else 0,
            format_iso(run.updated_at),
            format_iso(run.updated_at),
        )

    def _insert_step_run(self, run: PlanStepRun) -> None:
        self._db.execute(
            """
            INSERT INTO plan_steps (
                plan_id, revision, step_id, status, task_id, agent_id, approval_id,
                output_json, error_json, attempts, started_at, ended_at, preserved,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            self._step_run_params(run),
        )

    @staticmethod
    def _decode_goal_spec(raw: Any) -> tuple[dict[str, Any], bool | None]:
        """Decode goal metadata and any legacy private authority bit.

        Versions before migration v10 stored ``delegation_allowed`` inside the
        extensible goal document.  Reading that legacy key keeps upgraded
        databases safe; new writes use the dedicated column and never emit the
        private key again.
        """
        payload = json.loads(raw) if raw else {}
        if not isinstance(payload, dict):
            return {}, None
        if "_delegation_allowed" not in payload:
            return payload, None
        legacy = payload.pop("_delegation_allowed")
        # The private key was written as a JSON boolean.  Fail closed on any
        # other shape: bool("false") is True and would widen authority.
        return payload, legacy if isinstance(legacy, bool) else False

    @staticmethod
    def _row_to_record(row: Any) -> PlanRecord:
        steps = tuple(
            PlanStep.from_dict(item)
            for item in json.loads(row["steps_json"])
            if isinstance(item, dict)
        )
        history = tuple(
            PlanRevisionSummary.from_dict(item)
            for item in json.loads(row["history_json"])
            if isinstance(item, dict)
        )
        goal_spec, legacy_delegation = SqlitePlanStore._decode_goal_spec(row["goal_spec_json"])
        delegation_allowed = (
            legacy_delegation if legacy_delegation is not None else bool(row["delegation_allowed"])
        )
        return PlanRecord(
            id=str(row["id"]),
            goal=str(row["goal"]),
            status=PlanStatus(str(row["status"])),
            revision=int(row["revision"]),
            strategy=str(row["strategy"]),
            steps=steps,
            verification=VerificationReport.from_dict(json.loads(row["verification_json"])),
            history=history,
            created_at=parse_iso(str(row["created_at"])),
            updated_at=parse_iso(str(row["updated_at"])),
            owner_agent_id=row["owner_agent_id"],
            agent_id=row["agent_id"],
            session_id=row["session_id"],
            task_id=row["task_id"],
            pending_approval_id=row["pending_approval_id"],
            error=json.loads(row["error"]) if row["error"] else None,
            result=json.loads(row["result"]) if row["result"] else None,
            execution_mode=str(row["execution_mode"]),
            max_concurrent=int(row["max_concurrent"]),
            replanning_count=int(row["replanning_count"]),
            evaluation=json.loads(row["evaluation_json"]) if row["evaluation_json"] else None,
            budget=json.loads(row["budget_json"]) if row["budget_json"] else {},
            deadline_at=parse_iso(str(row["deadline_at"])) if row["deadline_at"] else None,
            goal_spec=goal_spec,
            auto_replan=bool(row["auto_replan"]),
            delegation_allowed=delegation_allowed,
        )

    @staticmethod
    def _row_to_step_run(row: Any) -> PlanStepRun:
        return PlanStepRun(
            plan_id=str(row["plan_id"]),
            revision=int(row["revision"]),
            step_id=str(row["step_id"]),
            status=StepRunStatus(str(row["status"])),
            updated_at=parse_iso(str(row["updated_at"])),
            task_id=row["task_id"],
            agent_id=row["agent_id"],
            approval_id=row["approval_id"],
            output=json.loads(row["output_json"]) if row["output_json"] else None,
            error=json.loads(row["error_json"]) if row["error_json"] else None,
            attempts=int(row["attempts"]),
            started_at=parse_iso(str(row["started_at"])) if row["started_at"] else None,
            ended_at=parse_iso(str(row["ended_at"])) if row["ended_at"] else None,
            preserved=bool(row["preserved"]),
        )


__all__ = [
    "ACTIVE_PLAN_STATUSES",
    "TERMINAL_PLAN_STATUSES",
    "PlanStore",
    "SqlitePlanStore",
]
