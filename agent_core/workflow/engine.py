"""Parallel DAG workflow execution with honest timeout and recovery semantics."""

from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import inspect
import json
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from functools import partial
from types import MappingProxyType
from typing import Any, cast

from ..errors import ConflictError, PermissionDeniedError, PlanningError
from .spec import WorkflowSpec, WorkflowStep


class WorkflowStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


@dataclass(frozen=True, slots=True)
class WorkflowStepContext:
    """Cooperative cancellation and deadline context passed to supporting step handlers."""

    cancel_event: threading.Event
    deadline_monotonic: float | None = None
    workflow_cancel_event: threading.Event | None = None
    workflow_deadline_monotonic: float | None = None

    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set() or (
            self.workflow_cancel_event is not None and self.workflow_cancel_event.is_set()
        )

    def remaining_seconds(self) -> float | None:
        if self.deadline_monotonic is None:
            return None
        return max(0.0, self.deadline_monotonic - time.monotonic())


@dataclass(frozen=True, slots=True)
class StepExecutionRecord:
    step_id: str
    status: str
    attempts: int
    output: Any = None
    error: str | None = None
    duration_ms: float = 0.0
    started_at: str | None = None
    completed_at: str | None = None
    idempotency_key: str | None = None
    cancellation_requested: bool = False
    cancellation_confirmed: bool = False
    timeout_requested: bool = False
    execution_uncertain: bool = False
    compensation_status: str = "none"
    late_completion: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "status": self.status,
            "attempts": self.attempts,
            "output": self.output,
            "error": self.error,
            "duration_ms": self.duration_ms,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "idempotency_key": self.idempotency_key,
            "cancellation_requested": self.cancellation_requested,
            "cancellation_confirmed": self.cancellation_confirmed,
            "timeout_requested": self.timeout_requested,
            "execution_uncertain": self.execution_uncertain,
            "compensation_status": self.compensation_status,
            "late_completion": self.late_completion,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StepExecutionRecord:
        return cls(
            step_id=str(data["step_id"]),
            status=str(data["status"]),
            attempts=int(data.get("attempts", 0)),
            output=data.get("output"),
            error=data.get("error"),
            duration_ms=float(data.get("duration_ms", 0.0)),
            started_at=data.get("started_at"),
            completed_at=data.get("completed_at"),
            idempotency_key=data.get("idempotency_key"),
            cancellation_requested=bool(data.get("cancellation_requested", False)),
            cancellation_confirmed=bool(data.get("cancellation_confirmed", False)),
            timeout_requested=bool(data.get("timeout_requested", False)),
            execution_uncertain=bool(data.get("execution_uncertain", False)),
            compensation_status=str(data.get("compensation_status", "none")),
            late_completion=bool(data.get("late_completion", False)),
        )


@dataclass(frozen=True, slots=True)
class WorkflowRunResult:
    workflow_id: str
    status: WorkflowStatus
    outputs: Mapping[str, Any]
    step_records: Mapping[str, StepExecutionRecord]
    compensated_steps: tuple[str, ...] = ()
    error: str | None = None
    execution_uncertain: bool = False
    compensation_suppressed: bool = False


class SqliteWorkflowStore:
    """Persists workflow execution state, outputs, and full step records in SQLite."""

    def __init__(self, db: Any) -> None:
        self._db = db
        self._lock = threading.RLock()

    def save(
        self,
        *,
        workflow_id: str,
        version: str,
        status: WorkflowStatus,
        outputs: Mapping[str, Any],
        records: Mapping[str, StepExecutionRecord | Mapping[str, Any]],
        error: str | None = None,
        agent_id: str | None = None,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        outputs_json = json.dumps(dict(outputs), default=str, sort_keys=True)
        step_records: dict[str, Any] = {
            key: record.to_dict() if isinstance(record, StepExecutionRecord) else dict(record)
            for key, record in records.items()
        }
        with self._lock, self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT records_json FROM workflows WHERE id = ?", (workflow_id,)
            ).fetchone()
            existing_owner: str | None = None
            if existing is not None:
                existing_records = json.loads(existing["records_json"])
                metadata = (
                    existing_records.get("__meta__") if isinstance(existing_records, dict) else None
                )
                raw_owner = metadata.get("agent_id") if isinstance(metadata, dict) else None
                if isinstance(raw_owner, str) and raw_owner:
                    existing_owner = raw_owner
            if existing_owner is not None and agent_id is not None and existing_owner != agent_id:
                raise PermissionDeniedError(
                    "workflow ownership cannot be changed",
                    details={"resource_type": "workflow"},
                )
            persisted_owner = existing_owner or agent_id
            records_payload = dict(step_records)
            if persisted_owner is not None:
                records_payload["__meta__"] = {"agent_id": persisted_owner}
            records_json = json.dumps(records_payload, default=str, sort_keys=True)
            conn.execute(
                """
                INSERT INTO workflows (
                    id, version, status, outputs_json, records_json, error, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    version = excluded.version,
                    status = excluded.status,
                    outputs_json = excluded.outputs_json,
                    records_json = excluded.records_json,
                    error = excluded.error,
                    updated_at = excluded.updated_at
                """,
                (workflow_id, version, status.value, outputs_json, records_json, error, now, now),
            )

    def mark_late_completion(self, workflow_id: str, step_id: str) -> None:
        """Record a late background completion without altering terminal status."""
        with self._lock:
            loaded = self.load(workflow_id)
            if loaded is None:
                return
            recs: dict[str, StepExecutionRecord] = dict(loaded["records"])
            existing = recs.get(step_id)
            if existing is None:
                return
            recs[step_id] = replace(existing, late_completion=True)
            self.save(
                workflow_id=workflow_id,
                version=loaded["version"],
                status=loaded["status"],
                outputs=loaded["outputs"],
                records=recs,
                error=loaded["error"],
                agent_id=loaded.get("agent_id"),
            )

    def load(self, workflow_id: str) -> dict[str, Any] | None:
        with self._lock:
            with self._db.transaction() as conn:
                row = conn.execute(
                    "SELECT * FROM workflows WHERE id = ?",
                    (workflow_id,),
                ).fetchone()
            if row is None:
                return None
            raw_records = json.loads(row["records_json"])
            meta = raw_records.pop("__meta__", {}) if isinstance(raw_records, dict) else {}
            records = {
                k: StepExecutionRecord.from_dict(v)
                for k, v in raw_records.items()
                if isinstance(v, dict) and "step_id" in v
            }
            return {
                "workflow_id": row["id"],
                "version": row["version"],
                "status": WorkflowStatus(row["status"]),
                "outputs": json.loads(row["outputs_json"]),
                "records": records,
                "error": row["error"],
                "agent_id": meta.get("agent_id") if isinstance(meta, dict) else None,
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    def list_workflows(
        self, *, limit: int = 50, offset: int = 0, agent_id: str | None = None
    ) -> list[dict[str, Any]]:
        filtered = agent_id is not None
        where = " WHERE json_extract(records_json, '$.__meta__.agent_id') = ?" if filtered else ""
        params: tuple[Any, ...] = (agent_id, limit, offset) if filtered else (limit, offset)
        with self._lock:
            with self._db.transaction() as conn:
                rows = conn.execute(
                    "SELECT id, version, status, records_json, error, created_at, updated_at "
                    "FROM workflows"
                    f"{where} ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                    params,
                ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                raw_records = json.loads(row["records_json"])
                metadata = raw_records.get("__meta__") if isinstance(raw_records, dict) else None
                row_agent = metadata.get("agent_id") if isinstance(metadata, dict) else None
                out.append(
                    {
                        "workflow_id": row["id"],
                        "version": row["version"],
                        "status": row["status"],
                        "agent_id": row_agent,
                        "error": row["error"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                )
            return out


def _mark_late_completion(
    _future: concurrent.futures.Future[Any],
    *,
    store: SqliteWorkflowStore,
    workflow_id: str,
    step_id: str,
) -> None:
    store.mark_late_completion(workflow_id, step_id)


def _context_call_mode(fn: Any) -> str | None:
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return None
    context_parameter = parameters.get("context")
    if context_parameter is not None:
        if context_parameter.kind is inspect.Parameter.KEYWORD_ONLY:
            return "keyword"
        if context_parameter.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            return "positional"
        if context_parameter.kind is inspect.Parameter.VAR_KEYWORD:
            return "keyword"
    positional = [
        parameter
        for parameter in parameters.values()
        if parameter.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) >= 2:
        return "positional"
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return "keyword"
    return None


class WorkflowEngine:
    """Executes DAGs with timeouts, SQLite checkpoints, idempotency, and recovery."""

    def __init__(
        self,
        *,
        max_workers: int = 4,
        store: SqliteWorkflowStore | None = None,
        idempotency_store: Any | None = None,
    ) -> None:
        self._max_workers = max(1, max_workers)
        self._store = store
        self._external_idempotency = idempotency_store
        self._idempotency_cache: dict[str, Any] = {}
        self._lock = threading.RLock()
        self._active_lock = threading.RLock()
        self._active_cancellations: dict[str, threading.Event] = {}

    def _idem_get(self, key: str) -> tuple[bool, Any]:
        if self._external_idempotency is not None:
            return self._external_idempotency.get(key)
        with self._lock:
            if key in self._idempotency_cache:
                return True, self._idempotency_cache[key]
        return False, None

    def _idem_put(self, key: str, value: Any) -> None:
        if self._external_idempotency is not None:
            self._external_idempotency.put(key, value)
            return
        with self._lock:
            self._idempotency_cache[key] = value

    def _persist(
        self,
        spec: WorkflowSpec,
        status: WorkflowStatus,
        outputs: Mapping[str, Any],
        records: Mapping[str, StepExecutionRecord],
        error: str | None = None,
        *,
        agent_id: str | None = None,
    ) -> None:
        if self._store is not None:
            self._store.save(
                workflow_id=spec.workflow_id,
                version=spec.version,
                status=status,
                outputs=outputs,
                records=records,
                error=error,
                agent_id=agent_id,
            )

    def cancel(self, workflow_id: str) -> bool:
        """Request cooperative cancellation of an active workflow.

        Returns ``False`` when no in-process execution is registered. A false
        result never claims that a persisted or interrupted execution stopped.
        """
        with self._active_lock:
            cancellation = self._active_cancellations.get(workflow_id)
        if cancellation is None:
            return False
        cancellation.set()
        return True

    def run(
        self,
        spec: WorkflowSpec,
        *,
        checkpoint_outputs: Mapping[str, Any] | None = None,
        resume: bool = False,
        cancellation_event: threading.Event | None = None,
        rollback_on_failure: bool = True,
        agent_id: str | None = None,
    ) -> WorkflowRunResult:
        """Run once per workflow id and publish its cancellation signal."""
        cancellation = cancellation_event or threading.Event()
        with self._active_lock:
            if spec.workflow_id in self._active_cancellations:
                raise ConflictError(
                    "workflow is already active", details={"resource_type": "workflow"}
                )
            self._active_cancellations[spec.workflow_id] = cancellation
        try:
            return self._run(
                spec,
                checkpoint_outputs=checkpoint_outputs,
                resume=resume,
                cancellation_event=cancellation,
                rollback_on_failure=rollback_on_failure,
                agent_id=agent_id,
            )
        finally:
            with self._active_lock:
                if self._active_cancellations.get(spec.workflow_id) is cancellation:
                    del self._active_cancellations[spec.workflow_id]

    def _run(
        self,
        spec: WorkflowSpec,
        *,
        checkpoint_outputs: Mapping[str, Any] | None = None,
        resume: bool = False,
        cancellation_event: threading.Event | None = None,
        rollback_on_failure: bool = True,
        agent_id: str | None = None,
    ) -> WorkflowRunResult:
        cancel = cancellation_event or threading.Event()
        start_time = time.monotonic()
        outputs: dict[str, Any] = dict(checkpoint_outputs or {})
        records: dict[str, StepExecutionRecord] = {}
        step_map = {s.step_id: s for s in spec.steps}
        prior_attempts: dict[str, int] = {}
        already_compensated: set[str] = set()
        uncertain_steps: set[str] = set()
        deadline_error: str | None = None
        persisted_agent_id = agent_id

        if resume and self._store is not None:
            saved = self._store.load(spec.workflow_id)
            if saved is not None:
                if saved.get("version") and saved["version"] != spec.version:
                    raise PlanningError(
                        f"Cannot resume workflow {spec.workflow_id!r}: "
                        f"persisted version {saved['version']!r} != {spec.version!r}"
                    )
                if persisted_agent_id is None:
                    persisted_agent_id = saved.get("agent_id")
                for k, v in saved["outputs"].items():
                    if k in step_map:
                        outputs.setdefault(k, v)
                for sid, rec in saved["records"].items():
                    if sid not in step_map:
                        continue
                    prior_attempts[sid] = rec.attempts
                    if rec.compensation_status == "compensated":
                        already_compensated.add(sid)
                    if rec.status in ("succeeded", "idempotent_hit", "checkpointed"):
                        records[sid] = rec
                        if sid in saved["outputs"]:
                            outputs.setdefault(sid, saved["outputs"][sid])
                    elif rec.status == "running" or rec.execution_uncertain:
                        # Process interrupted while running or prior timeout was unconfirmed.
                        step_def = step_map[sid]
                        if step_def.idempotency_key:
                            hit, cached = self._idem_get(step_def.idempotency_key)
                            if hit:
                                records[sid] = StepExecutionRecord(
                                    step_id=sid,
                                    status="idempotent_hit",
                                    attempts=rec.attempts,
                                    output=cached,
                                    idempotency_key=step_def.idempotency_key,
                                    started_at=rec.started_at,
                                    completed_at=rec.completed_at,
                                )
                                outputs[sid] = cached
                                continue
                        records[sid] = replace(
                            rec,
                            status="uncertain",
                            execution_uncertain=True,
                            error=rec.error
                            or "Interrupted during execution; side-effect state is uncertain",
                        )
                        uncertain_steps.add(sid)
                    else:
                        # Preserve failed/timed_out/cancelled record for history unless retried
                        records[sid] = rec

        completed: set[str] = set(outputs.keys())
        skipped: set[str] = set()
        dependency_failed_skipped: set[str] = set()
        failed: set[str] = set(uncertain_steps)
        timed_out = any(r.status == "timed_out" for r in records.values() if r.step_id in failed)
        succeeded_order: list[WorkflowStep] = [
            step_map[sid] for sid in completed if sid in step_map
        ]

        for sid in completed:
            if sid not in records:
                records[sid] = StepExecutionRecord(
                    step_id=sid,
                    status="checkpointed",
                    attempts=prior_attempts.get(sid, 0),
                    output=outputs[sid],
                    idempotency_key=step_map[sid].idempotency_key if sid in step_map else None,
                )

        remaining = {s.step_id for s in spec.steps} - completed - uncertain_steps
        self._persist(spec, WorkflowStatus.RUNNING, outputs, records, agent_id=persisted_agent_id)

        class _ConfirmedTimeout(TimeoutError):
            pass

        class _UncertainTimeout(TimeoutError):
            pass

        class _UncertainCancellation(Exception):
            pass

        def _invoke_with_honest_timeout(
            step: WorkflowStep, snapshot: Mapping[str, Any]
        ) -> tuple[Any, bool, bool, bool, bool]:
            """Run a step with the earlier of its own and the workflow deadline."""
            step_cancel = threading.Event()
            now = time.monotonic()
            step_deadline = now + step.timeout_s if step.timeout_s is not None else None
            workflow_deadline = (
                start_time + spec.deadline_s if spec.deadline_s is not None else None
            )
            deadlines = [
                deadline for deadline in (step_deadline, workflow_deadline) if deadline is not None
            ]
            deadline_mono = min(deadlines) if deadlines else None
            ctx = WorkflowStepContext(
                cancel_event=step_cancel,
                deadline_monotonic=deadline_mono,
                workflow_cancel_event=cancel,
                workflow_deadline_monotonic=workflow_deadline,
            )

            def _call() -> Any:
                action = cast(Any, step.action)
                mode = _context_call_mode(action)
                if mode == "positional":
                    return action(snapshot, ctx)
                if mode == "keyword":
                    return action(snapshot, context=ctx)
                return action(snapshot)

            if deadline_mono is not None and now >= deadline_mono:
                step_cancel.set()
                raise _ConfirmedTimeout(
                    f"Step {step.step_id!r} did not start before the workflow deadline"
                )

            step_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            future = step_pool.submit(_call)
            cancel_started_at: float | None = None
            timeout_started_at: float | None = None
            grace_seconds = 0.1
            try:
                while True:
                    current = time.monotonic()
                    if cancel.is_set() and cancel_started_at is None:
                        cancel_started_at = current
                        step_cancel.set()
                    if (
                        deadline_mono is not None
                        and current >= deadline_mono
                        and timeout_started_at is None
                    ):
                        timeout_started_at = current
                        step_cancel.set()

                    if future.done():
                        if timeout_started_at is not None:
                            with contextlib.suppress(Exception):
                                future.result()
                            raise _ConfirmedTimeout(f"Step {step.step_id!r} exceeded its deadline")
                        if cancel_started_at is not None:
                            try:
                                output = future.result()
                            except Exception:
                                output = None
                            return output, False, True, True, False
                        return future.result(), False, False, False, False

                    if timeout_started_at is not None:
                        if current - timeout_started_at >= grace_seconds:
                            store = self._store
                            if store is not None:
                                future.add_done_callback(
                                    partial(
                                        _mark_late_completion,
                                        store=store,
                                        workflow_id=spec.workflow_id,
                                        step_id=step.step_id,
                                    )
                                )
                            raise _UncertainTimeout(
                                f"Step {step.step_id!r} timed out at its deadline; "
                                "the handler is still running"
                            )
                        wait_seconds = min(0.01, grace_seconds - (current - timeout_started_at))
                    elif cancel_started_at is not None:
                        if current - cancel_started_at >= grace_seconds:
                            store = self._store
                            if store is not None:
                                future.add_done_callback(
                                    partial(
                                        _mark_late_completion,
                                        store=store,
                                        workflow_id=spec.workflow_id,
                                        step_id=step.step_id,
                                    )
                                )
                            raise _UncertainCancellation(
                                f"Step {step.step_id!r} did not stop after cancellation"
                            )
                        wait_seconds = min(0.01, grace_seconds - (current - cancel_started_at))
                    elif deadline_mono is not None:
                        wait_seconds = min(0.01, max(0.0, deadline_mono - current))
                    else:
                        wait_seconds = 0.01
                    concurrent.futures.wait((future,), timeout=wait_seconds)
            finally:
                step_pool.shutdown(wait=False, cancel_futures=True)

        def _exec_step(step: WorkflowStep) -> tuple[StepExecutionRecord, Any]:
            if step.idempotency_key:
                hit, cached = self._idem_get(step.idempotency_key)
                if hit:
                    return (
                        StepExecutionRecord(
                            step_id=step.step_id,
                            status="idempotent_hit",
                            attempts=prior_attempts.get(step.step_id, 0),
                            output=cached,
                            idempotency_key=step.idempotency_key,
                        ),
                        cached,
                    )
            t0 = time.perf_counter()
            started_iso = datetime.now(UTC).isoformat()
            last_err: str | None = None
            last_status = "failed"
            base_attempts = prior_attempts.get(step.step_id, 0)
            attempts = base_attempts
            timeout_req = False
            cancel_req = False
            cancel_conf = False
            uncertain = False

            # Persist running state before execution for crash recovery
            records[step.step_id] = StepExecutionRecord(
                step_id=step.step_id,
                status="running",
                attempts=base_attempts,
                started_at=started_iso,
                idempotency_key=step.idempotency_key,
            )
            self._persist(
                spec, WorkflowStatus.RUNNING, outputs, records, agent_id=persisted_agent_id
            )

            for attempt in range(1, step.max_retries + 2):
                attempts = base_attempts + attempt
                if cancel.is_set():
                    return (
                        StepExecutionRecord(
                            step_id=step.step_id,
                            status="cancelled",
                            attempts=attempts,
                            error="cancelled before step execution",
                            started_at=started_iso,
                            completed_at=datetime.now(UTC).isoformat(),
                            idempotency_key=step.idempotency_key,
                            cancellation_requested=True,
                            cancellation_confirmed=True,
                        ),
                        None,
                    )
                try:
                    out, t_req, c_req, c_conf, unc = _invoke_with_honest_timeout(
                        step, MappingProxyType(dict(outputs))
                    )
                    dur = round((time.perf_counter() - t0) * 1000, 3)
                    completed_iso = datetime.now(UTC).isoformat()
                    if c_req:
                        return (
                            StepExecutionRecord(
                                step_id=step.step_id,
                                status="cancelled",
                                attempts=attempts,
                                error="cancelled during cooperative execution",
                                duration_ms=dur,
                                started_at=started_iso,
                                completed_at=completed_iso,
                                idempotency_key=step.idempotency_key,
                                cancellation_requested=True,
                                cancellation_confirmed=c_conf,
                            ),
                            None,
                        )
                    if step.idempotency_key:
                        self._idem_put(step.idempotency_key, out)
                    return (
                        StepExecutionRecord(
                            step_id=step.step_id,
                            status="succeeded",
                            attempts=attempts,
                            output=out,
                            duration_ms=dur,
                            started_at=started_iso,
                            completed_at=completed_iso,
                            idempotency_key=step.idempotency_key,
                        ),
                        out,
                    )
                except _UncertainTimeout as exc:
                    last_err = str(exc)
                    last_status = "timed_out"
                    timeout_req = True
                    cancel_req = True
                    cancel_conf = False
                    uncertain = True
                    # Do NOT retry while the timed-out operation may still be running!
                    break
                except _UncertainCancellation as exc:
                    last_err = str(exc)
                    last_status = "cancelled"
                    cancel_req = True
                    cancel_conf = False
                    uncertain = True
                    # A still-running handler may have produced an external side effect.
                    break
                except TimeoutError as exc:
                    last_err = str(exc)
                    last_status = "timed_out"
                    timeout_req = True
                    cancel_req = True
                    cancel_conf = True
                    uncertain = False
                    if (
                        spec.deadline_s is not None
                        and time.monotonic() >= start_time + spec.deadline_s
                    ):
                        break
                except Exception as exc:
                    last_err = str(exc) or type(exc).__name__
                    if cancel.is_set():
                        last_status = "cancelled"
                        cancel_req = True
                        cancel_conf = True
                        break
                    last_status = "failed"
            dur = round((time.perf_counter() - t0) * 1000, 3)
            return (
                StepExecutionRecord(
                    step_id=step.step_id,
                    status=last_status,
                    attempts=attempts,
                    error=last_err,
                    duration_ms=dur,
                    started_at=started_iso,
                    completed_at=datetime.now(UTC).isoformat(),
                    idempotency_key=step.idempotency_key,
                    cancellation_requested=cancel_req,
                    cancellation_confirmed=cancel_conf,
                    timeout_requested=timeout_req,
                    execution_uncertain=uncertain,
                ),
                None,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=self._max_workers) as pool:
            while remaining:
                remaining_before = len(remaining)
                if cancel.is_set():
                    self._persist(
                        spec,
                        WorkflowStatus.CANCELLED,
                        outputs,
                        records,
                        "Workflow cancelled",
                        agent_id=persisted_agent_id,
                    )
                    return WorkflowRunResult(
                        workflow_id=spec.workflow_id,
                        status=WorkflowStatus.CANCELLED,
                        outputs=MappingProxyType(outputs),
                        step_records=MappingProxyType(records),
                        error="Workflow cancelled",
                    )
                if spec.deadline_s is not None and time.monotonic() >= start_time + spec.deadline_s:
                    deadline_error = f"Workflow exceeded deadline {spec.deadline_s}s"
                    timed_out = True
                    for step_id in sorted(remaining):
                        records[step_id] = StepExecutionRecord(
                            step_id=step_id,
                            status="timed_out",
                            attempts=0,
                            error=deadline_error,
                            timeout_requested=True,
                        )
                        failed.add(step_id)
                    remaining.clear()
                    break

                ready: list[WorkflowStep] = []
                for sid in list(remaining):
                    step = step_map[sid]
                    if any(d in failed or d in dependency_failed_skipped for d in step.depends_on):
                        remaining.remove(sid)
                        dependency_failed_skipped.add(sid)
                        records[sid] = StepExecutionRecord(
                            step_id=sid, status="skipped_dependency_failed", attempts=0
                        )
                        continue
                    if all(d in completed or d in skipped for d in step.depends_on):
                        if step.condition is not None:
                            try:
                                condition_met = step.condition.evaluate(outputs)
                            except Exception as exc:
                                remaining.remove(sid)
                                records[sid] = StepExecutionRecord(
                                    step_id=sid,
                                    status="failed",
                                    attempts=0,
                                    error=f"condition failed: {str(exc) or type(exc).__name__}",
                                    completed_at=datetime.now(UTC).isoformat(),
                                )
                                failed.add(sid)
                                continue
                            if not condition_met:
                                remaining.remove(sid)
                                skipped.add(sid)
                                records[sid] = StepExecutionRecord(
                                    step_id=sid, status="skipped_condition", attempts=0
                                )
                                continue
                        ready.append(step)

                if not ready:
                    if len(remaining) < remaining_before:
                        continue
                    break

                ready.sort(key=lambda s: (-s.priority, s.step_id))
                futs = {pool.submit(_exec_step, s): s for s in ready}
                for fut, step in futs.items():
                    remaining.remove(step.step_id)
                    rec, out = fut.result()
                    records[step.step_id] = rec
                    if rec.status in ("succeeded", "idempotent_hit"):
                        completed.add(step.step_id)
                        outputs[step.step_id] = out
                        succeeded_order.append(step)
                    elif rec.status == "cancelled":
                        failed.add(step.step_id)
                    else:
                        failed.add(step.step_id)
                        if rec.status == "timed_out":
                            timed_out = True
                self._persist(
                    spec, WorkflowStatus.RUNNING, outputs, records, agent_id=persisted_agent_id
                )

        if failed:
            any_uncertain = any(r.execution_uncertain for r in records.values())
            compensated: list[str] = []
            comp_suppressed = False
            if rollback_on_failure:
                if any_uncertain:
                    comp_suppressed = True
                    for step in reversed(succeeded_order):
                        if step.compensation is not None and step.step_id in records:
                            records[step.step_id] = replace(
                                records[step.step_id], compensation_status="suppressed_uncertain"
                            )
                else:
                    for step in reversed(succeeded_order):
                        if step.step_id in already_compensated:
                            continue
                        if step.compensation is not None:
                            try:
                                step.compensation.handler(MappingProxyType(dict(outputs)))
                                compensated.append(step.step_id)
                                if step.step_id in records:
                                    records[step.step_id] = replace(
                                        records[step.step_id], compensation_status="compensated"
                                    )
                            except Exception:
                                if step.step_id in records:
                                    records[step.step_id] = replace(
                                        records[step.step_id], compensation_status="failed"
                                    )
            if cancel.is_set() and not timed_out:
                final_status = WorkflowStatus.CANCELLED
            elif timed_out:
                final_status = WorkflowStatus.TIMED_OUT
            else:
                final_status = WorkflowStatus.FAILED
            err = deadline_error or f"Steps failed: {sorted(failed)}"
            self._persist(spec, final_status, outputs, records, err, agent_id=persisted_agent_id)
            return WorkflowRunResult(
                workflow_id=spec.workflow_id,
                status=final_status,
                outputs=MappingProxyType(outputs),
                step_records=MappingProxyType(records),
                compensated_steps=tuple(compensated),
                error=err,
                execution_uncertain=any_uncertain,
                compensation_suppressed=comp_suppressed,
            )

        self._persist(spec, WorkflowStatus.SUCCEEDED, outputs, records, agent_id=persisted_agent_id)
        return WorkflowRunResult(
            workflow_id=spec.workflow_id,
            status=WorkflowStatus.SUCCEEDED,
            outputs=MappingProxyType(outputs),
            step_records=MappingProxyType(records),
        )

    def run_with_tasks(
        self,
        *,
        workflow_id: str,
        tool_steps: list[dict[str, Any]],
        task_service: Any,
        runtime: Any,
        agent_id: str,
        session_id: str,
        deadline_s: float | None = None,
        cancellation_event: threading.Event | None = None,
    ) -> WorkflowRunResult:
        """Execute a tool-step workflow through canonical TaskService & SequentialRuntime."""
        from ..models import TaskStatus as CanonicalTaskStatus

        wf_steps: list[WorkflowStep] = []
        for idx, raw in enumerate(tool_steps):
            sid = str(raw.get("id") or f"step_{idx+1}")
            tool = str(raw["tool"])
            args = dict(raw.get("arguments") or {})
            deps = tuple(raw.get("depends_on") or ())
            timeout_s = raw.get("timeout_s")
            idempotency_payload = json.dumps(
                {
                    "workflow_id": workflow_id,
                    "agent_id": agent_id,
                    "session_id": session_id,
                    "step_id": sid,
                    "tool": tool,
                    "arguments": args,
                    "depends_on": deps,
                },
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            )
            idempotency_key = (
                "wf-step:" + hashlib.sha256(idempotency_payload.encode("utf-8")).hexdigest()
            )

            def _make_action(s_id: str, t_name: str, t_args: dict[str, Any]) -> Any:
                def _action(
                    outputs: Mapping[str, Any], context: WorkflowStepContext | None = None
                ) -> Any:
                    if context is not None and context.is_cancelled():
                        raise RuntimeError(f"Step {s_id} cancelled before task dispatch")
                    task = task_service.create(
                        agent_id=agent_id,
                        session_id=session_id,
                        title=f"Workflow {workflow_id}::{s_id}",
                        input={"steps": [{"id": s_id, "tool": t_name, "arguments": t_args}]},
                        metadata={"workflow_id": workflow_id, "workflow_step_id": s_id},
                    )
                    task_service.enqueue(task.id)
                    res_task = runtime.execute(task.id).task
                    if res_task.status != CanonicalTaskStatus.SUCCEEDED:
                        raise RuntimeError(f"Task {task.id} ended with {res_task.status.value}")
                    return res_task.result

                return _action

            wf_steps.append(
                WorkflowStep(
                    step_id=sid,
                    action=_make_action(sid, tool, args),
                    depends_on=deps,
                    timeout_s=float(timeout_s) if timeout_s is not None else None,
                    idempotency_key=idempotency_key,
                )
            )
        return self.run(
            WorkflowSpec(
                workflow_id=workflow_id,
                steps=tuple(wf_steps),
                deadline_s=deadline_s,
            ),
            agent_id=agent_id,
            cancellation_event=cancellation_event,
        )
