"""Process-level tests for mission-backed plans (``execution_mode="mission"``).

Each server is a real ``python -m agent_core serve`` child process on its own SQLite file.
``kill`` sends SIGKILL, so no shutdown hooks run. A new process on the same database is a
genuine restart. Clients use only HTTP. The test does not reach into the server's memory.

Claim boundary: this proves that a plan's mission and its link survive a SIGKILL, and that a
restarted process resumes the same mission without creating a second one. It does not prove
exactly-once execution of external side effects.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from tests.integration.mission_harness import Server, new_server


def _register_echo_worker(server: Server, name: str, capability: str) -> str:
    status, body = server.call(
        "POST",
        "/v1/agents",
        {"name": name, "allowed_tools": ["echo"], "capabilities": [capability]},
    )
    assert status == 201, body
    return body["agent"]["id"]


def _wait_for(predicate: Any, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return False


def _setup_plan(server: Server, *, steps: list[dict[str, Any]], name: str) -> tuple[str, str]:
    """Create the primary agent and session, and return ``(agent_id, session_id)``."""
    status, body = server.call(
        "POST", "/v1/agents", {"name": f"{name}-primary", "allowed_tools": ["echo"]}
    )
    assert status == 201, body
    agent_id = body["agent"]["id"]
    status, body = server.call("POST", "/v1/sessions", {"agent_id": agent_id})
    assert status == 201, body
    session_id = body["session"]["id"]
    status, body = server.call("POST", f"/v1/sessions/{session_id}/activate", {})
    assert status == 200, body
    return agent_id, session_id


def _create_mission_plan(server: Server, steps: list[dict[str, Any]], name: str) -> str:
    agent_id, session_id = _setup_plan(server, steps=steps, name=name)
    status, body = server.call(
        "POST",
        "/v1/plans",
        {
            "goal": f"mission plan {name}",
            "strategy": "deterministic",
            "steps": steps,
            "agent_id": agent_id,
            "session_id": session_id,
            "execution_mode": "mission",
        },
    )
    assert status == 201, body
    return body["plan"]["id"]


def _step_statuses(server: Server, plan_id: str) -> dict[str, str]:
    status, body = server.call("GET", f"/v1/plans/{plan_id}/steps")
    assert status == 200, body
    return {step["step_id"]: step["status"] for step in body["steps"]}


def _mission_link_count(db: Path, plan_id: str) -> int:
    import sqlite3

    conn = sqlite3.connect(db)
    try:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM plan_missions WHERE plan_id = ?", (plan_id,)
            ).fetchone()[0]
        )
    finally:
        conn.close()


def test_mission_plan_survives_sigkill_and_restart_without_duplicate_mission(
    tmp_path: Path,
) -> None:
    server = new_server(tmp_path)
    server.start()
    try:
        _register_echo_worker(server, "proc-echo-worker", "echo.proc")
        plan_id = _create_mission_plan(
            server,
            [
                {
                    "id": "only",
                    "tool": "echo",
                    "arguments": {"message": "x"},
                    "capability": "echo.proc",
                }
            ],
            name="proc-restart",
        )
        status, body = server.call("POST", f"/v1/plans/{plan_id}/execute", {})
        assert status == 200, body
        assert body["plan"]["status"] in {"executing", "ready"}
        db = tmp_path / "agent_core.db"
        assert _mission_link_count(db, plan_id) == 1
    finally:
        server.kill()  # a real crash: no shutdown hook runs

    restarted = new_server(tmp_path)
    restarted.start()
    try:
        # Persisted state is served by the new process, with no re-creation.
        status, body = restarted.call("GET", f"/v1/plans/{plan_id}")
        assert status == 200, body
        assert body["plan"]["execution_mode"] == "mission"
        # Executing again must reuse the same mission: no second link is written.
        status, body = restarted.call("POST", f"/v1/plans/{plan_id}/execute", {})
        assert status in (200, 409), body
        assert _mission_link_count(db, plan_id) == 1
    finally:
        restarted.stop()


def test_restarted_process_finishes_the_mission_plan_through_the_worker_path(
    tmp_path: Path,
) -> None:
    """The step is assigned before a SIGKILL. After the restart, the worker reports over HTTP.

    The restarted process's scheduler advances the mission, and the plan reaches completed.
    """
    server = new_server(tmp_path)
    server.start()
    try:
        worker_id = _register_echo_worker(server, "proc-finish-worker", "echo.finish")
        plan_id = _create_mission_plan(
            server,
            [
                {
                    "id": "job",
                    "tool": "echo",
                    "arguments": {"message": "y"},
                    "capability": "echo.finish",
                }
            ],
            name="proc-finish",
        )
        status, body = server.call("POST", f"/v1/plans/{plan_id}/execute", {})
        assert status == 200, body
        assert _wait_for(lambda: _step_statuses(server, plan_id).get("job") == "running")
    finally:
        server.kill()  # the assignment is open when the process dies

    restarted = new_server(tmp_path)
    restarted.start()
    try:
        status, body = restarted.call("GET", f"/v1/plans/{plan_id}/steps")
        assert status == 200, body
        mission_id = body["mission_id"]
        assert mission_id, "the plan must expose its mission after restart"
        # The restarted process still knows the assignment, and it belongs to this worker.
        token = restarted.worker_token(worker_id, scopes=["mission:work"])
        status, body = restarted.call(
            "POST",
            f"/v1/missions/{mission_id}/steps/job/result",
            {
                "correlation_id": "proc-finish-1",
                "outcome": "succeeded",
                "output": "done-after-restart",
            },
            token=token,
        )
        assert status in (200, 201), body
        # The restarted scheduler advances the mission; the plan mirror follows it to completed.
        assert _wait_for(lambda: _plan_status(restarted, plan_id) == "completed")
        assert _step_statuses(restarted, plan_id)["job"] == "succeeded"
    finally:
        restarted.stop()


def _plan_status(server: Server, plan_id: str) -> str:
    status, body = server.call("GET", f"/v1/plans/{plan_id}")
    assert status == 200, body
    return str(body["plan"]["status"])


def test_two_processes_executing_one_plan_create_exactly_one_mission(tmp_path: Path) -> None:
    """Duplicate prevention across processes: one mission per plan revision on shared SQLite."""
    import concurrent.futures

    first = new_server(tmp_path)
    first.start()
    try:
        _register_echo_worker(first, "proc-dup-worker", "echo.dup")
        plan_id = _create_mission_plan(
            first,
            [{"id": "d", "tool": "echo", "arguments": {"message": "z"}, "capability": "echo.dup"}],
            name="proc-dup",
        )
        # A second live process on the same database, started while the first still runs.
        second = new_server(tmp_path)
        second.start()
        try:

            def execute(server: Server) -> int:
                status, _ = server.call("POST", f"/v1/plans/{plan_id}/execute", {})
                return status

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                statuses = list(pool.map(execute, [first, second, first, second]))
            assert all(s in (200, 409) for s in statuses), statuses
            db = tmp_path / "agent_core.db"
            assert _mission_link_count(db, plan_id) == 1
            import sqlite3

            conn = sqlite3.connect(db)
            try:
                # Count the plan's missions through the authoritative link, not a trace guess.
                linked = conn.execute(
                    "SELECT COUNT(*) FROM plan_missions p JOIN coordination_missions m "
                    "ON m.mission_id = p.mission_id WHERE p.plan_id = ?",
                    (plan_id,),
                ).fetchone()[0]
                total = conn.execute("SELECT COUNT(*) FROM coordination_missions").fetchone()[0]
            finally:
                conn.close()
            # One plan, one mission, and no orphan mission anywhere in the database.
            assert linked == 1, f"expected one linked mission, found {linked}"
            assert total == 1, f"expected exactly one mission in the database, found {total}"
        finally:
            second.stop()
    finally:
        first.stop()
