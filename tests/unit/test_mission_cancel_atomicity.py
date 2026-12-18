"""Cancellation is atomic: a failed mission-status CAS rolls back the request cancellations.

Simulated: real container and SQLite; the CAS failure is forced at the mission update.
"""

from __future__ import annotations

import pytest

from agent_core.bootstrap import Container
from agent_core.errors import ConflictError
from agent_core.multi_agent.durable import MissionStatus, StaleMissionVersion
from tests.unit.test_mission_scheduler import _step_mission


def test_failed_status_cas_rolls_back_request_cancellations(
    clock_container: Container, monkeypatch
):
    mid, _worker = _step_mission(clock_container, idempotent=True)
    open_before = [
        row
        for row in clock_container.mission_requests.list_for_mission(mid, kind="assignment")
        if row["state"] == "open"
    ]
    assert open_before, "setup must leave an open assignment"

    def lost_race(*args, **kwargs):
        raise StaleMissionVersion("mission was modified concurrently")

    monkeypatch.setattr(clock_container.missions._missions, "update", lost_race)
    with pytest.raises(StaleMissionVersion):
        clock_container.missions.cancel(mid, actor="operator")

    # Nothing committed: the mission is still running and its assignment is still open.
    assert clock_container.mission_store.get(mid).status != MissionStatus.CANCELLED
    still_open = [
        row
        for row in clock_container.mission_requests.list_for_mission(mid, kind="assignment")
        if row["state"] == "open"
    ]
    assert [row["request_id"] for row in still_open] == [row["request_id"] for row in open_before]


def test_cancel_commits_requests_and_status_together(clock_container: Container):
    mid, _worker = _step_mission(clock_container, idempotent=True)
    result = clock_container.missions.cancel(mid, actor="operator")
    assert result["status"] == MissionStatus.CANCELLED
    assert result["requests_cancelled"] >= 1
    assert clock_container.mission_store.get(mid).status == MissionStatus.CANCELLED
    with pytest.raises(ConflictError):
        clock_container.missions.cancel(mid, actor="operator")


def test_deadline_fails_mission_cancels_requests_and_unschedules_together(
    clock_container: Container,
) -> None:
    from agent_core.multi_agent import DelegatedStep
    from tests.unit.test_mission_scheduler import _scheduler, _worker

    _worker(clock_container, "w-deadline", ["deploy"])
    mid = clock_container.missions.create(
        [DelegatedStep(step_id="s", required_capability="deploy", idempotent=True)],
        trace_id="deadline",
        deadline_seconds=60,
    )
    clock_container.missions.run(mid)  # waits on the worker: an open assignment exists
    assert clock_container.mission_store.get(mid).status == MissionStatus.ACTIVE

    clock_container.clock.advance(61)
    _scheduler(clock_container).tick(wait=True)

    assert clock_container.mission_store.get(mid).status == MissionStatus.FAILED
    open_rows = [
        row
        for row in clock_container.mission_requests.list_for_mission(mid, kind="assignment")
        if row["state"] == "open"
    ]
    assert open_rows == []
    scheduled = clock_container.db.query_one(
        "SELECT 1 FROM mission_schedule WHERE mission_id = ?", (mid,)
    )
    assert scheduled is None
