"""API hardening: request identity, rate limiting, metrics and diagnostics endpoints."""

from __future__ import annotations

import io
import json
import re
import threading
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.router import Request
from agent_core.api.server import ApiServer, create_server
from agent_core.bootstrap import Container, build_container
from agent_core.config import Settings
from agent_core.observability.context import current_request_id
from agent_core.observability.logging import JsonLogger, LogLevel
from agent_core.observability.ratelimit import FixedWindowRateLimiter
from agent_core.persistence.migrations import MIGRATIONS

AUTH = {"authorization": "Bearer test-token"}
OPERATOR = {"authorization": "Bearer test-token", "x-operator-key": "test-operator-key"}
GENERATED_ID = re.compile(r"^req_[0-9a-hjkmnp-tv-z]{16}$")
LATEST_SCHEMA_VERSION = MIGRATIONS[-1].version


@pytest.fixture()
def server(container: Container):
    s = create_server(container)
    try:
        yield s
    finally:
        s.close()


def _call(
    server: ApiServer,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    client: str | None = None,
):
    request = Request(
        method=method,
        path=path,
        headers={k.lower(): v for k, v in (headers or {}).items()},
        body=json.dumps(body).encode() if body is not None else b"",
        client=client,
    )
    return server.handle(request)


class TestRequestId:
    def test_every_response_carries_a_generated_request_id(self, server: ApiServer) -> None:
        for method, path, headers in (
            ("GET", "/v1/health", None),
            ("GET", "/v1/agents", AUTH),
            ("GET", "/v1/agents", None),  # 401
            ("GET", "/v1/nope", AUTH),  # 404
            ("DELETE", "/v1/tasks", AUTH),  # 405
        ):
            response = _call(server, method, path, headers=headers)
            assert GENERATED_ID.match(response.headers["X-Request-Id"]), (path, response.status)

    def test_request_ids_are_unique_per_request(self, server: ApiServer) -> None:
        ids = {_call(server, "GET", "/v1/health").headers["X-Request-Id"] for _ in range(25)}
        assert len(ids) == 25

    def test_a_well_formed_supplied_id_is_echoed(self, server: ApiServer) -> None:
        response = _call(server, "GET", "/v1/health", headers={"X-Request-Id": "edge-1.2:abc_x"})
        assert response.headers["X-Request-Id"] == "edge-1.2:abc_x"

    @pytest.mark.parametrize(
        "supplied",
        ["", "has space", "has\nnewline", "a" * 129, 'quote"', "semi;colon", "tab\t"],
    )
    def test_a_malformed_supplied_id_is_rejected_without_echoing_it(
        self, server: ApiServer, supplied: str
    ) -> None:
        response = _call(server, "GET", "/v1/health", headers={"X-Request-Id": supplied})
        assert response.status == 400
        assert response.body["error"]["details"]["field"] == "X-Request-Id"
        assert response.headers["X-Request-Id"] != supplied
        assert GENERATED_ID.match(response.headers["X-Request-Id"])

    def test_the_request_id_is_bound_during_the_request_and_reset_after(
        self, server: ApiServer
    ) -> None:
        seen: list[str | None] = []

        def handler(_: Request):
            seen.append(current_request_id())
            from agent_core.api.router import Response

            return Response(status=200, body={"ok": True})

        server.router.add("GET", "/v1/_probe", handler)
        response = _call(server, "GET", "/v1/_probe", headers={**AUTH, "X-Request-Id": "probe-1"})
        assert seen == ["probe-1"]
        assert response.headers["X-Request-Id"] == "probe-1"
        assert current_request_id() is None

    def test_concurrent_requests_do_not_share_an_id(self, server: ApiServer) -> None:
        seen: dict[str, str] = {}
        lock = threading.Lock()

        def handler(request: Request):
            import time

            from agent_core.api.router import Response

            expected = request.header("x-request-id")
            time.sleep(0.01)  # keep both requests open at the same time
            with lock:
                seen[expected] = current_request_id() or ""
            return Response(status=200, body={})

        server.router.add("GET", "/v1/_probe", handler)

        def call(value: str) -> None:
            _call(server, "GET", "/v1/_probe", headers={**AUTH, "X-Request-Id": value})

        threads = [threading.Thread(target=call, args=(f"req-{i}",)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert seen == {f"req-{i}": f"req-{i}" for i in range(8)}

    def test_log_records_emitted_during_a_request_carry_the_request_id(
        self, settings: Settings
    ) -> None:
        stream = io.StringIO()
        container = build_container(
            settings,
            logger=JsonLogger("test", level=LogLevel.DEBUG, stream=stream),
            env={},
        )
        try:
            server = create_server(container)

            def boom(_: Request):
                raise RuntimeError("kaboom")

            server.router.add("GET", "/v1/_boom", boom)
            response = _call(server, "GET", "/v1/_boom", headers={**AUTH, "X-Request-Id": "boom-1"})
            assert response.status == 500
            assert "kaboom" not in json.dumps(response.body)
        finally:
            container.close()
        record = json.loads(stream.getvalue().strip().splitlines()[-1])
        assert record["message"] == "api.unhandled_error"
        assert record["fields"]["request_id"] == "boom-1"
        assert record["fields"]["error_type"] == "RuntimeError"


class TestTraceId:
    def _register(self, server: ApiServer, headers: dict[str, str]) -> tuple[str, Any]:
        response = _call(server, "POST", "/v1/agents", {"name": "traced"}, headers=headers)
        assert response.status == 201, response.body
        return response.headers["X-Request-Id"], response.body["agent"]["id"]

    def test_the_request_id_is_used_as_trace_id_when_no_header_is_sent(
        self, server: ApiServer, container: Container
    ) -> None:
        request_id, agent_id = self._register(server, AUTH)
        events = container.events.list(aggregate_id=agent_id)
        assert events
        assert {event["trace_id"] for event in events} == {request_id}

    def test_an_explicit_trace_id_wins(self, server: ApiServer, container: Container) -> None:
        _, agent_id = self._register(server, {**AUTH, "X-Trace-Id": "trc-external-1"})
        events = container.events.list(aggregate_id=agent_id)
        assert {event["trace_id"] for event in events} == {"trc-external-1"}

    def test_a_malformed_trace_id_is_rejected(self, server: ApiServer) -> None:
        response = _call(
            server, "POST", "/v1/agents", {"name": "traced"}, headers={**AUTH, "X-Trace-Id": "a b"}
        )
        assert response.status == 400
        assert response.body["error"]["details"]["field"] == "X-Trace-Id"


@pytest.fixture()
def limited(settings: Settings):
    container = build_container(settings.with_overrides(api_rate_limit_per_minute=3), env={})
    server = create_server(container)
    try:
        yield server, container
    finally:
        server.close()
        container.close()


class TestRateLimiting:
    def test_headers_are_present_on_every_response(self, limited) -> None:
        server, _ = limited
        first = _call(server, "GET", "/v1/health")
        assert first.status == 200
        assert first.headers["X-RateLimit-Limit"] == "3"
        assert first.headers["X-RateLimit-Remaining"] == "2"
        assert int(first.headers["X-RateLimit-Reset"]) == 60
        assert "Retry-After" not in first.headers

    def test_the_request_over_the_limit_is_refused(self, limited) -> None:
        server, _ = limited
        for _ in range(3):
            assert _call(server, "GET", "/v1/health").status == 200
        refused = _call(server, "GET", "/v1/health")
        assert refused.status == 429
        assert refused.body["error"]["code"] == "rate_limited"
        assert refused.body["error"]["details"]["limit_per_minute"] == 3
        assert refused.headers["X-RateLimit-Remaining"] == "0"
        assert refused.headers["Retry-After"] == refused.headers["X-RateLimit-Reset"]

    def test_a_refused_request_is_not_handled(self, limited) -> None:
        server, container = limited
        for index in range(3):
            assert _call(server, "POST", "/v1/agents", {"name": f"a{index}"}, AUTH).status == 201
        refused = _call(server, "POST", "/v1/agents", {"name": "never"}, AUTH)
        assert refused.status == 429
        assert [a.name for a in container.agents.list()] == ["a0", "a1", "a2"]

    def test_unauthenticated_and_public_requests_are_counted_too(self, limited) -> None:
        server, _ = limited
        assert _call(server, "GET", "/v1/agents").status == 401
        assert _call(server, "GET", "/v1/health").status == 200
        assert _call(server, "GET", "/v1/version").status == 200
        assert _call(server, "GET", "/v1/health").status == 429

    def test_clients_have_separate_windows(self, limited) -> None:
        server, _ = limited
        for _ in range(3):
            assert _call(server, "GET", "/v1/health", client="10.0.0.1").status == 200
        assert _call(server, "GET", "/v1/health", client="10.0.0.1").status == 429
        assert _call(server, "GET", "/v1/health", client="10.0.0.2").status == 200

    def test_the_window_rolls_over(self, limited) -> None:
        server, _ = limited
        now = [0.0]
        server.rate_limiter = FixedWindowRateLimiter(2, time_fn=lambda: now[0])
        assert _call(server, "GET", "/v1/health").status == 200
        assert _call(server, "GET", "/v1/health").status == 200
        assert _call(server, "GET", "/v1/health").status == 429
        now[0] = 60.0
        assert _call(server, "GET", "/v1/health").status == 200

    def test_refusals_are_counted_in_metrics(self, limited) -> None:
        server, container = limited
        for _ in range(4):
            _call(server, "GET", "/v1/health")
        counters = {c["name"]: c["value"] for c in container.metrics.snapshot()["counters"]}
        assert counters["agent_core_api_rate_limited_total"] == 1

    def test_no_headers_when_the_limiter_is_disabled(self, server: ApiServer) -> None:
        response = _call(server, "GET", "/v1/health")
        assert not any(name.lower().startswith("x-ratelimit") for name in response.headers)


class TestMetricsEndpoints:
    def test_json_metrics_require_the_bearer_token(self, server: ApiServer) -> None:
        assert _call(server, "GET", "/v1/metrics").status == 401
        assert _call(server, "GET", "/v1/metrics/prometheus").status == 401
        assert _call(server, "GET", "/v1/diagnostics").status == 401

    def test_json_metrics_have_process_and_persisted_sections(
        self, server: ApiServer, container: Container
    ) -> None:
        container.agents.register(RegisterAgentRequest(name="counted"))
        response = _call(server, "GET", "/v1/metrics", headers=AUTH)
        assert response.status == 200
        body = response.body
        assert body["persisted"]["entities"]["agents"]["ready"] == 1
        assert body["persisted"]["totals"]["agents"] == 1
        assert body["process"]["uptime_seconds"] >= 0

    def test_requests_are_counted_by_method_route_template_and_status(
        self, server: ApiServer, container: Container
    ) -> None:
        agent = container.agents.register(RegisterAgentRequest(name="counted"))
        _call(server, "GET", f"/v1/agents/{agent.id}", headers=AUTH)
        _call(server, "GET", "/v1/agents/agt_missing", headers=AUTH)  # 404 on the same template
        _call(server, "GET", "/v1/nope", headers=AUTH)
        counters = [
            c
            for c in container.metrics.snapshot()["counters"]
            if c["name"].endswith("requests_total")
        ]
        assert {
            "name": "agent_core_api_requests_total",
            "labels": {"method": "GET", "route": "/v1/agents/{agent_id}", "status": "200"},
            "value": 1.0,
        } in counters
        assert {
            "name": "agent_core_api_requests_total",
            "labels": {"method": "GET", "route": "/v1/agents/{agent_id}", "status": "404"},
            "value": 1.0,
        } in counters
        assert {
            "name": "agent_core_api_requests_total",
            "labels": {"method": "GET", "route": "unmatched", "status": "404"},
            "value": 1.0,
        } in counters
        # no series is labelled with a concrete id or an unbounded path
        assert all("agt_" not in str(c["labels"]) for c in counters)

    def test_request_duration_is_observed(self, server: ApiServer, container: Container) -> None:
        _call(server, "GET", "/v1/health")
        histograms = [
            h
            for h in container.metrics.snapshot()["histograms"]
            if h["name"] == "agent_core_api_request_duration_seconds"
        ]
        assert histograms and histograms[0]["count"] == 1
        assert histograms[0]["labels"] == {"method": "GET", "route": "/v1/health"}

    def test_prometheus_endpoint_is_text(self, server: ApiServer, container: Container) -> None:
        container.agents.register(RegisterAgentRequest(name="counted"))
        _call(server, "GET", "/v1/health")  # so the request counter has a series
        response = _call(server, "GET", "/v1/metrics/prometheus", headers=AUTH)
        assert response.status == 200
        assert response.headers["Content-Type"] == "text/plain; version=0.0.4; charset=utf-8"
        text = response.body
        assert isinstance(text, str)
        assert 'agent_core_agents{status="ready"} 1' in text
        assert "# TYPE agent_core_api_requests_total counter" in text
        assert "agent_core_process_uptime_seconds" in text
        assert text.endswith("\n")


class TestDiagnosticsEndpoint:
    def _task(self, container: Container) -> str:
        agent = container.agents.register(RegisterAgentRequest(name="diag"))
        session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="long running",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        container.tasks.enqueue(task.id)
        return task.id

    def test_snapshot_sections(self, server: ApiServer, container: Container) -> None:
        container.agents.register(RegisterAgentRequest(name="diag"))
        response = _call(server, "GET", "/v1/diagnostics", headers=AUTH)
        assert response.status == 200
        body = response.body
        assert body["status"] == "ok"
        assert body["version"] and body["api"] == "v1"
        assert body["database"]["reachable"] is True
        assert body["database"]["schema_version"] == LATEST_SCHEMA_VERSION
        assert body["database"]["size_bytes"] > 0
        assert body["entities"]["agents"]["ready"] == 1
        assert body["totals"]["events"] > 0
        assert body["tasks"]["stuck"] == []
        assert body["tasks"]["stuck_after_seconds"] == 900
        assert body["worker"]["running"] is False
        assert [p["provider"] for p in body["providers"]] == ["mock"]
        assert body["tools"]["registered"] >= 5 and body["tools"]["disabled"] == []
        assert body["budget"]["limits"]["max_tokens"] == 100_000
        assert body["budget"]["limits"]["max_cost_usd"] == 10.0
        assert body["budget"]["limits"]["fail_on_unknown_pricing"] is False
        assert body["budget"]["used_tokens"] == 0
        assert body["budget"]["remaining_tokens"] == 100_000
        assert body["budget"]["active_reservations"] == 0
        assert set(body["recent_errors"]) == {"tasks", "tools", "models"}
        assert body["configuration"]["api_token_configured"] is True

    def test_budget_block_is_null_when_the_database_is_unreachable(
        self, settings: Settings
    ) -> None:
        container = build_container(settings, env={})
        server = create_server(container)
        try:
            container.db.close()
            response = _call(server, "GET", "/v1/diagnostics", headers=AUTH)
            assert response.status == 200
            assert response.body["status"] == "failing"
            assert response.body["budget"] is None
        finally:
            server.close()
            container.close()

    def test_no_secret_or_path_leaks(self, server: ApiServer) -> None:
        response = _call(server, "GET", "/v1/diagnostics", headers=AUTH)
        rendered = json.dumps(response.body)
        assert "test-token" not in rendered
        assert "test-operator-key" not in rendered
        assert ".db" not in rendered  # no database path

    def test_a_stuck_task_degrades_the_status(
        self, clock_container: Container, manual_clock, settings: Settings
    ) -> None:
        server = create_server(clock_container)
        try:
            task_id = self._task(clock_container)
            clock_container.tasks.claim_for_execution(task_id)
            manual_clock.advance(120)
            response = _call(server, "GET", "/v1/diagnostics?stuck_after_seconds=60", headers=AUTH)
            assert response.status == 200
            body = response.body
            assert body["status"] == "degraded"
            assert body["tasks"]["stuck_after_seconds"] == 60
            assert [item["task_id"] for item in body["tasks"]["stuck"]] == [task_id]
            assert body["tasks"]["stuck"][0]["idle_seconds"] == pytest.approx(120, abs=1)
        finally:
            server.close()

    def test_a_fresh_running_task_is_not_stuck(
        self, clock_container: Container, manual_clock
    ) -> None:
        server = create_server(clock_container)
        try:
            task_id = self._task(clock_container)
            clock_container.tasks.claim_for_execution(task_id)
            manual_clock.advance(30)
            body = _call(server, "GET", "/v1/diagnostics?stuck_after_seconds=60", headers=AUTH).body
            assert body["status"] == "ok"
            assert body["tasks"]["stuck"] == []
        finally:
            server.close()

    def test_recent_errors_list_failed_tasks(self, server: ApiServer, container: Container) -> None:
        agent = container.agents.register(RegisterAgentRequest(name="diag"))
        session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="failing",
            input={"tool": "does.not.exist", "arguments": {}},
        )
        container.tasks.enqueue(task.id)
        container.runtime.execute(task.id)
        body = _call(server, "GET", "/v1/diagnostics", headers=AUTH).body
        assert body["recent_errors"]["tasks"][0]["task_id"] == task.id
        assert body["recent_errors"]["tasks"][0]["code"]

    def test_invalid_threshold_is_rejected(self, server: ApiServer) -> None:
        response = _call(server, "GET", "/v1/diagnostics?stuck_after_seconds=soon", headers=AUTH)
        assert response.status == 400
        assert response.body["error"]["details"]["field"] == "stuck_after_seconds"

    def test_an_unreachable_database_reports_failing(self, settings: Settings) -> None:
        container = build_container(settings, env={})
        server = create_server(container)
        try:
            container.db.close()
            response = _call(server, "GET", "/v1/diagnostics", headers=AUTH)
            assert response.status == 200
            assert response.body["status"] == "failing"
            assert response.body["database"]["reachable"] is False
            assert response.body["entities"] == {}
        finally:
            server.close()
            container.close()


class TestBudgetResetEndpoint:
    URL = "/v1/budget/reset"

    def test_requires_the_operator_key(self, server: ApiServer) -> None:
        response = _call(server, "POST", self.URL, body={"confirm": True}, headers=AUTH)
        assert response.status == 401
        assert response.body["error"]["details"]["reason"] == "operator_key_required"

    def test_requires_explicit_confirmation(self, server: ApiServer) -> None:
        response = _call(server, "POST", self.URL, body={}, headers=OPERATOR)
        assert response.status == 400
        assert response.body["error"]["details"]["field"] == "confirm"
        response = _call(server, "POST", self.URL, body={"confirm": False}, headers=OPERATOR)
        assert response.status == 400
        response = _call(server, "POST", self.URL, body={"confirm": "yes"}, headers=OPERATOR)
        assert response.status == 400

    def test_reset_clears_the_ledger_and_emits_an_audit_event(
        self, server: ApiServer, container: Container
    ) -> None:
        assert container.budget_ledger is not None
        container.budget_ledger.reserve("req_budget_test", tokens=50, cost_usd=0.5)
        before = _call(server, "GET", "/v1/diagnostics", headers=AUTH).body
        assert before["budget"]["reserved_tokens"] == 50
        response = _call(server, "POST", self.URL, body={"confirm": True}, headers=OPERATOR)
        assert response.status == 200
        assert response.body["removed"] == 1
        assert response.body["budget"]["reserved_tokens"] == 0
        assert response.body["budget"]["used_tokens"] == 0
        assert response.body["budget"]["limits"]["max_tokens"] == 100_000
        after = _call(server, "GET", "/v1/diagnostics", headers=AUTH).body
        assert after["budget"]["reserved_tokens"] == 0
        events = container.events.list(event_type="budget.reset")
        assert len(events) == 1
        assert events[0]["payload"]["removed_records"] == 1
        assert events[0]["payload"]["actor"] == "operator"

    def test_budget_reset_is_a_known_audit_category(self, server: ApiServer) -> None:
        response = _call(server, "POST", self.URL, body={"confirm": True}, headers=OPERATOR)
        assert response.status == 200
        audit = _call(server, "GET", "/v1/audit?category=budget", headers=OPERATOR)
        assert audit.status == 200
        assert [event["type"] for event in audit.body["events"]] == ["budget.reset"]


class TestBudgetReportEndpoint:
    URL = "/v1/budget/report"

    def test_requires_the_operator_key(self, server: ApiServer) -> None:
        response = _call(server, "GET", self.URL, headers=AUTH)
        assert response.status == 401

    def test_report_separates_provider_and_estimated_usage(
        self, server: ApiServer, container: Container
    ) -> None:
        assert container.budget_ledger is not None
        ledger = container.budget_ledger
        ledger.reserve("req_report_provider", tokens=20, cost_usd="0.02")
        ledger.commit(
            "req_report_provider",
            actual_tokens=20,
            actual_cost_usd="0.02",
            usage_source="provider",
        )
        ledger.reserve("req_report_estimated", tokens=10, cost_usd="0.01")
        ledger.commit(
            "req_report_estimated",
            actual_tokens=10,
            estimated_cost_usd="0.01",
            usage_source="estimated",
        )
        response = _call(server, "GET", self.URL, headers=OPERATOR)
        assert response.status == 200
        body = response.body
        assert body["usage_sources"] == {"provider": 1, "estimated": 1, "unknown": 0}
        # Both calls are spend: 0.02 provider-reported plus 0.01 estimated.
        assert body["global"]["snapshot"]["used_cost_decimal"] == "0.03000000"
        assert body["global"]["snapshot"]["reported_actual_cost_usd"] == 0.02
        assert body["global"]["snapshot"]["estimated_cost_usd"] == 0.03
        assert body["global"]["snapshot"]["estimated_usage_requests"] == 1
        assert "scopes" in body and "by_provider_model" in body and "warnings" in body


class TestBudgetScopeEndpoint:
    def _url(self, scope: str) -> str:
        return f"/v1/budget/scopes/{scope}"

    def test_requires_the_operator_key(self, server: ApiServer) -> None:
        response = _call(
            server,
            "PUT",
            self._url("agent:a1"),
            body={"reason": "cap", "max_total_tokens": 10},
            headers=AUTH,
        )
        assert response.status == 401

    def test_reason_is_required(self, server: ApiServer) -> None:
        response = _call(
            server,
            "PUT",
            self._url("agent:a1"),
            body={"max_total_tokens": 10},
            headers=OPERATOR,
        )
        assert response.status == 400
        assert response.body["error"]["details"]["field"] == "reason"

    def test_invalid_limits_are_rejected_with_a_validation_error(self, server: ApiServer) -> None:
        for bad in ({"max_total_tokens": -1}, {"max_cost_usd": "nan"}, {"max_input_tokens": True}):
            response = _call(
                server,
                "PUT",
                self._url("agent:a1"),
                body={"reason": "cap", **bad},
                headers=OPERATOR,
            )
            assert response.status == 400, bad

    def test_limit_is_stored_audited_and_enforced_on_the_next_reservation(
        self, server: ApiServer, container: Container
    ) -> None:
        assert container.budget_ledger is not None
        response = _call(
            server,
            "PUT",
            self._url("agent:cap-1"),
            body={"reason": "daily cap", "max_total_tokens": 5, "max_cost_usd": "0.25"},
            headers=OPERATOR,
        )
        assert response.status == 200
        assert response.body["limit"]["max_total_tokens"] == 5
        assert response.body["limit"]["max_cost_usd"] == "0.25000000"

        audit = [e for e in container.budget_ledger.audit_log() if e["action"] == "limit_set"]
        assert audit and audit[0]["reason"] == "daily cap"

        from agent_core.errors import BudgetExceededError

        with __import__("pytest").raises(BudgetExceededError) as refused:
            container.budget_ledger.reserve("req_cap_1", tokens=6, scopes=["agent:cap-1"])
        assert refused.value.details["scope_key"] == "agent:cap-1"


class TestMissionReviewValidation:
    def test_missing_reviewer_capability_is_a_validation_error(self, server: ApiServer) -> None:
        response = _call(
            server,
            "POST",
            "/v1/missions",
            body={
                "steps": [{"step_id": "a", "required_capability": "deploy", "idempotent": True}],
                "decision_policy": {"min_specialists": 1},
                "review_policy": {
                    "review_tool": "review.emit",
                    "reviewer_capability": "missing-reviewer",
                },
            },
            headers=OPERATOR,
        )

        assert response.status == 400, response.body
        assert response.body["error"]["code"] == "validation_error"
        assert response.body["error"]["details"]["field"] == "review_policy.reviewer_capability"
