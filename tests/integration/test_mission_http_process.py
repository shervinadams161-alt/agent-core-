"""Mission 5 over HTTP against a real server process.

Every test starts ``python -m agent_core serve`` as a child process on its own SQLite
file. Restart tests terminate the process with SIGKILL (a real crash) and start a new
one on the same database. Nothing here calls Python methods directly: the test
harness only speaks HTTP.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from .mission_harness import API_TOKEN, Server, new_server, wait_until


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    srv = new_server(tmp_path)
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


@pytest.fixture
def make_server(tmp_path: Path) -> Iterator[Any]:
    """Factory for servers that share one database (restart tests)."""
    created: list[Server] = []

    def factory(**kwargs: Any) -> Server:
        srv = new_server(tmp_path, **kwargs)
        created.append(srv)
        return srv

    yield factory
    for srv in created:
        srv.stop()


def _workers(s: Server) -> dict[str, Any]:
    a = s.register_worker("worker-a", ["deploy", "review"])
    c = s.register_worker("worker-c", ["review"])
    return {"a": a, "c": c, "ta": s.worker_token(a), "tc": s.worker_token(c)}


def _mission(s: Server, steps: list[dict[str, Any]]) -> str:
    status, body = s.call("POST", "/v1/missions", {"steps": steps}, operator=True)
    assert status == 201, body
    return body["mission_id"]


def _run(s: Server, mid: str) -> dict[str, Any]:
    status, body = s.call("POST", f"/v1/missions/{mid}/run", {}, operator=True)
    assert status == 200, body
    return body


def _state(run: dict[str, Any], step: str) -> tuple[str | None, str | None]:
    result = run["results"][step]
    return result["state"], result["error_code"]


SIMPLE = [{"step_id": "a", "required_capability": "deploy", "idempotent": True}]
GATED = [
    {
        "step_id": "a",
        "required_capability": "deploy",
        "idempotent": True,
        "allowed_handoffs": ["review"],
    },
    {
        "step_id": "b",
        "required_capability": "deploy",
        "depends_on": ["a"],
        "requires_approval": True,
    },
]


def _pending_approval(s: Server) -> str:
    status, body = s.call("GET", "/v1/approvals?status=pending", operator=True)
    assert status == 200
    assert len(body["approvals"]) == 1, body
    return body["approvals"][0]["id"]


# ---------------------------------------------------------------- round trips
class TestRoundTrips:
    def test_clarification_then_result_round_trip(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(server, SIMPLE)
        run1 = _run(server, mid)
        assert run1["waiting_steps"] == ["a"]
        assert _state(run1, "a") == ("waiting", "assigned")

        status, assignment = server.call(
            "GET", f"/v1/missions/{mid}/steps/a/assignment", token=w["ta"]
        )
        assert status == 200
        assert assignment["assignment"]["state"] == "open"

        status, asked = server.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/clarifications",
            {"correlation_id": "q-1", "question": "which region?"},
            token=w["ta"],
        )
        assert status == 201
        request_id = asked["request"]["request_id"]
        assert _state(_run(server, mid), "a") == ("waiting", "clarification_pending")

        status, answered = server.call(
            "POST",
            f"/v1/missions/{mid}/requests/{request_id}/answer",
            {"answer": "north"},
            operator=True,
        )
        assert status == 200 and answered["request"]["state"] == "answered"
        assert _state(_run(server, mid), "a") == ("waiting", "awaiting_result")

        status, seen = server.call("GET", f"/v1/missions/{mid}/steps/a/assignment", token=w["ta"])
        assert seen["clarification"]["state"] == "delivered"

        status, reported = server.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/result",
            {"correlation_id": "r-1", "outcome": "succeeded", "output": "deployed north"},
            token=w["ta"],
        )
        assert status == 201 and reported["request"]["state"] == "completed"
        final = _run(server, mid)
        assert final["succeeded"] is True
        assert final["results"]["a"]["output"] == "deployed north"
        assert final["mission"]["status"] == "completed"

        status, history = server.call(
            "GET",
            f"/v1/missions/{mid}/requests/{asked['request']['request_id']}/history",
            operator=True,
        )
        assert [h["to_state"] for h in history["history"]] == ["open", "answered", "delivered"]

    def test_approval_gated_step_round_trip(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(server, GATED)
        _run(server, mid)
        # Step a is still waiting for the worker: b has not been reached yet.
        server.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/result",
            {"correlation_id": "r-a", "outcome": "succeeded", "output": "a-done"},
            token=w["ta"],
        )
        paused = _run(server, mid)
        assert _state(paused, "a") == ("succeeded", None)
        assert _state(paused, "b") == ("waiting", "approval_pending")
        approval_id = _pending_approval(server)

        status, decided = server.call(
            "POST",
            f"/v1/approvals/{approval_id}/decision",
            {"approve": True, "reason": "reviewed"},
            operator=True,
        )
        assert status == 200, decided
        dispatched = _run(server, mid)
        assert _state(dispatched, "b") == ("waiting", "assigned")

        # Resume with a consumed approval must not be denied again.
        assert _state(_run(server, mid), "b") == ("waiting", "awaiting_result")
        status, _ = server.call(
            "POST",
            f"/v1/missions/{mid}/steps/b/result",
            {"correlation_id": "r-b", "outcome": "succeeded", "output": "b-done"},
            token=w["ta"],
        )
        assert status == 201
        assert _run(server, mid)["succeeded"] is True

        status, history = server.call("GET", f"/v1/approvals/{approval_id}/history", operator=True)
        events = [h["payload"].get("status", h["event_type"]) for h in history["history"]]
        assert "consumed" in events

    def test_handoff_round_trip_supervisor_chooses_recipient(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(
            server,
            [{"step_id": "h", "required_capability": "deploy", "allowed_handoffs": ["review"]}],
        )
        _run(server, mid)
        status, handed = server.call(
            "POST",
            f"/v1/missions/{mid}/steps/h/handoffs",
            {"correlation_id": "h-1", "capability": "review", "reason": "needs review"},
            token=w["ta"],
        )
        assert status == 201, handed
        # The worker names only a capability. The Supervisor picks the recipient on resume.
        assert _state(_run(server, mid), "h") == ("waiting", "handed_off")
        status, old = server.call(
            "POST",
            f"/v1/missions/{mid}/steps/h/result",
            {"correlation_id": "late", "outcome": "succeeded", "output": "x"},
            token=w["ta"],
        )
        assert status == 403  # the original worker no longer holds the step
        status, seen = server.call("GET", f"/v1/missions/{mid}/steps/h/assignment", token=w["tc"])
        assert status == 200 and seen["assignment"]["state"] == "open"
        status, _ = server.call(
            "POST",
            f"/v1/missions/{mid}/steps/h/result",
            {"correlation_id": "r-h", "outcome": "succeeded", "output": "reviewed"},
            token=w["tc"],
        )
        assert status == 201
        assert _run(server, mid)["succeeded"] is True


# ---------------------------------------------------------------- auth failures
class TestAuthFailures:
    def test_missing_token_is_401(self, server: Server) -> None:
        _workers(server)
        status, _ = server.call("GET", "/v1/missions/mis_x/steps/a/assignment", token=None)
        assert status == 401

    def test_operator_route_refuses_worker_token(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(server, SIMPLE)
        status, _ = server.call("POST", f"/v1/missions/{mid}/run", {}, token=w["ta"])
        assert status == 403

    def test_operator_route_without_operator_key_is_refused(self, server: Server) -> None:
        mid = _mission(server, SIMPLE)
        status, _ = server.call("POST", f"/v1/missions/{mid}/run", {})
        assert status in (401, 403)

    def test_worker_token_without_mission_scope_is_403(self, server: Server) -> None:
        a = server.register_worker("worker-x", ["deploy"])
        token = server.worker_token(a, scopes=["agent:run"])
        mid = _mission(server, SIMPLE)
        _run(server, mid)
        status, _ = server.call("GET", f"/v1/missions/{mid}/steps/a/assignment", token=token)
        assert status == 403

    def test_other_worker_cannot_read_or_report(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(server, SIMPLE)
        _run(server, mid)
        assert server.call("GET", f"/v1/missions/{mid}/steps/a/assignment", token=w["tc"])[0] == 403
        assert (
            server.call(
                "POST",
                f"/v1/missions/{mid}/steps/a/result",
                {"correlation_id": "x-1", "outcome": "succeeded", "output": "forged"},
                token=w["tc"],
            )[0]
            == 403
        )
        assert (
            server.call(
                "POST",
                f"/v1/missions/{mid}/steps/a/clarifications",
                {"correlation_id": "x-2", "question": "?"},
                token=w["tc"],
            )[0]
            == 403
        )

    def test_agent_token_cannot_decide_an_approval(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(
            server, [{"step_id": "b", "required_capability": "deploy", "requires_approval": True}]
        )
        _run(server, mid)
        approval_id = _pending_approval(server)
        status, _ = server.call(
            "POST",
            f"/v1/approvals/{approval_id}/decision",
            {"approve": True},
            token=w["ta"],
        )
        assert status in (401, 403)
        assert _state(_run(server, mid), "b") == ("waiting", "approval_pending")

    def test_handoff_to_capability_not_allowed_is_403(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(server, SIMPLE)  # no allowed_handoffs: default deny
        _run(server, mid)
        status, body = server.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/handoffs",
            {"correlation_id": "h-deny", "capability": "review"},
            token=w["ta"],
        )
        assert status == 403, body
        assert body["error"]["details"]["reason"] == "not_allowed"

    def test_handoff_to_unregistered_capability_is_400(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(
            server,
            [{"step_id": "a", "required_capability": "deploy", "allowed_handoffs": ["ghost"]}],
        )
        _run(server, mid)
        status, _ = server.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/handoffs",
            {"correlation_id": "h-ghost", "capability": "ghost"},
            token=w["ta"],
        )
        assert status == 400


# ---------------------------------------------------------------- duplicates and validation
class TestDuplicatesAndValidation:
    def test_retried_result_is_replayed_not_applied_twice(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(server, SIMPLE)
        _run(server, mid)
        body = {"correlation_id": "r-dup", "outcome": "succeeded", "output": "once"}
        first = server.call("POST", f"/v1/missions/{mid}/steps/a/result", body, token=w["ta"])
        again = server.call("POST", f"/v1/missions/{mid}/steps/a/result", body, token=w["ta"])
        assert first[0] == 201
        assert again[0] == 200 and again[1]["replayed"] is True
        assert again[1]["request"]["request_id"] == first[1]["request"]["request_id"]

    def test_reused_correlation_id_with_different_body_is_409(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(server, SIMPLE)
        _run(server, mid)
        server.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/result",
            {"correlation_id": "r-same", "outcome": "succeeded", "output": "one"},
            token=w["ta"],
        )
        status, _ = server.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/result",
            {"correlation_id": "r-same", "outcome": "succeeded", "output": "two"},
            token=w["ta"],
        )
        assert status == 409

    def test_duplicate_clarification_is_replayed(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(server, SIMPLE)
        _run(server, mid)
        body = {"correlation_id": "q-dup", "question": "why?"}
        first = server.call(
            "POST", f"/v1/missions/{mid}/steps/a/clarifications", body, token=w["ta"]
        )
        again = server.call(
            "POST", f"/v1/missions/{mid}/steps/a/clarifications", body, token=w["ta"]
        )
        assert first[0] == 201 and again[0] == 200 and again[1]["replayed"] is True

    def test_second_open_clarification_is_refused(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(server, SIMPLE)
        _run(server, mid)
        server.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/clarifications",
            {"correlation_id": "q-1", "question": "one"},
            token=w["ta"],
        )
        status, _ = server.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/clarifications",
            {"correlation_id": "q-2", "question": "two"},
            token=w["ta"],
        )
        assert status == 409

    def test_missing_correlation_id_is_400(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(server, SIMPLE)
        _run(server, mid)
        status, body = server.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/result",
            {"outcome": "succeeded", "output": "x"},
            token=w["ta"],
        )
        assert status == 400
        assert body["error"]["details"]["field"] == "correlation_id"

    def test_result_while_clarification_pending_is_409(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(server, SIMPLE)
        _run(server, mid)
        server.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/clarifications",
            {"correlation_id": "q-p", "question": "?"},
            token=w["ta"],
        )
        status, _ = server.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/result",
            {"correlation_id": "r-p", "outcome": "succeeded", "output": "x"},
            token=w["ta"],
        )
        assert status == 409

    def test_second_decision_on_an_approval_is_409(self, server: Server) -> None:
        mid = _mission(
            server, [{"step_id": "b", "required_capability": "deploy", "requires_approval": True}]
        )
        _run(server, mid)
        approval_id = _pending_approval(server)
        assert (
            server.call(
                "POST", f"/v1/approvals/{approval_id}/decision", {"approve": True}, operator=True
            )[0]
            == 200
        )
        status, _ = server.call(
            "POST", f"/v1/approvals/{approval_id}/decision", {"approve": False}, operator=True
        )
        assert status == 409
        assert (
            server.call("POST", f"/v1/approvals/{approval_id}/cancel", {}, operator=True)[0] == 409
        )

    def test_handoff_loop_is_refused(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(
            server,
            [
                {
                    "step_id": "h",
                    "required_capability": "deploy",
                    "allowed_handoffs": ["review", "deploy"],
                }
            ],
        )
        _run(server, mid)
        server.call(
            "POST",
            f"/v1/missions/{mid}/steps/h/handoffs",
            {"correlation_id": "h-1", "capability": "review"},
            token=w["ta"],
        )
        _run(server, mid)  # the supervisor hands the step to worker-c
        # worker-c now holds the step; asking for "deploy" (already used) is a loop.
        status, body = server.call(
            "POST",
            f"/v1/missions/{mid}/steps/h/handoffs",
            {"correlation_id": "h-2", "capability": "deploy"},
            token=w["tc"],
        )
        assert status == 409
        assert body["error"]["details"]["reason"] == "loop"
        # Handing back to a capability already used for this step is also a loop.
        status, body = server.call(
            "POST",
            f"/v1/missions/{mid}/steps/h/handoffs",
            {"correlation_id": "h-3", "capability": "review"},
            token=w["tc"],
        )
        assert status == 409
        assert body["error"]["details"]["reason"] == "loop"


# ---------------------------------------------------------------- timeouts and expiry
class TestTimeouts:
    def test_expired_clarification_is_terminal_and_unknown_outcome_for_non_idempotent(
        self, make_server: Any
    ) -> None:
        # scheduler=False: this test asserts the operator's run after expiry, so nothing else
        # may advance the mission in between.
        s = make_server(request_ttl=1, scheduler=False)
        s.start()
        w = _workers(s)
        mid = _mission(s, [{"step_id": "a", "required_capability": "deploy"}])
        _run(s, mid)
        status, asked = s.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/clarifications",
            {"correlation_id": "q-slow", "question": "?"},
            token=w["ta"],
        )
        assert status == 201
        # Lazy expiry on read: wait until both requests have expired, bounded, no fixed sleep.
        wait_until(
            lambda: _request_states(s, mid).get("clarification") == "expired",
            what="clarification request to expire",
        )
        status, body = s.call("GET", f"/v1/missions/{mid}/requests", operator=True)
        by_kind = {r["kind"]: r["state"] for r in body["requests"]}
        # An open assignment is a lease on the step: it expires on the same TTL.
        assert by_kind == {"assignment": "expired", "clarification": "expired"}
        status, _ = s.call(
            "POST",
            f"/v1/missions/{mid}/requests/{asked['request']['request_id']}/answer",
            {"answer": "late"},
            operator=True,
        )
        assert status == 409
        run = _run(s, mid)
        assert _state(run, "a") == ("failed", "unknown_outcome")
        assert run["succeeded"] is False

    def test_expired_assignment_for_idempotent_step_is_plain_expiry(self, make_server: Any) -> None:
        s = make_server(request_ttl=1, scheduler=False)
        s.start()
        _workers(s)
        mid = _mission(s, SIMPLE)
        _run(s, mid)
        wait_until(
            lambda: _assignment_state(s, mid) == "expired",
            what="assignment lease to expire",
        )
        assert _state(_run(s, mid), "a") == ("failed", "assignment_expired")

    def test_unanswered_approval_expires_and_fails_closed(self, make_server: Any) -> None:
        # scheduler=False: the operator's decision and run are the events under test.
        s = make_server(approval_ttl=1, scheduler=False)
        s.start()
        mid = _mission(
            s, [{"step_id": "b", "required_capability": "deploy", "requires_approval": True}]
        )
        _run(s, mid)
        approval_id = _pending_approval(s)
        wait_until(
            lambda: _approval_status(s, approval_id) == "expired",
            what="approval to expire",
        )
        assert (
            s.call(
                "POST", f"/v1/approvals/{approval_id}/decision", {"approve": True}, operator=True
            )[0]
            == 409
        )
        assert _state(_run(s, mid), "b") == ("failed", "approval_denied")
        status, history = s.call("GET", f"/v1/approvals/{approval_id}/history", operator=True)
        assert any(h["payload"].get("status") == "expired" for h in history["history"])

    def test_expiry_sweep_moves_pending_approval(self, make_server: Any) -> None:
        # scheduler=False and no status read: a read expires the approval lazily, which
        # would leave the explicit sweep nothing to move. Wait on the approval's own deadline.
        s = make_server(approval_ttl=1, scheduler=False)
        s.start()
        mid = _mission(
            s, [{"step_id": "b", "required_capability": "deploy", "requires_approval": True}]
        )
        _run(s, mid)
        approval_id = _pending_approval(s)
        deadline = _approval_expires_at(s, approval_id)
        wait_until(lambda: _clock_past(deadline), what="approval deadline to pass")
        status, body = s.call("POST", "/v1/approvals/expire", {}, operator=True)
        assert status == 200 and body["expired"] == 1
        assert s.call("POST", "/v1/approvals/expire", {}, operator=True)[1]["expired"] == 0


class TestSchedulerDrivenExpiry:
    def test_scheduler_fails_expired_approval_without_any_operator_call(
        self, make_server: Any
    ) -> None:
        """Regression for the flaky expiry tests: the background scheduler is a real actor.

        With the scheduler on and no operator call, an expired approval must fail the mission
        closed, and the approval must end expired. A test that calls `run` after the TTL must
        account for this, because the mission may already be terminal (409).
        """
        s = make_server(approval_ttl=1)
        s.start()
        mid = _mission(
            s, [{"step_id": "b", "required_capability": "deploy", "requires_approval": True}]
        )
        _run(s, mid)
        approval_id = _pending_approval(s)
        wait_until(
            lambda: _mission_status(s, mid) == "failed",
            what="scheduler to fail the mission after approval expiry",
        )
        status, history = s.call("GET", f"/v1/approvals/{approval_id}/history", operator=True)
        assert status == 200
        assert any(h["payload"].get("status") == "expired" for h in history["history"])
        # The mission is terminal, so an operator run is refused rather than re-advancing it.
        status, body = s.call("POST", f"/v1/missions/{mid}/run", {}, operator=True)
        assert status == 409 and body["error"]["code"] == "conflict", body


def _request_states(s: Server, mid: str) -> dict[str, str]:
    status, body = s.call("GET", f"/v1/missions/{mid}/requests", operator=True)
    assert status == 200, body
    return {r["kind"]: r["state"] for r in body["requests"]}


def _assignment_state(s: Server, mid: str) -> str | None:
    return _request_states(s, mid).get("assignment")


def _approval_status(s: Server, approval_id: str) -> str:
    status, body = s.call("GET", f"/v1/approvals/{approval_id}", operator=True)
    assert status == 200, body
    return str(body["approval"]["status"])


def _approval_expires_at(s: Server, approval_id: str) -> datetime:
    status, body = s.call("GET", f"/v1/approvals/{approval_id}", operator=True)
    assert status == 200, body
    return datetime.fromisoformat(str(body["approval"]["expires_at"]).replace("Z", "+00:00"))


def _clock_past(deadline: datetime) -> bool:
    return datetime.now(UTC) >= deadline


def _mission_status(s: Server, mid: str) -> str:
    status, body = s.call("GET", f"/v1/missions/{mid}", operator=True)
    assert status == 200, body
    return str(body["status"])


# ---------------------------------------------------------------- restarts and resume
class TestRestartsAndResume:
    # Every server here uses scheduler=False. These tests assert the operator's resume (`run`)
    # after a restart. With the background scheduler on, it can advance the mission between the
    # test's own calls, so the explicit `run` returns 409 "already finished". That is the same
    # test-side race fixed in Mission 2. Scheduler-driven restart recovery is covered by
    # tests/unit/test_mission_scheduler.py::test_restart_resumes_active_missions.
    def test_crash_while_waiting_for_clarification_then_resume(self, make_server: Any) -> None:
        s = make_server(scheduler=False)
        s.start()
        w = _workers(s)
        mid = _mission(s, SIMPLE)
        _run(s, mid)
        status, asked = s.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/clarifications",
            {"correlation_id": "q-crash", "question": "which?"},
            token=w["ta"],
        )
        assert status == 201
        s.kill()  # SIGKILL: no shutdown code runs

        restarted = make_server(scheduler=False)
        restarted.start()
        assert restarted.call("GET", f"/v1/missions/{mid}", operator=True)[1]["status"] == "active"
        restarted.call(
            "POST",
            f"/v1/missions/{mid}/requests/{asked['request']['request_id']}/answer",
            {"answer": "south"},
            operator=True,
        )
        assert _state(_run(restarted, mid), "a") == ("waiting", "awaiting_result")
        restarted.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/result",
            {"correlation_id": "r-after", "outcome": "succeeded", "output": "ok"},
            token=w["ta"],
        )
        assert _run(restarted, mid)["succeeded"] is True

    def test_crash_while_waiting_for_approval_then_approve_after_restart(
        self, make_server: Any
    ) -> None:
        s = make_server(scheduler=False)
        s.start()
        mid = _mission(
            s, [{"step_id": "b", "required_capability": "deploy", "requires_approval": True}]
        )
        _workers(s)
        _run(s, mid)
        approval_id = _pending_approval(s)
        s.kill()

        restarted = make_server(scheduler=False)
        restarted.start()
        assert _state(_run(restarted, mid), "b") == ("waiting", "approval_pending")
        assert (
            restarted.call(
                "POST", f"/v1/approvals/{approval_id}/decision", {"approve": True}, operator=True
            )[0]
            == 200
        )
        # The approval decision wakes the background scheduler, so the step may already be
        # dispatched when this explicit run arrives. Both states mean "dispatched once, waiting".
        assert _state(_run(restarted, mid), "b") in {
            ("waiting", "assigned"),
            ("waiting", "awaiting_result"),
        }

    def test_crash_while_coordination_approval_is_pending_then_resume(
        self, make_server: Any
    ) -> None:
        s = make_server(scheduler=False)
        s.start()
        status, registered = s.call(
            "POST",
            "/v1/agents",
            {
                "name": "coordination-restart-worker",
                "capabilities": ["echo"],
                "allowed_tools": ["echo"],
            },
        )
        assert status == 201, registered
        request = {
            "steps": [
                {
                    "step_id": "a",
                    "required_capability": "echo",
                    "payload": {"tool": "echo", "arguments": {"message": "restart"}},
                    "requires_approval": True,
                }
            ]
        }
        status, first = s.call("POST", "/v1/supervisor/coordinate", request, operator=True)
        assert status == 409, first
        coordination_id = first["coordination_id"]
        request["coordination_id"] = coordination_id
        approval_id = _pending_approval(s)
        s.kill()

        restarted = make_server(scheduler=False)
        restarted.start()
        status, pending = restarted.call(
            "POST", "/v1/supervisor/coordinate", request, operator=True
        )
        assert status == 409, pending
        assert pending["results"]["a"]["error_code"] == "approval_pending"
        assert (
            restarted.call(
                "POST",
                f"/v1/approvals/{approval_id}/decision",
                {"approve": True},
                operator=True,
            )[0]
            == 200
        )
        status, resumed = restarted.call(
            "POST", "/v1/supervisor/coordinate", request, operator=True
        )
        assert status == 200, resumed
        assert resumed["succeeded"] is True
        assert resumed["coordination_id"] == coordination_id

    def test_crash_after_dispatch_resumes_without_redispatch(self, make_server: Any) -> None:
        s = make_server(scheduler=False)
        s.start()
        w = _workers(s)
        mid = _mission(s, SIMPLE)
        _run(s, mid)
        assignment_before = s.call("GET", f"/v1/missions/{mid}/steps/a/assignment", token=w["ta"])[
            1
        ]
        s.kill()

        restarted = make_server(scheduler=False)
        restarted.start()
        _run(restarted, mid)  # recovery must not create a second assignment
        assignment_after = restarted.call(
            "GET", f"/v1/missions/{mid}/steps/a/assignment", token=w["ta"]
        )[1]
        assert (
            assignment_after["assignment"]["request_id"]
            == assignment_before["assignment"]["request_id"]
        )
        restarted.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/result",
            {"correlation_id": "r-restart", "outcome": "succeeded", "output": "ok"},
            token=w["ta"],
        )
        assert _run(restarted, mid)["succeeded"] is True


# ---------------------------------------------------------------- cancellation
class TestCancellation:
    def test_cancel_closes_open_requests_and_blocks_further_work(self, server: Server) -> None:
        w = _workers(server)
        mid = _mission(server, SIMPLE)
        _run(server, mid)
        server.call(
            "POST",
            f"/v1/missions/{mid}/steps/a/clarifications",
            {"correlation_id": "q-c", "question": "?"},
            token=w["ta"],
        )
        status, body = server.call("POST", f"/v1/missions/{mid}/cancel", {}, operator=True)
        assert status == 200 and body["status"] == "cancelled" and body["requests_cancelled"] >= 1
        assert (
            server.call(
                "POST",
                f"/v1/missions/{mid}/steps/a/result",
                {"correlation_id": "r-c", "outcome": "succeeded", "output": "x"},
                token=w["ta"],
            )[0]
            == 409
        )
        assert server.call("POST", f"/v1/missions/{mid}/run", {}, operator=True)[0] == 409

    def test_cancel_pending_approval_is_one_shot(self, server: Server) -> None:
        mid = _mission(
            server, [{"step_id": "b", "required_capability": "deploy", "requires_approval": True}]
        )
        _run(server, mid)
        approval_id = _pending_approval(server)
        status, body = server.call(
            "POST", f"/v1/approvals/{approval_id}/cancel", {"reason": "not needed"}, operator=True
        )
        assert status == 200 and body["approval"]["status"] == "cancelled"
        assert (
            server.call("POST", f"/v1/approvals/{approval_id}/cancel", {}, operator=True)[0] == 409
        )
        status, history = server.call("GET", f"/v1/approvals/{approval_id}/history", operator=True)
        assert any(h["payload"].get("status") == "cancelled" for h in history["history"])


def test_operator_revokes_approved_approval_before_dispatch(make_server: Any) -> None:
    s = make_server(scheduler=False)
    s.start()
    w = _workers(s)
    mid = _mission(
        s, [{"step_id": "b", "required_capability": "deploy", "requires_approval": True}]
    )
    _run(s, mid)
    approval_id = _pending_approval(s)
    assert (
        s.call("POST", f"/v1/approvals/{approval_id}/decision", {"approve": True}, operator=True)[0]
        == 200
    )

    status, body = s.call(
        "POST",
        f"/v1/approvals/{approval_id}/revoke",
        {"reason": "invocation changed"},
        operator=True,
    )
    assert status == 200, body
    assert body["approval"]["status"] == "revoked"
    assert s.call("POST", f"/v1/approvals/{approval_id}/revoke", {}, token=w["ta"])[0] == 403
    assert s.call("POST", f"/v1/approvals/{approval_id}/revoke", {}, operator=True)[0] == 409
    run = _run(s, mid)
    assert run["results"]["b"]["error_code"] == "approval_denied"
    assert run["mission"]["status"] == "failed"


def test_api_token_constant_is_not_empty() -> None:
    assert API_TOKEN
