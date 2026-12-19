"""In-process tests for the Mission 4 scheduler, leases, and retention.

These are simulated tests: a real container, real SQLite, and a manual clock. The process
crash and shutdown evidence is in ``tests/integration``.
"""

from __future__ import annotations

from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container, build_container
from agent_core.config import Settings
from agent_core.multi_agent import DelegatedStep
from agent_core.multi_agent.durable import MissionStatus
from agent_core.multi_agent.scheduler import MissionScheduler, SchedulerConfig


def _worker(container: Container, name: str, caps: list[str]) -> str:
    return container.agents.register(RegisterAgentRequest(name=name, capabilities=caps)).id


def _scheduler(container: Container, **overrides: Any) -> MissionScheduler:
    base: dict[str, Any] = {
        "poll_interval_seconds": 1.0,
        "claim_lease_seconds": 30.0,
        "max_attempts": 3,
        "backoff_base_seconds": 1.0,
        "backoff_max_seconds": 300.0,
        "parked_poll_max_seconds": 30.0,
        "retention_seconds": 60.0,
        "prune_batch": 100,
        "budget_stale_seconds": 3600.0,
    }
    base.update({k: v for k, v in overrides.items() if k != "owner"})
    return MissionScheduler(
        db=container.db,
        missions=container.missions,
        requests=container.mission_requests,
        store=container.mission_store,
        registry=container.supervisor.registry,
        budget_ledger=container.budget_ledger,
        artifact_store=container.artifacts,
        config=SchedulerConfig(**base),
        clock=lambda: _iso(container),
        owner=overrides.get("owner"),
    )


def _iso(container: Container) -> str:
    from agent_core.clock import format_iso

    return format_iso(container.clock.now())


def _step_mission(
    container: Container, *, idempotent: bool, spare: bool = False
) -> tuple[str, str]:
    worker = _worker(container, "w-idem" if idempotent else "w-once", ["deploy"])
    if spare:
        _worker(container, "w-spare", ["deploy"])
    mid = container.missions.create(
        [DelegatedStep(step_id="s", required_capability="deploy", idempotent=idempotent)],
        trace_id="sched",
    )
    container.missions.run(mid)  # assigns the step; the mission now waits on the worker
    return mid, worker


def _status(container: Container, mid: str) -> str:
    return container.mission_store.get(mid).status


def _open_assignments(container: Container, mid: str) -> list[dict[str, Any]]:
    rows = container.mission_requests.list_for_mission(mid, kind="assignment")
    return [row for row in rows if row["state"] == "open"]


@pytest.fixture
def sc(clock_container: Container) -> Container:
    return clock_container


class TestAdvancement:
    def test_worker_result_advances_without_run(self, sc: Container) -> None:
        mid, worker = _step_mission(sc, idempotent=True)
        scheduler = _scheduler(sc)
        sc.mission_requests.record_worker_result(
            mid, "s", worker, correlation_id="r1", outcome="succeeded", output="ok"
        )
        # Nobody calls run(); the wake from the result makes the mission due.
        scheduler.tick(wait=True)
        assert _status(sc, mid) != "active"

    def test_restart_resumes_active_missions(self, sc: Container) -> None:
        mid, worker = _step_mission(sc, idempotent=True)
        sc.mission_requests.record_worker_result(
            mid, "s", worker, correlation_id="r2", outcome="succeeded", output="ok"
        )
        # A fresh scheduler (the restarted process) finds the mission and finishes it.
        fresh = _scheduler(sc, owner="restarted")
        fresh.tick(wait=True)
        assert _status(sc, mid) != "active"

    def test_sweep_schedules_active_missions_without_a_row(self, sc: Container) -> None:
        mid, _ = _step_mission(sc, idempotent=True)
        with sc.db.transaction() as conn:
            conn.execute("DELETE FROM mission_schedule WHERE mission_id = ?", (mid,))
        report = _scheduler(sc).tick(wait=True)
        assert report.swept == 1
        row = sc.db.query_one(
            "SELECT mission_id FROM mission_schedule WHERE mission_id = ?", (mid,)
        )
        assert row is not None


class TestCreationAtomicity:
    def test_enqueue_failure_rolls_back_the_whole_new_mission(
        self, sc: Container, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mission_id = "mis-atomic-create"

        def fail_enqueue(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("schedule unavailable")

        monkeypatch.setattr("agent_core.multi_agent.missions.enqueue", fail_enqueue)
        with pytest.raises(RuntimeError, match="schedule unavailable"):
            sc.missions.create(
                [DelegatedStep(step_id="s", required_capability="deploy")],
                trace_id="atomic-create",
                mission_id=mission_id,
            )

        assert (
            sc.db.query_one(
                "SELECT 1 FROM coordination_missions WHERE mission_id = ?", (mission_id,)
            )
            is None
        )
        assert (
            sc.db.query_one("SELECT 1 FROM mission_steps WHERE mission_id = ?", (mission_id,))
            is None
        )
        assert (
            sc.db.query_one("SELECT 1 FROM mission_schedule WHERE mission_id = ?", (mission_id,))
            is None
        )


class TestLeases:
    def test_idempotent_expired_assignment_is_redispatched(self, sc: Container) -> None:
        mid, _ = _step_mission(sc, idempotent=True, spare=True)
        first = _open_assignments(sc, mid)
        assert len(first) == 1
        expired_agent = first[0]["agent_id"]
        sc.clock.advance(sc.settings.mission_worker_lease_seconds + 5)
        report = _scheduler(sc).tick(wait=True)
        assert report.leases_expired == 1
        # Re-dispatch waits out a backoff; the next tick past it re-assigns the step.
        sc.clock.advance(5)
        _scheduler(sc).tick(wait=True)
        assert _status(sc, mid) == MissionStatus.ACTIVE
        open_now = _open_assignments(sc, mid)
        assert len(open_now) == 1
        # A different worker, never the one whose lease lapsed.
        assert open_now[0]["agent_id"] != expired_agent

    def test_idempotent_expiry_with_no_other_worker_fails_closed(self, sc: Container) -> None:
        mid, _ = _step_mission(sc, idempotent=True)
        sc.clock.advance(sc.settings.mission_worker_lease_seconds + 5)
        _scheduler(sc).tick(wait=True)
        sc.clock.advance(5)
        _scheduler(sc).tick(wait=True)
        # Re-dispatching to the same lapsed worker could duplicate work, so the step fails.
        assert _status(sc, mid) == MissionStatus.FAILED
        assert _open_assignments(sc, mid) == []

    def test_expiry_is_idempotent(self, sc: Container) -> None:
        _step_mission(sc, idempotent=True)
        sc.clock.advance(sc.settings.mission_worker_lease_seconds + 5)
        scheduler = _scheduler(sc)
        assert scheduler.tick(wait=True).leases_expired == 1
        assert scheduler.tick(wait=True).leases_expired == 0

    def test_non_idempotent_expiry_routes_to_reconciliation(self, sc: Container) -> None:
        mid, _ = _step_mission(sc, idempotent=False)
        sc.clock.advance(sc.settings.mission_worker_lease_seconds + 5)
        _scheduler(sc).tick(wait=True)
        sc.clock.advance(5)
        _scheduler(sc).tick(wait=True)
        # Never re-dispatched automatically: an external side effect may already have happened.
        assert _open_assignments(sc, mid) == []
        assert _status(sc, mid) != MissionStatus.ACTIVE


class TestDuplicatesAndContention:
    def test_duplicate_result_is_replayed_not_applied_twice(self, sc: Container) -> None:
        mid, worker = _step_mission(sc, idempotent=True)
        _, replayed1 = sc.mission_requests.record_worker_result(
            mid, "s", worker, correlation_id="dup", outcome="succeeded", output="ok"
        )
        _, replayed2 = sc.mission_requests.record_worker_result(
            mid, "s", worker, correlation_id="dup", outcome="succeeded", output="ok"
        )
        assert (replayed1, replayed2) == (False, True)
        scheduler = _scheduler(sc)
        scheduler.tick(wait=True)
        scheduler.tick(wait=True)  # a second tick over a finished mission changes nothing
        assert _status(sc, mid) != "active"

    def test_only_one_scheduler_claims_a_due_mission(self, sc: Container) -> None:
        mid, _ = _step_mission(sc, idempotent=True)
        first = _scheduler(sc, owner="a")
        second = _scheduler(sc, owner="b")
        claimed_a = first._claim(_iso(sc), 10)
        claimed_b = second._claim(_iso(sc), 10)
        assert [m for m, _, _ in claimed_a] == [mid]
        assert claimed_b == []

    def test_expired_claim_is_taken_over(self, sc: Container) -> None:
        mid, _ = _step_mission(sc, idempotent=True)
        crashed = _scheduler(sc, owner="crashed")
        crashed._claim(_iso(sc), 10)  # claimed, then the process dies without releasing
        sc.clock.advance(31)  # past the 30 s claim lease
        survivor = _scheduler(sc, owner="survivor")
        claimed = survivor._claim(_iso(sc), 10)
        assert [m for m, _, _ in claimed] == [mid]


class TestShutdownAndRetention:
    def test_stop_is_graceful_and_idempotent(self, sc: Container) -> None:
        scheduler = _scheduler(sc)
        scheduler.start()
        assert scheduler.running
        scheduler.stop()
        assert not scheduler.running
        scheduler.stop()  # a second stop is harmless

    def test_container_close_stops_the_scheduler(self, settings: Settings) -> None:
        container = build_container(settings, env={})
        scheduler = container.mission_scheduler
        assert scheduler is not None
        try:
            scheduler.start()
            assert scheduler.running
        finally:
            container.close()
        assert not scheduler.running

    def test_prune_never_deletes_active_missions(self, sc: Container) -> None:
        mid, _ = _step_mission(sc, idempotent=True)
        sc.clock.advance(10_000)  # far past retention, but the mission is still active
        _scheduler(sc, retention_seconds=60.0).prune()
        assert sc.mission_store.get(mid).status == MissionStatus.ACTIVE
