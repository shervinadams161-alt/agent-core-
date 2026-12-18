"""Autonomous mission scheduler: advances durable missions in the background.

The scheduler does not run on an operator's schedule. It keeps a due time for each active
mission (``mission_schedule``, see :mod:`.schedule`). A mission becomes due when something
happens that it can act on: a worker result, a clarification answer, a handoff, a lease expiry,
an approval wait that may now be decided (a slow safety poll), or a new mission. A due mission
is claimed with one compare-and-swap and advanced through ``MissionService.run``, which is itself
a compare-and-swap on the mission version. So duplicate or concurrent advancement is refused,
not applied twice.

Failure handling:

* A failed advance is retried with exponential backoff. After ``max_attempts`` consecutive
  failures the mission is quarantined (not retried) until a new event re-arms it.
* A claim has a lease. A process that dies mid-run leaves a claim that expires, and the next
  scheduler takes the mission over (recorded in the mission's recovery history).
* Worker leases: an assignment whose worker stops heartbeating is expired. An idempotent step
  is re-dispatched with backoff, up to ``max_redispatch`` times. A non-idempotent step is never
  re-run; it goes to reconciliation.

What this does NOT do: it does not make external side effects exactly-once. Re-dispatch is safe
only if the external worker enforces the idempotency key it is given. Nothing here promises
more than that.
"""

from __future__ import annotations

import concurrent.futures
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ..clock import format_iso
from ..errors import ConflictError, ValidationError
from ..events.contracts import Event, EventType
from ..memory.permissions import MemoryActor
from ..observability.mission_metrics import MissionMetrics
from .durable import MissionStatus, MissionStore, PruneReport, StaleMissionVersion
from .missions import MissionService
from .requests import MissionRequestStore
from .schedule import QUARANTINED_AT, shift


@dataclass(frozen=True, slots=True)
class SchedulerConfig:
    concurrency: int = 4
    poll_interval_seconds: float = 1.0
    claim_lease_seconds: float = 30.0
    max_attempts: int = 5
    backoff_base_seconds: float = 1.0
    backoff_max_seconds: float = 300.0
    parked_poll_max_seconds: float = 30.0
    retention_seconds: float | None = None
    prune_batch: int = 100
    prune_every_ticks: int = 30
    budget_stale_seconds: float = 3600.0

    def __post_init__(self) -> None:
        if not 1 <= self.concurrency <= 64:
            raise ValidationError("concurrency must be 1..64")
        if self.poll_interval_seconds <= 0 or self.claim_lease_seconds <= 0:
            raise ValidationError("poll interval and claim lease must be positive")
        if self.max_attempts < 1:
            raise ValidationError("max_attempts must be at least 1")
        if self.prune_every_ticks < 1 or self.prune_batch < 1:
            raise ValidationError("prune cadence and batch must be positive")


@dataclass(slots=True)
class TickReport:
    claimed: int = 0
    swept: int = 0
    leases_expired: int = 0
    deadlines_failed: int = 0
    reservations_quarantined: int = 0
    pruned_missions: int = 0


class MissionScheduler:
    """Background advancement of durable missions. Safe to run in several processes."""

    def __init__(
        self,
        *,
        db: Any,
        missions: MissionService,
        requests: MissionRequestStore,
        store: MissionStore,
        registry: Any | None = None,
        budget_ledger: Any | None = None,
        artifact_store: Any | None = None,
        config: SchedulerConfig | None = None,
        clock: Callable[[], str] | None = None,
        owner: str | None = None,
        logger: Any | None = None,
        distributed: Any | None = None,
        metrics: Any | None = None,
    ) -> None:
        self._db = db
        # Bounded mission-path series on the shared registry (None: no series emitted).
        self._m = MissionMetrics(metrics)
        # Node-loss maintenance (stale nodes, reclaimed deliveries). None in local mode.
        self._distributed = distributed
        self._missions = missions
        self._requests = requests
        self._store = store
        self._registry = registry
        self._ledger = budget_ledger
        self._artifacts = artifact_store
        self._cfg = config or SchedulerConfig()
        self._clock = clock or (lambda: format_iso(datetime.now(UTC)))
        self._owner = owner or f"sched_{uuid.uuid4().hex[:12]}"
        self._log = logger
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._pool: concurrent.futures.ThreadPoolExecutor | None = None
        self._inflight: dict[concurrent.futures.Future[None], tuple[str, str]] = {}
        self._ticks = 0
        self._last_tick_at: str | None = None
        self._last_prune: dict[str, Any] | None = None
        self._counters: dict[str, int] = {
            "advanced": 0,
            "failed": 0,
            "quarantined": 0,
            "stale_skipped": 0,
            "takeovers": 0,
            "leases_expired": 0,
            "deadlines_failed": 0,
            "reservations_quarantined": 0,
            "pruned_missions": 0,
        }

    @property
    def config(self) -> SchedulerConfig:
        return self._cfg

    @property
    def owner(self) -> str:
        return self._owner

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------ helpers
    def _now(self) -> str:
        return self._clock()

    def _audit_failed(self, mission_id: str, *, reason: str) -> None:
        """Audit a scheduler-driven mission failure: ids and a bounded reason only."""
        bus = getattr(self._requests, "_events", None)
        if bus is None:
            return
        bus.emit(
            Event(
                event_type=EventType.MISSION_FAILED,
                aggregate_type="mission",
                aggregate_id=mission_id,
                payload={"status": MissionStatus.FAILED, "reason": reason},
            )
        )

    def _bump(self, name: str, amount: Any = 1) -> None:
        """Increment a scheduler counter and mirror it to the shared registry."""
        amount_int = int(amount)
        self._counters[name] += amount_int
        self._m.scheduler_counter(name, amount_int)

    def _event(self, name: str, level: str = "info", **fields: Any) -> None:
        if self._log is None:
            return
        getattr(self._log, level)(name, **fields)

    def _backoff(self, attempts: int) -> float:
        return min(
            self._cfg.backoff_max_seconds, self._cfg.backoff_base_seconds * 2 ** (attempts - 1)
        )

    def _parked_delay(self, polls: int) -> float:
        return min(
            self._cfg.parked_poll_max_seconds, self._cfg.poll_interval_seconds * 2 ** min(polls, 30)
        )

    def _set_due(self, mission_id: str, due_at: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE mission_schedule SET due_at = ? WHERE mission_id = ?",
                (due_at, mission_id),
            )

    # ------------------------------------------------------------------ claims
    def _claim(self, now: str, limit: int) -> list[tuple[str, str, dict[str, Any]]]:
        """Claim up to ``limit`` due missions, fairly: priority, then least recently advanced."""
        candidates = self._db.query_all(
            "SELECT s.* FROM mission_schedule s "
            "JOIN coordination_missions m ON m.mission_id = s.mission_id "
            "WHERE m.status = 'active' AND s.due_at <= ? "
            "AND (s.claim_expires_at IS NULL OR s.claim_expires_at < ?) "
            "ORDER BY s.priority DESC, s.last_advanced_at IS NOT NULL, s.last_advanced_at, "
            "s.due_at, s.mission_id LIMIT ?",
            (now, now, limit * 4),
        )
        claimed: list[tuple[str, str, dict[str, Any]]] = []
        for row in candidates:
            if len(claimed) >= limit:
                break
            mission_id = str(row["mission_id"])
            token = uuid.uuid4().hex
            takeover = row["claim_owner"] is not None  # an expired claim: its owner died
            with self._db.transaction() as conn:
                cursor = conn.execute(
                    "UPDATE mission_schedule SET claim_owner = ?, claim_token = ?, "
                    "claim_expires_at = ?, updated_at = ? WHERE mission_id = ? AND due_at <= ? "
                    "AND (claim_expires_at IS NULL OR claim_expires_at < ?)",
                    (
                        self._owner,
                        token,
                        shift(now, self._cfg.claim_lease_seconds),
                        now,
                        mission_id,
                        now,
                        now,
                    ),
                )
                if cursor.rowcount != 1:
                    continue  # another scheduler claimed it first
            if takeover:
                self._bump("takeovers", 1)
                self._store.record_recovery_event(
                    mission_id,
                    action="claim_taken_over",
                    detail={"previous_owner": row["claim_owner"]},
                    actor=self._owner,
                )
            claimed.append((mission_id, token, dict(row)))
        return claimed

    def _finish(
        self,
        mission_id: str,
        token: str,
        *,
        seen_wake: int,
        now: str,
        due_at: str,
        attempts: int,
        polls: int,
        error: str | None,
    ) -> bool:
        """Release a claim. A wake that arrived during the run wins: the mission runs again now."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE mission_schedule SET claim_owner = NULL, claim_token = NULL, "
                "claim_expires_at = NULL, last_advanced_at = ?, last_error = ?, updated_at = ?, "
                "due_at = CASE WHEN wake_seq != ? THEN ? ELSE ? END, "
                "attempts = CASE WHEN wake_seq != ? THEN 0 ELSE ? END, "
                "poll_count = CASE WHEN wake_seq != ? THEN 0 ELSE ? END "
                "WHERE mission_id = ? AND claim_token = ?",
                (
                    now,
                    error,
                    now,
                    seen_wake,
                    now,
                    due_at,
                    seen_wake,
                    attempts,
                    seen_wake,
                    polls,
                    mission_id,
                    token,
                ),
            )
            return cursor.rowcount == 1

    def _drop(self, mission_id: str, token: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM mission_schedule WHERE mission_id = ? AND claim_token = ?",
                (mission_id, token),
            )

    def _unclaim(self, mission_id: str, token: str, now: str) -> None:
        """Give back a claim that never ran (shutdown), so another instance can take it now."""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE mission_schedule SET claim_owner = NULL, claim_token = NULL, "
                "claim_expires_at = NULL, due_at = ? WHERE mission_id = ? AND claim_token = ?",
                (now, mission_id, token),
            )

    # ------------------------------------------------------------------ advance
    def advance(self, mission_id: str, token: str, row: dict[str, Any]) -> None:
        """Advance one claimed mission and release its claim with the right next due time."""
        now = self._now()
        seen = int(row["wake_seq"])
        attempts = int(row["attempts"])
        polls = int(row["poll_count"])
        try:
            mission = self._store.get(mission_id)
            if mission.status in MissionStatus.TERMINAL:
                # A crash can land after the mission commits but before its DAG plan
                # mirror.  Repair that read model without advancing the mission again.
                if isinstance(mission.state.get("dag"), Mapping):
                    self._missions.reconcile_dag(mission_id)
                self._drop(mission_id, token)
                return
            if mission.status != MissionStatus.ACTIVE:
                # Needs reconciliation: keep it on the slowest poll; an operator resolves it.
                self._finish(
                    mission_id,
                    token,
                    seen_wake=seen,
                    now=now,
                    due_at=shift(now, self._cfg.parked_poll_max_seconds),
                    attempts=0,
                    polls=polls + 1,
                    error=None,
                )
                return
            report = self._missions.run(mission_id)
            after = self._store.get(mission_id)
            self._bump("advanced", 1)
            if after.status in MissionStatus.TERMINAL:
                self._drop(mission_id, token)
            elif after.status != MissionStatus.ACTIVE:
                self._finish(
                    mission_id,
                    token,
                    seen_wake=seen,
                    now=now,
                    due_at=shift(now, self._cfg.parked_poll_max_seconds),
                    attempts=0,
                    polls=polls + 1,
                    error=None,
                )
            elif report.waiting_steps:
                # Parked on a worker or an approval: poll with backoff, and any event re-arms it.
                self._finish(
                    mission_id,
                    token,
                    seen_wake=seen,
                    now=now,
                    due_at=shift(now, self._parked_delay(polls)),
                    attempts=0,
                    polls=polls + 1,
                    error=None,
                )
            else:
                self._finish(
                    mission_id,
                    token,
                    seen_wake=seen,
                    now=now,
                    due_at=shift(now, self._cfg.poll_interval_seconds),
                    attempts=0,
                    polls=0,
                    error=None,
                )
        except StaleMissionVersion:
            # A concurrent writer moved the mission first. That is not a failure: look again
            # at the next due time, and do not count it toward quarantine.
            self._bump("stale_skipped", 1)
            self._finish(
                mission_id,
                token,
                seen_wake=seen,
                now=now,
                due_at=shift(now, self._cfg.poll_interval_seconds),
                attempts=attempts,
                polls=polls,
                error=None,
            )
        except Exception as exc:  # any failed advance counts toward quarantine
            self._fail(mission_id, token, seen, now, attempts, polls, exc)

    def _fail(
        self,
        mission_id: str,
        token: str,
        seen: int,
        now: str,
        attempts: int,
        polls: int,
        exc: Exception,
    ) -> None:
        code = str(getattr(exc, "code", None) or type(exc).__name__)
        attempts += 1
        self._bump("failed", 1)
        if attempts >= self._cfg.max_attempts:
            due_at = QUARANTINED_AT
            self._bump("quarantined", 1)
            self._store.record_recovery_event(
                mission_id,
                action="scheduler_quarantined",
                detail={"error_code": code, "attempts": attempts},
                actor=self._owner,
            )
            self._event("scheduler.quarantined", "error", mission_id=mission_id, error_code=code)
        else:
            # Only a scheduled retry is counted as a retry; a quarantine is terminal.
            self._m.retry("worker_failed")
            due_at = shift(now, self._backoff(attempts))
            self._event(
                "scheduler.advance_failed", "warning", mission_id=mission_id, error_code=code
            )
        self._finish(
            mission_id,
            token,
            seen_wake=seen,
            now=now,
            due_at=due_at,
            attempts=attempts,
            polls=polls,
            error=code,
        )

    # ------------------------------------------------------------------ tick
    def _in_flight(self) -> int:
        for future in [f for f in self._inflight if f.done()]:
            del self._inflight[future]
        return len(self._inflight)

    def _submit(self, mission_id: str, token: str, row: dict[str, Any]) -> None:
        if self._pool is None:
            self._pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=self._cfg.concurrency, thread_name_prefix="agent-core-mission"
            )
        future = self._pool.submit(self.advance, mission_id, token, row)
        self._inflight[future] = (mission_id, token)

    def _enforce_deadlines(self, now: str) -> int:
        rows = self._db.query_all(
            "SELECT s.mission_id, s.deadline_at FROM mission_schedule s "
            "JOIN coordination_missions m ON m.mission_id = s.mission_id "
            "WHERE m.status = 'active' AND s.deadline_at IS NOT NULL AND s.deadline_at <= ?",
            (now,),
        )
        failed = 0
        for row in rows:
            mission_id = str(row["mission_id"])
            # Status change, recovery event, request cancellation, and schedule removal commit
            # as one unit. A crash cannot leave open requests under a failed mission.
            try:
                with self._db.transaction():
                    current = self._store.get(mission_id)
                    self._store.update(
                        mission_id,
                        expected_version=current.version,
                        state=current.state,
                        status=MissionStatus.FAILED,
                    )
                    self._store.record_recovery_event(
                        mission_id,
                        action="deadline_exceeded",
                        detail={"deadline_at": row["deadline_at"]},
                        actor=self._owner,
                    )
                    self._requests.cancel_mission(mission_id, actor=self._owner)
                    self._db.execute(
                        "DELETE FROM mission_schedule WHERE mission_id = ?", (mission_id,)
                    )
            except ConflictError:  # moved or already terminal: the next tick decides again
                continue
            # The deadline commit is durable; repair linked DAG state and close its
            # generated tasks/approvals before publishing the read model.
            self._missions.reconcile_dag(mission_id)
            if self._artifacts is not None:
                # The mission has ended: its temporary artifact grants end with it.
                self._artifacts.revoke_scope(mission_id, actor=MemoryActor.operator())
            # Counted and audited only after the deadline transaction has committed.
            self._m.mission_status(MissionStatus.FAILED)
            self._audit_failed(mission_id, reason="deadline_exceeded")
            self._missions.publish(mission_id)
            failed += 1
        self._bump("deadlines_failed", failed)
        return failed

    def _sweep(self, now: str) -> int:
        """Schedule active missions that have no row (restart, or a missed wake); drop the rest."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO mission_schedule (mission_id, priority, due_at, attempts, "
                "poll_count, updated_at) SELECT m.mission_id, 0, ?, 0, 0, ? "
                "FROM coordination_missions m WHERE m.status = 'active' AND NOT EXISTS "
                "(SELECT 1 FROM mission_schedule s WHERE s.mission_id = m.mission_id)",
                (now, now),
            )
            inserted = cursor.rowcount
            conn.execute(
                "DELETE FROM mission_schedule WHERE mission_id NOT IN "
                "(SELECT mission_id FROM coordination_missions WHERE status = 'active')"
            )
        return max(0, inserted)

    def _expire_leases(self, now: str) -> int:
        if self._distributed is not None:
            self._distributed.maintain()
        expired = self._requests.expire_overdue_leases()
        for item in expired:
            if self._registry is not None:
                self._registry.record_failure(item["agent_id"])
            # Re-dispatch waits out a backoff that grows with each expiry of this step.
            count = self._requests.count_expired(item["mission_id"], item["step_id"])
            self._set_due(item["mission_id"], shift(now, self._backoff(max(count, 1))))
            self._event(
                "scheduler.lease_expired",
                "warning",
                mission_id=item["mission_id"],
                step_id=item["step_id"],
                agent_id=item["agent_id"],
            )
        self._bump("leases_expired", len(expired))
        return len(expired)

    def prune(self, now: str | None = None) -> int:
        """Delete finished missions past retention, in one bounded batch. Active ones are kept."""
        if self._cfg.retention_seconds is None:
            return 0
        at = now or self._now()
        report: PruneReport = self._store.prune(
            updated_before=shift(at, -self._cfg.retention_seconds),
            limit=self._cfg.prune_batch,
            artifact_store=self._artifacts,
        )
        self._last_prune = {
            "at": at,
            "missions_deleted": report.missions_deleted,
            "checkpoints_deleted": report.checkpoints_deleted,
            "artifacts_deleted": report.artifacts_deleted,
            "blobs_deleted": report.blobs_deleted,
        }
        self._bump("pruned_missions", report.missions_deleted)
        return report.missions_deleted

    def tick(self, *, wait: bool = False) -> TickReport:
        """One scheduling cycle. ``wait=True`` blocks until the advances it started finish."""
        now = self._now()
        self._ticks += 1
        self._last_tick_at = now
        report = TickReport()
        report.leases_expired = self._expire_leases(now)
        report.deadlines_failed = self._enforce_deadlines(now)
        if self._ledger is not None:
            report.reservations_quarantined = self._ledger.quarantine_stale_reservations(
                older_than_seconds=self._cfg.budget_stale_seconds
            )
            self._bump("reservations_quarantined", report.reservations_quarantined)
        report.swept = self._sweep(now)
        if (
            self._cfg.retention_seconds is not None
            and self._ticks % self._cfg.prune_every_ticks == 0
        ):
            report.pruned_missions = self.prune(now)
        free = self._cfg.concurrency - self._in_flight()
        claims = self._claim(now, free) if free > 0 else []
        for mission_id, token, row in claims:
            self._submit(mission_id, token, row)
        report.claimed = len(claims)
        if wait:
            self._wait_for_inflight()
        return report

    def _wait_for_inflight(self) -> None:
        if self._inflight:
            concurrent.futures.wait(list(self._inflight))
            self._in_flight()

    # ------------------------------------------------------------------ lifecycle
    def recover(self) -> dict[str, int]:
        """After a (re)start: make every active mission schedulable and count stale claims.

        Stale claims are taken over by ``_claim`` (and recorded there). This only reports them.
        """
        now = self._now()
        scheduled = self._sweep(now)
        stale = self._db.query_one(
            "SELECT COUNT(*) AS n FROM mission_schedule WHERE claim_owner IS NOT NULL "
            "AND claim_expires_at < ?",
            (now,),
        )
        result = {"missions_scheduled": scheduled, "stale_claims": int(stale["n"]) if stale else 0}
        self._event("scheduler.recovered", "info", **result)
        return result

    def start(self) -> None:
        """Start the background loop. Idempotent while a loop is alive."""
        with self._lock:
            if self.running:
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="agent-core-scheduler", daemon=True
            )
            self._thread.start()

    def _loop(self) -> None:
        try:
            self.recover()
        except Exception as exc:  # the loop must not die on a bad start
            self._event("scheduler.recovery_failed", "error", error_type=type(exc).__name__)
        while not self._stop.is_set():
            try:
                report = self.tick()
            except Exception as exc:  # never let one bad cycle kill the loop
                self._event("scheduler.tick_failed", "error", error_type=type(exc).__name__)
                report = TickReport()
            if report.claimed == 0:
                self._stop.wait(self._cfg.poll_interval_seconds)

    def stop(self, *, timeout: float = 10.0) -> dict[str, int]:
        """Graceful shutdown.

        Stops claiming new work and waits up to ``timeout`` for advances already running.
        Claims that never started are given back at once. Advances still running when the
        timeout passes keep their claim; it expires, and another instance takes over.
        """
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        pending = [f for f in self._inflight if not f.done()]
        if pending:
            concurrent.futures.wait(pending, timeout=timeout)
        abandoned = 0
        for future in list(self._inflight):
            mission_id, token = self._inflight[future]
            if future.done():
                continue
            if future.cancel():
                self._unclaim(mission_id, token, self._now())
            else:
                abandoned += 1
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
        self._pool = None
        self._thread = None
        self._inflight.clear()
        self._event("scheduler.stopped", abandoned=abandoned)
        return {"abandoned": abandoned}

    # ------------------------------------------------------------------ observability
    def report(self, *, window_seconds: float = 86400.0) -> dict[str, Any]:
        """Read-only operational report built from existing tables and the live queue view.

        Mission outcomes come from ``coordination_missions``; retries and conflicts from
        ``mission_requests``; worker availability from ``worker_health``. Token and cost
        attribution is NOT recomputed here: callers take it from the budget ledger's own
        report, which is the source of truth. Counts are by state only; no identifiers or
        user content are returned.
        """
        from ..clock import format_iso, parse_iso

        # _now() returns an ISO-8601 string; the window is computed on the datetime and
        # compared as ISO text, which sorts correctly for fixed-width UTC timestamps.
        since = format_iso(parse_iso(self._now()) - timedelta(seconds=float(window_seconds)))
        outcomes = {
            str(r["status"]): int(r["n"])
            for r in self._db.query_all(
                "SELECT status, COUNT(*) AS n FROM coordination_missions "
                "WHERE updated_at >= ? GROUP BY status",
                (since,),
            )
        }
        total = sum(outcomes.values())
        finished = sum(outcomes.get(k, 0) for k in ("completed", "failed", "cancelled"))
        failed = outcomes.get("failed", 0)
        requests = {
            (str(r["kind"]), str(r["state"])): int(r["n"])
            for r in self._db.query_all(
                "SELECT kind, state, COUNT(*) AS n FROM mission_requests "
                "WHERE updated_at >= ? GROUP BY kind, state",
                (since,),
            )
        }
        workers = self._db.query_one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(lease_expiries), 0) AS expiries, "
            "COALESCE(SUM(heartbeats), 0) AS beats FROM worker_health"
        )
        queue = self.status()
        return {
            "window_seconds": float(window_seconds),
            "missions": {
                "total": total,
                "by_status": dict(sorted(outcomes.items())),
                # Success is completed over every mission that reached a terminal state.
                "success_ratio": (
                    round(outcomes.get("completed", 0) / finished, 6) if finished else None
                ),
                "failure_ratio": round(failed / finished, 6) if finished else None,
                "needs_reconciliation": outcomes.get("needs_reconciliation", 0),
            },
            "requests": {f"{kind}.{state}": n for (kind, state), n in sorted(requests.items())},
            "workers": {
                "tracked": int(workers["n"]) if workers else 0,
                "lease_expiries": int(workers["expiries"]) if workers else 0,
                "heartbeats": int(workers["beats"]) if workers else 0,
            },
            # The live queue view and counters come from status(); not recomputed here.
            "queue": queue["queue"],
            "counters": queue["counters"],
        }

    def status(self) -> dict[str, Any]:
        now = self._now()

        def count(where: str, args: tuple[Any, ...] = ()) -> int:
            row = self._db.query_one(
                "SELECT COUNT(*) AS n FROM mission_schedule s JOIN coordination_missions m "
                "ON m.mission_id = s.mission_id WHERE m.status = 'active' AND " + where,
                args,
            )
            return int(row["n"]) if row is not None else 0

        uncertain = None
        if self._ledger is not None:
            uncertain = self._ledger.snapshot().uncertain_requests
        return {
            "running": self.running,
            "owner": self._owner,
            "concurrency": self._cfg.concurrency,
            "in_flight": self._in_flight(),
            "ticks": self._ticks,
            "last_tick_at": self._last_tick_at,
            "queue": {
                "due": count("s.due_at <= ? AND s.due_at < ?", (now, QUARANTINED_AT)),
                "parked": count("s.poll_count > 0 AND s.due_at < ?", (QUARANTINED_AT,)),
                "quarantined": count("s.due_at = ?", (QUARANTINED_AT,)),
                "claimed": count("s.claim_owner IS NOT NULL AND s.claim_expires_at >= ?", (now,)),
            },
            "counters": dict(self._counters),
            "last_prune": self._last_prune,
            "budget_uncertain_reservations": uncertain,
            "workers": self._worker_health(),
        }

    def _worker_health(self) -> list[dict[str, Any]]:
        rows = self._db.query_all(
            "SELECT agent_id, last_heartbeat_at, heartbeats, lease_expiries, last_expired_at "
            "FROM worker_health ORDER BY agent_id LIMIT 100"
        )
        return [dict(r) for r in rows]


__all__ = ["MissionScheduler", "SchedulerConfig", "TickReport"]
