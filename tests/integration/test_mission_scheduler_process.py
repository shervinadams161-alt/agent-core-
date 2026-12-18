"""Mission 4 scheduler, verified against real ``serve`` processes over HTTP.

Nothing here calls ``run``, except to start a mission. A mission must advance on its own
after a worker reports, and after a process restarts. Crash tests use SIGKILL; the shutdown
test sends SIGTERM and checks the process exits cleanly.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from .mission_harness import Server, new_server

SIMPLE = [{"step_id": "a", "required_capability": "deploy", "idempotent": True}]


@pytest.fixture
def make_server(tmp_path: Path) -> Iterator[Any]:
    created: list[Server] = []

    def factory(**kwargs: Any) -> Server:
        srv = new_server(tmp_path, **kwargs)
        created.append(srv)
        return srv

    yield factory
    for srv in created:
        srv.stop()


def _workers(s: Server) -> dict[str, Any]:
    a = s.register_worker("worker-a", ["deploy"])
    return {"a": a, "ta": s.worker_token(a)}


def _mission(s: Server) -> str:
    status, body = s.call("POST", "/v1/missions", {"steps": SIMPLE}, operator=True)
    assert status == 201, body
    return body["mission_id"]


def _start_mission(s: Server, mid: str) -> None:
    # The operator starts the mission once; from here on the scheduler does the work.
    status, body = s.call("POST", f"/v1/missions/{mid}/run", {}, operator=True)
    assert status == 200, body


def _report(s: Server, mid: str, token: str) -> None:
    status, body = s.call(
        "POST",
        f"/v1/missions/{mid}/steps/a/result",
        {"correlation_id": "r-1", "outcome": "succeeded", "output": "done"},
        token=token,
    )
    assert status == 201, body


def _wait_for_status(s: Server, mid: str, want: str, timeout: float = 30.0) -> str:
    deadline = time.monotonic() + timeout
    status = "unknown"
    while time.monotonic() < deadline:
        _, body = s.call("GET", f"/v1/missions/{mid}", operator=True)
        status = body.get("status", "unknown")
        if status == want:
            return status
        time.sleep(0.25)
    return status


class TestSchedulerAdvancesWithoutOperator:
    def test_worker_result_completes_mission_without_run(self, make_server: Any) -> None:
        s = make_server()
        s.start()
        w = _workers(s)
        mid = _mission(s)
        _start_mission(s, mid)
        _report(s, mid, w["ta"])
        # No operator call: the wake from the result makes the scheduler advance the mission.
        assert _wait_for_status(s, mid, "completed") == "completed"

    def test_restarted_service_resumes_active_mission(self, make_server: Any) -> None:
        first = make_server()
        first.start()
        w = _workers(first)
        mid = _mission(first)
        _start_mission(first, mid)
        first.kill()  # SIGKILL: a real crash with no cleanup

        restarted = make_server()
        restarted.start()
        _report(restarted, mid, w["ta"])
        assert _wait_for_status(restarted, mid, "completed") == "completed"


class TestGracefulShutdown:
    def test_sigterm_exits_cleanly_and_the_mission_survives(self, make_server: Any) -> None:
        s = make_server()
        s.start()
        w = _workers(s)
        mid = _mission(s)
        _start_mission(s, mid)
        assert s.proc is not None
        s.proc.terminate()  # SIGTERM, the signal Docker and systemd send
        assert s.proc.wait(timeout=15) == 0

        restarted = make_server()
        restarted.start()
        _report(restarted, mid, w["ta"])
        assert _wait_for_status(restarted, mid, "completed") == "completed"
