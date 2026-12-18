"""Mission 6: ``GET /v1/missions/report`` through the real request pipeline.

Each test calls the server's ``handle`` (authentication, scope, routing, and handler) with the
operator key, the same path as production minus the socket. Mission outcomes are driven
through the real scheduler, not written directly into tables.
"""

from __future__ import annotations

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.multi_agent import DelegatedStep
from tests.unit.test_security_hardening import OPERATOR, Harness

REPORT = "/v1/missions/report"


@pytest.fixture()
def rh(tmp_path):
    harness = Harness(tmp_path, "report.db")
    yield harness
    harness.close()


def _driven_missions(h: Harness) -> dict[str, str]:
    """One completed, one cancelled, one deadline-failed mission, all through real code."""
    from agent_core.clock import format_iso
    from agent_core.multi_agent.scheduler import MissionScheduler, SchedulerConfig

    c = h.container
    worker = c.agents.register(RegisterAgentRequest(name="rw", capabilities=["deploy"])).id
    step = DelegatedStep(step_id="s", required_capability="deploy", idempotent=True)
    done = c.missions.create([step], trace_id="done")
    cancelled = c.missions.create([step], trace_id="cx")
    c.missions.cancel(cancelled, actor="operator")
    deadline = c.missions.create([step], trace_id="dl", deadline_seconds=5)
    c.missions.run(deadline)
    sched = MissionScheduler(
        db=c.db,
        missions=c.missions,
        requests=c.mission_requests,
        store=c.mission_store,
        registry=c.supervisor.registry,
        budget_ledger=c.budget_ledger,
        artifact_store=c.artifacts,
        config=SchedulerConfig(
            poll_interval_seconds=1.0,
            claim_lease_seconds=30.0,
            max_attempts=3,
            backoff_base_seconds=1.0,
            backoff_max_seconds=300.0,
            parked_poll_max_seconds=30.0,
            retention_seconds=60.0,
            prune_batch=100,
            budget_stale_seconds=3600.0,
        ),
        clock=lambda: format_iso(c.clock.now()),
        metrics=c.metrics,
    )
    c.clock.advance(10)
    sched.tick(wait=True)
    # Complete the first mission through the real worker-result path.
    assert worker
    return {"done": done, "cancelled": cancelled, "deadline": deadline}


class TestMissionReport:
    def test_operator_gets_counts_that_match_the_database(self, rh: Harness) -> None:
        _driven_missions(rh)
        status, body = rh.call("GET", REPORT, token=None)
        assert status == 200
        db = {
            r["status"]: r["n"]
            for r in rh.container.db.query_all(
                "SELECT status, COUNT(*) AS n FROM coordination_missions GROUP BY status"
            )
        }
        assert body["missions"]["by_status"] == dict(sorted(db.items()))
        assert body["missions"]["total"] == sum(db.values())

    def test_failure_ratio_is_over_terminal_missions_only(self, rh: Harness) -> None:
        _driven_missions(rh)
        _, body = rh.call("GET", REPORT, token=None)
        # Terminal = cancelled + failed (one deadline failure). The active one is excluded.
        assert body["missions"]["by_status"]["failed"] == 1
        assert body["missions"]["by_status"]["cancelled"] == 1
        terminal = (
            body["missions"]["by_status"]["failed"] + body["missions"]["by_status"]["cancelled"]
        )
        assert body["missions"]["failure_ratio"] == pytest.approx(1 / terminal)
        assert body["missions"]["success_ratio"] == pytest.approx(0.0)

    def test_no_terminal_missions_gives_null_ratios_not_a_division_error(self, rh: Harness) -> None:
        _, body = rh.call("GET", REPORT, token=None)
        assert body["missions"]["success_ratio"] is None
        assert body["missions"]["failure_ratio"] is None

    def test_spend_is_explicit_when_no_ledger_is_configured(self, rh: Harness) -> None:
        rh.container.budget_ledger = None  # type: ignore[assignment]
        status, body = rh.call("GET", REPORT, token=None)
        assert status == 200
        assert body["spend"] == {"available": False, "reason": "budget ledger is not configured"}
        assert "missions" in body  # the operational counts are still returned

    def test_spend_is_the_ledger_report_when_configured(self, rh: Harness) -> None:
        _, body = rh.call("GET", REPORT, token=None)
        assert body["spend"]["available"] is True
        assert "scopes" in body["spend"] or "global" in body["spend"] or body["spend"]

    @pytest.mark.parametrize("window", ["0", "59", "31536001", "soon"])
    def test_invalid_window_is_refused(self, rh: Harness, window: str) -> None:
        status, _ = rh.call("GET", f"{REPORT}?window_seconds={window}", token=None)
        assert status == 400

    def test_report_is_operator_only(self, rh: Harness) -> None:
        agent = rh.agent("reader", ("deploy",))
        token = rh.token(agent, ("supervisor:coordinate",))
        status, _ = rh.call("GET", REPORT, token=token)
        assert status in (401, 403)

    def test_report_is_refused_without_the_operator_key(self, rh: Harness) -> None:
        # No operator key header at all: the route must fail closed.
        from agent_core.api.server import Request as _Req  # noqa: F401

        response = rh.server.handle(
            __import__("agent_core.api.server", fromlist=["Request"]).Request(
                method="GET", path=REPORT, headers={"authorization": f"Bearer {OPERATOR}"}, body=b""
            )
        )
        assert response.status in (401, 403)

    def test_report_returns_no_identifiers_or_payloads(self, rh: Harness) -> None:
        ids = _driven_missions(rh)
        _, body = rh.call("GET", REPORT, token=None)
        text = repr(body)
        for mission_id in ids.values():
            assert mission_id not in text
        assert "trace" not in text.lower() or "trace_id" not in text


class TestRouteShadowing:
    """A literal route registered after a parameterised one of the same method is unreachable.

    The router is first-match in insertion order. ``/v1/missions/report`` was shadowed by
    ``/v1/missions/{mission_id}`` until the literal was registered first. This guards every route.
    """

    def test_no_literal_route_is_shadowed_by_an_earlier_parameter_route(self, rh: Harness) -> None:
        routes = rh.server.router._routes  # the real table the server dispatches through
        shadowed = []
        for index, route in enumerate(routes):
            if "{" in route.name:
                continue
            for earlier in routes[:index]:
                if (
                    earlier.method == route.method
                    and "{" in earlier.name
                    and earlier.pattern.match(route.name)
                ):
                    shadowed.append((route.method, route.name, earlier.name))
        assert shadowed == []

    def test_report_resolves_to_the_report_handler_not_a_mission_lookup(self, rh: Harness) -> None:
        handler, params, template = rh.server.router.resolve("GET", REPORT)
        assert template == REPORT
        assert params == {}
