"""Evidence and consensus decisions on every coordination entry point (Mission 1).

These tests run over the real container: real AgentService, TaskService,
SequentialRuntime, planning service, SQLite persistence and the HTTP router. The
only test doubles are deterministic tools that return structured SpecialistReports
(standing in for specialist models), and a budget ledger stub for the research
budget gate. No provider or network access is involved.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.router import Request
from agent_core.api.server import create_server
from agent_core.bootstrap import Container, build_container
from agent_core.errors import ValidationError
from agent_core.multi_agent import DelegatedStep
from agent_core.multi_agent.decision import DecisionPolicy
from agent_core.tools.base import ToolContext, ToolResult, ToolSpec

AUTH = {"authorization": "Bearer test-token", "x-operator-key": "test-operator-key"}
SOURCES_A = ["https://ex.test/a1", "https://ex.test/a2"]
SOURCES_B = ["https://ex.test/b1", "https://ex.test/b2"]


class ReportTool:
    """Returns the structured report it is given as its arguments."""

    spec = ToolSpec(
        name="report.emit",
        description="Return a structured specialist report given in the arguments.",
        input_schema={
            "type": "object",
            "properties": {"report": {"type": "object", "additionalProperties": True}},
            "required": ["report"],
            "additionalProperties": False,
        },
        tags=("mock", "safe"),
    )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        return ToolResult.success(dict(arguments["report"]))


class ResearchTool:
    """A research round: counts its executions and returns a corroborating report."""

    def __init__(self) -> None:
        self.calls = 0
        self.spec = ToolSpec(
            name="research.lookup",
            description="Look up a question; returns a report.",
            input_schema={
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "round": {"type": "integer"},
                },
                "required": ["question", "round"],
                "additionalProperties": False,
            },
            tags=("mock", "safe"),
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        self.calls += 1
        return ToolResult.success(
            _report("X", ["https://ex.test/r1", "https://ex.test/r2"], claim="market")
        )


class TextTool:
    """Plain text output: it has no structured report, so it must never count as evidence."""

    spec = ToolSpec(
        name="text.emit",
        description="Return plain text.",
        input_schema={
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"],
            "additionalProperties": False,
        },
        tags=("mock", "safe"),
    )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        return ToolResult.success({"message": str(arguments["message"])})


def _report(
    conclusion: str | None,
    sources: list[str],
    *,
    claim: str = "market",
    stance: str = "agree",
) -> dict[str, Any]:
    evidence = []
    if conclusion is not None:
        evidence.append(
            {
                "claim_key": claim,
                "value": conclusion,
                "kind": "fact",
                "sources": sources,
                "confidence": 1.0,
                "age_days": 1.0,
            }
        )
    return {"stance": stance, "conclusion": conclusion, "evidence": evidence, "rationale": "r"}


def _register(
    container: Container,
    name: str,
    *,
    tools: tuple[str, ...] = ("report.emit",),
    capabilities: tuple[str, ...] = (),
) -> str:
    agent = container.agents.register(
        RegisterAgentRequest(name=name, allowed_tools=frozenset(tools), capabilities=capabilities)
    )
    container.supervisor.registry.sync_from_agent_service(container.agents)
    return agent.id


def _step(step_id: str, report: dict[str, Any] | None, **extra: Any) -> dict[str, Any]:
    return {
        "step_id": step_id,
        "required_capability": "report.emit",
        "payload": {"tool": "report.emit", "arguments": {"report": report or {}}},
        "idempotent": False,
        **extra,
    }


def _call(
    server: Any, method: str, path: str, body: dict[str, Any] | None = None, **headers: str
) -> tuple[int, Any]:
    merged = {k.lower(): v for k, v in {**AUTH, **headers}.items()}
    request = Request(
        method=method,
        path=path,
        headers=merged,
        body=json.dumps(body).encode() if body is not None else b"",
    )
    response = server.handle(request)
    return response.status, response.body


def _policy(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"min_specialists": 2, "min_voters": 2, "min_sources_per_key": 2}
    base.update(overrides)
    return base


@pytest.fixture()
def tooled(container: Container) -> Container:
    container.registry.register(ReportTool())
    container.registry.register(TextTool())
    return container


# ------------------------------------------------------------- HTTP coordinate


class TestHttpCoordinateDecision:
    def test_configured_policy_produces_an_accepted_decision_with_correlation(
        self, tooled: Container
    ) -> None:
        ids = [_register(tooled, n) for n in ("pa", "pb")]
        server = create_server(tooled)
        try:
            status, body = _call(
                server,
                "POST",
                "/v1/supervisor/coordinate",
                {
                    "steps": [
                        _step("s1", _report("X", SOURCES_A)),
                        _step("s2", _report("X", SOURCES_B)),
                    ],
                    "decision_policy": _policy(),
                    "deadline_seconds": 30,
                },
                **{"x-trace-id": "trace-abc"},
            )
        finally:
            server.close()
        assert status == 200, body
        assert body["decision_status"] == "evaluated"
        assert body["consensus_validated"] is True
        assert body["decision_policy_source"] == "request"
        decision = body["decision"]
        assert decision["verdict"] == "accepted"
        assert decision["conclusion"] == "X"
        # Correlation: decision -> coordination (= mission) -> trace -> workers.
        assert decision["decision_id"] == f"dec_{body['coordination_id']}"
        assert body["mission_id"] == body["coordination_id"]
        assert decision["coordination_id"] == body["coordination_id"]
        assert decision["trace_id"] == "trace-abc"
        assert body["trace_id"] == "trace-abc"
        voters = [agent for cluster in decision["voter_clusters"] for agent in cluster]
        assert sorted(voters) == sorted(ids)
        assert decision["policy"]["version"] == 1
        assert decision["policy"]["min_specialists"] == 2

    def test_without_a_policy_no_consensus_is_claimed(self, tooled: Container) -> None:
        _register(tooled, "solo-a")
        server = create_server(tooled)
        try:
            status, body = _call(
                server,
                "POST",
                "/v1/supervisor/coordinate",
                {"steps": [_step("s1", _report("X", SOURCES_A))], "deadline_seconds": 30},
            )
        finally:
            server.close()
        assert status == 200, body
        assert body["succeeded"] is True  # existing behaviour is unchanged
        assert body["decision_status"] == "not_evaluated"
        assert body["consensus_validated"] is False
        assert body["decision_policy_source"] == "none"
        assert body["decision"] is None

    def test_conflicting_evidence_blocks_acceptance_and_stays_visible(
        self, tooled: Container
    ) -> None:
        _register(tooled, "ca")
        _register(tooled, "cb")
        server = create_server(tooled)
        try:
            status, body = _call(
                server,
                "POST",
                "/v1/supervisor/coordinate",
                {
                    "steps": [
                        _step("s1", _report("X", SOURCES_A)),
                        _step("s2", _report("Y", SOURCES_B)),
                    ],
                    "decision_policy": _policy(),
                    "deadline_seconds": 30,
                },
            )
        finally:
            server.close()
        assert status == 409
        assert body["succeeded"] is False
        decision = body["decision"]
        assert decision["accepted"] is False
        assert decision["verdict"] == "needs_research"
        assert decision["conclusion"] is None
        assert decision["conflicts"] == ["market"]

    def test_unsupported_claims_never_become_accepted_facts(self, tooled: Container) -> None:
        _register(tooled, "ua")
        _register(tooled, "ub")
        server = create_server(tooled)
        try:
            status, body = _call(
                server,
                "POST",
                "/v1/supervisor/coordinate",
                {
                    "steps": [
                        _step("s1", _report("X", [])),  # no sources at all
                        _step("s2", _report("X", [])),
                    ],
                    "decision_policy": _policy(),
                    "deadline_seconds": 30,
                },
            )
        finally:
            server.close()
        assert status == 409
        decision = body["decision"]
        assert decision["accepted"] is False
        assert decision["conclusion"] is None
        assert decision["verdict"] == "no_quorum"
        assert len(decision["unsupported"]) == 2  # visible, never voted
        assert {reason for _, reason in decision["abstentions"]} == {"unsupported"}

    def test_plain_text_output_is_visible_as_no_report_and_never_evidence(
        self, tooled: Container
    ) -> None:
        _register(tooled, "ta")
        _register(tooled, "tb", tools=("text.emit",))
        server = create_server(tooled)
        try:
            status, body = _call(
                server,
                "POST",
                "/v1/supervisor/coordinate",
                {
                    "steps": [
                        _step("s1", _report("X", SOURCES_A)),
                        {
                            "step_id": "s2",
                            "required_capability": "text.emit",
                            "payload": {"tool": "text.emit", "arguments": {"message": "X"}},
                            "idempotent": False,
                        },
                    ],
                    "decision_policy": _policy(),
                    "deadline_seconds": 30,
                },
            )
        finally:
            server.close()
        decision = body["decision"]
        assert decision["accepted"] is False
        assert decision["verdict"] == "no_quorum"
        assert any(reason == "no_report" for _, reason in decision["missing_specialists"])

    def test_missing_specialist_below_quorum_is_reported_not_accepted(
        self, tooled: Container
    ) -> None:
        _register(tooled, "ma")
        server = create_server(tooled)
        try:
            status, body = _call(
                server,
                "POST",
                "/v1/supervisor/coordinate",
                {
                    "steps": [_step("s1", _report("X", SOURCES_A))],
                    "decision_policy": _policy(),
                    "deadline_seconds": 30,
                },
            )
        finally:
            server.close()
        assert status == 409
        assert body["decision"]["accepted"] is False
        assert body["decision"]["reasons"] == ["1 of 2 required specialists responded"]

    @pytest.mark.parametrize(
        "policy",
        [
            {"min_specialists": 2, "unknown_knob": 1},
            {"threshold": "0.9"},
            {"threshold": True},
            {"threshold": 0.4},
            {"max_research_rounds": 99},
            {"min_specialists": 0},
            {"version": 2},
            {"research_capability": "research"},  # research without a research_tool
            {"required_keys": "market"},
        ],
    )
    def test_invalid_decision_policy_is_refused_with_a_validation_error(
        self, tooled: Container, policy: dict[str, Any]
    ) -> None:
        _register(tooled, "vp")
        server = create_server(tooled)
        try:
            status, body = _call(
                server,
                "POST",
                "/v1/supervisor/coordinate",
                {"steps": [_step("s1", _report("X", SOURCES_A))], "decision_policy": policy},
            )
        finally:
            server.close()
        assert status == 400, body
        assert body["error"]["code"] == "validation_error"

    def test_configured_default_policy_applies_when_enabled(
        self, tmp_path: Path, container: Container
    ) -> None:
        settings = container.settings.with_overrides(
            decision_enabled=True,
            decision_min_specialists=2,
            db_path=str(tmp_path / "configured.db"),
        )
        configured = build_container(settings, env={})
        try:
            configured.registry.register(ReportTool())
            _register(configured, "ka")
            _register(configured, "kb")
            server = create_server(configured)
            try:
                status, body = _call(
                    server,
                    "POST",
                    "/v1/supervisor/coordinate",
                    {
                        "steps": [
                            _step("s1", _report("X", SOURCES_A)),
                            _step("s2", _report("X", SOURCES_B)),
                        ],
                        "deadline_seconds": 30,
                    },
                )
            finally:
                server.close()
        finally:
            configured.close()
        assert status == 200, body
        assert body["decision_policy_source"] == "configured"
        assert body["decision"]["policy"]["min_specialists"] == 2
        assert body["decision"]["verdict"] == "accepted"


# ------------------------------------------------------------------ research


class _CountingLedger:
    """A budget ledger stub: admission succeeds for the first ``allow`` checks, then refuses."""

    def __init__(self, allow: int) -> None:
        self.allow = allow
        self.checks = 0

    def check_admission(self, scopes: Any) -> dict[str, Any] | None:
        self.checks += 1
        if self.checks <= self.allow:
            return None
        return {"scope_key": "coord:test", "dimension": "total_tokens"}


def _research_container(container: Container) -> tuple[Container, ResearchTool]:
    research = ResearchTool()
    container.registry.register(ReportTool())
    container.registry.register(research)
    _register(container, "r-a", tools=("report.emit",), capabilities=("report.emit",))
    _register(container, "r-b", tools=("report.emit",), capabilities=("report.emit",))
    _register(container, "researcher", tools=("research.lookup",), capabilities=("research",))
    return container, research


def _conflicting_steps() -> list[DelegatedStep]:
    return [
        DelegatedStep(
            step_id="s1",
            required_capability="report.emit",
            payload={"tool": "report.emit", "arguments": {"report": _report("X", SOURCES_A)}},
            idempotent=False,
        ),
        DelegatedStep(
            step_id="s2",
            required_capability="report.emit",
            payload={"tool": "report.emit", "arguments": {"report": _report("Y", SOURCES_B)}},
            idempotent=False,
        ),
    ]


def _research_policy(**overrides: Any) -> DecisionPolicy:
    base: dict[str, Any] = {
        "min_specialists": 2,
        "min_voters": 2,
        "min_sources_per_key": 2,
        "research_capability": "research",
        "research_tool": "research.lookup",
        "max_research_rounds": 1,
    }
    base.update(overrides)
    return DecisionPolicy(**base)


class TestResearchRounds:
    def _coordinate(self, container: Container, policy: DecisionPolicy, **kwargs: Any) -> Any:
        return container.supervisor.coordinate_runtime(
            _conflicting_steps(),
            agent_service=container.agents,
            session_service=container.sessions,
            task_service=container.tasks,
            runtime=container.runtime,
            deadline_seconds=30,
            decision_policy=policy,
            **kwargs,
        )

    def test_research_runs_through_the_runtime_and_cannot_resolve_a_conflict_by_count(
        self, container: Container
    ) -> None:
        container, research = _research_container(container)
        report = self._coordinate(
            container, _research_policy(), budget_ledger=_CountingLedger(allow=10_000)
        )
        assert research.calls == 1
        assert report.research_results and report.research_results[0].succeeded
        assert report.decision is not None
        assert report.decision.escalated is True  # unresolved after the round
        assert report.decision.accepted is False
        assert "market" in report.decision.conflicts

    def test_research_is_refused_when_the_budget_is_exhausted_before_it_runs(
        self, container: Container
    ) -> None:
        container, research = _research_container(container)
        # Admission checks: 1 = coordination start, 2-3 = the two specialists.
        # Check 4 is the research step, which finds the budget exhausted.
        report = self._coordinate(container, _research_policy(), budget_ledger=_CountingLedger(3))
        assert research.calls == 0  # no tool call was made for research
        assert report.research_results
        refused = report.research_results[0]
        assert refused.succeeded is False
        assert "budget exhausted" in (refused.error or "")
        assert report.decision is not None and report.decision.escalated is True

    def test_research_inherits_the_approval_requirement_and_fails_closed_without_a_gate(
        self, container: Container
    ) -> None:
        container, research = _research_container(container)
        report = self._coordinate(
            container, _research_policy(research_requires_approval=True, max_research_rounds=1)
        )
        assert research.calls == 0  # approval is required and no gate exists: nothing ran
        assert report.research_results
        assert all(r.error_code == "approval_gate_missing" for r in report.research_results)


# ------------------------------------------------------------------ DAG plans


def _plan_setup(container: Container) -> tuple[str, str]:
    primary = container.agents.register(
        RegisterAgentRequest(name="planner", allowed_tools=frozenset({"echo"}))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=primary.id).id)
    return primary.id, session.id


def _plan_steps(first: dict[str, Any], second: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": "s1",
            "tool": "report.emit",
            "arguments": {"report": first},
            "capability": "specialist",
        },
        {
            "id": "s2",
            "tool": "report.emit",
            "arguments": {"report": second},
            "capability": "specialist",
        },
    ]


def _plan_workers(container: Container) -> None:
    for name in ("sp-a", "sp-b"):
        _register(
            container,
            name,
            tools=("report.emit", "text.emit"),
            capabilities=("specialist",),
        )


class TestPlanDecision:
    def _create(self, container: Container, steps: list[dict[str, Any]], **kwargs: Any) -> Any:
        primary_id, session_id = _plan_setup(container)
        return container.planning.create_plan(
            "decide",
            steps=steps,
            agent_id=primary_id,
            session_id=session_id,
            execution_mode="dag",
            max_concurrent=2,
            **kwargs,
        )

    def test_dag_plan_completes_only_on_an_accepted_decision(self, tooled: Container) -> None:
        _plan_workers(tooled)
        plan = self._create(
            tooled,
            _plan_steps(_report("X", SOURCES_A), _report("X", SOURCES_B)),
            decision_policy=DecisionPolicy(min_specialists=2, min_voters=2),
        )
        updated, _ = tooled.planning.execute_plan(plan.id)
        assert updated.status.value == "completed"
        decision = updated.result["decision"]
        assert decision["verdict"] == "accepted"
        assert decision["decision_id"] == f"dec_{plan.id}_r{plan.revision}"
        assert decision["policy"]["version"] == 1

    def test_dag_plan_with_a_conflict_fails_with_decision_not_accepted(
        self, tooled: Container
    ) -> None:
        _plan_workers(tooled)
        plan = self._create(
            tooled,
            _plan_steps(_report("X", SOURCES_A), _report("Y", SOURCES_B)),
            decision_policy=DecisionPolicy(min_specialists=2, min_voters=2),
        )
        updated, _ = tooled.planning.execute_plan(plan.id)
        assert updated.status.value == "failed"
        assert updated.error["code"] == "decision_not_accepted"
        assert updated.result["decision"]["verdict"] == "needs_research"
        assert updated.result["decision"]["conflicts"] == ["market"]

    def test_plain_text_step_output_is_not_evidence_on_a_plan(self, tooled: Container) -> None:
        _plan_workers(tooled)
        steps = _plan_steps(_report("X", SOURCES_A), _report("X", SOURCES_B))
        steps[1] = {
            "id": "s2",
            "tool": "text.emit",
            "arguments": {"message": "X"},
            "capability": "specialist",
        }
        plan = self._create(
            tooled, steps, decision_policy=DecisionPolicy(min_specialists=2, min_voters=2)
        )
        updated, _ = tooled.planning.execute_plan(plan.id)
        assert updated.status.value == "failed"
        decision = updated.result["decision"]
        assert decision["accepted"] is False
        assert any(reason == "no_report" for _, reason in decision["missing_specialists"])

    def test_plan_without_a_policy_has_no_decision(self, tooled: Container) -> None:
        _plan_workers(tooled)
        plan = self._create(tooled, _plan_steps(_report("X", SOURCES_A), _report("X", SOURCES_B)))
        updated, _ = tooled.planning.execute_plan(plan.id)
        assert updated.status.value == "completed"
        assert "decision" not in (updated.result or {})

    def test_policy_without_delegated_steps_is_refused(self, tooled: Container) -> None:
        with pytest.raises(ValidationError):
            self._create(
                tooled,
                [{"id": "s1", "tool": "echo", "arguments": {"message": "hi"}}],
                decision_policy=DecisionPolicy(),
            )

    def test_research_is_refused_on_plans(self, tooled: Container) -> None:
        with pytest.raises(ValidationError):
            self._create(
                tooled,
                _plan_steps(_report("X", SOURCES_A), _report("X", SOURCES_B)),
                decision_policy=DecisionPolicy(
                    research_capability="research", research_tool="research.lookup"
                ),
            )

    def test_plan_decision_and_policy_are_read_back_after_a_container_restart(
        self, tmp_path: Path, container: Container
    ) -> None:
        settings = container.settings.with_overrides(db_path=str(tmp_path / "plans.db"))
        first = build_container(settings, env={})
        try:
            first.registry.register(ReportTool())
            first.registry.register(TextTool())
            _plan_workers(first)
            plan = self._create(
                first,
                _plan_steps(_report("X", SOURCES_A), _report("X", SOURCES_B)),
                decision_policy=DecisionPolicy(min_specialists=2, min_voters=2),
            )
            updated, _ = first.planning.execute_plan(plan.id)
            assert updated.status.value == "completed"
        finally:
            first.close()
        second = build_container(settings, env={})
        try:
            restored = second.planning.get_plan(plan.id)
            assert restored.result["decision"]["verdict"] == "accepted"
            assert restored.goal_spec["decision_policy"]["min_specialists"] == 2
        finally:
            second.close()
