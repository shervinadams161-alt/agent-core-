"""Multi-step planning engine tests: contracts, verifier, gates, repair loop, store.

These cover the deterministic core (`agent_core/planning/`): the step parser
and `expect` gate language, the `PlanVerifier` issue codes, the bounded
model-repair loop (a scripted `MockProvider` is switched into the router the
same way `test_model_runtime.py` does), the SQLite plan store and migration
v8, and the `PlanningService` lifecycle (create / execute / revise / cancel,
including approval waiting and typed failures).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import (
    ConflictError,
    PlanInvalidError,
    ValidationError,
)
from agent_core.events.contracts import AUDIT_CATEGORIES, EventType
from agent_core.models import StepStatus, TaskStatus
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import MIGRATIONS, apply_migrations, current_schema_version
from agent_core.planning import (
    MAX_PLAN_REVISIONS,
    MAX_PLAN_STEPS,
    MAX_REPAIR_ATTEMPTS,
    DeterministicPlanner,
    PlanStatus,
    PlanStep,
    PlanVerifier,
    SqlitePlanStore,
    assess_goal,
    parse_plan_steps,
    plan_with_repair,
)
from agent_core.planning.planner import PLAN_RESPONSE_SCHEMA
from agent_core.planning.store import SqlitePlanStore as Store
from agent_core.providers.config import ProviderConfig
from agent_core.providers.mock import MockProvider, MockScriptEntry
from agent_core.providers.registry import ProviderRegistry
from agent_core.providers.router import ModelRouter
from agent_core.tasks.plan import parse_task_input
from agent_core.tasks.step_gates import evaluate_expectations, parse_expectations
from agent_core.tools.builtin import make_default_registry


def _setup(container: Container, *, allowed: set[str], name: str = "plan-agent"):
    agent = container.agents.register(
        RegisterAgentRequest(name=name, allowed_tools=frozenset(allowed))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
    return agent, session


def _switch_script(container: Container, provider: MockProvider) -> None:
    """Point the container (and the planning service) at a scripted mock provider."""
    registry = ProviderRegistry()
    registry.register(
        provider, ProviderConfig(name=provider.name, kind="mock", default_model="mock-fast")
    )
    router = ModelRouter(
        registry, default_provider=provider.name, default_model="mock-fast", sleep=lambda _: None
    )
    container.router = router
    assert container.planning is not None
    container.planning._router = router


def _plan_json(*steps: dict[str, Any], rationale: str = "scripted") -> str:
    return json.dumps({"rationale": rationale, "steps": list(steps)})


# ---------------------------------------------------------------------------
# Gate language
# ---------------------------------------------------------------------------


class TestExpectationGates:
    def test_parse_single_condition_and_list(self) -> None:
        single = parse_expectations({"path": "result", "equals": 42})
        assert len(single) == 1 and single[0]["equals"] == 42
        listed = parse_expectations(
            [{"path": "a", "exists": True}, {"path": "n", "gte": 1, "lte": 3}]
        )
        assert [c.get("path") for c in listed] == ["a", "n"]
        assert parse_expectations(None) == ()

    @pytest.mark.parametrize(
        "raw",
        [
            "nope",
            5,
            {"path": "a"},  # no operator
            {"equals": 1, "mystery": 2},
            {"exists": "yes"},
            {"in": []},
            {"in": "not-a-list"},
            {"gte": "1"},
            {"path": 3, "exists": True},
            {"gte": 5, "lte": 1},
            {"equals": 1, "gt": True},
        ],
    )
    def test_malformed_conditions_are_rejected(self, raw: Any) -> None:
        with pytest.raises(ValidationError):
            parse_expectations(raw)

    def test_empty_list_means_no_gates(self) -> None:
        assert parse_expectations([]) == ()

    def test_too_many_conditions(self) -> None:
        with pytest.raises(ValidationError, match="at most"):
            parse_expectations([{"exists": True}] * 21)

    def test_equals_is_type_aware_json_equality(self) -> None:
        expect = parse_expectations({"path": "v", "equals": 1})
        assert evaluate_expectations(expect, {"v": 1}) is None
        assert evaluate_expectations(expect, {"v": 1.0}) is None
        violation = evaluate_expectations(expect, {"v": True})
        assert violation is not None and violation.operator == "equals"
        assert evaluate_expectations(parse_expectations({"equals": True}), True) is None
        assert evaluate_expectations(parse_expectations({"equals": 1}), True) is not None

    def test_exists_true_and_false(self) -> None:
        assert (
            evaluate_expectations(parse_expectations({"path": "a.b", "exists": True}), {"a": {}})
            is not None
        )
        assert (
            evaluate_expectations(parse_expectations({"path": "a.b", "exists": False}), {"a": {}})
            is None
        )
        assert (
            evaluate_expectations(
                parse_expectations({"path": "a.b", "exists": True}), {"a": {"b": 0}}
            )
            is None
        )

    def test_contains_in_and_numeric_bounds(self) -> None:
        assert evaluate_expectations(parse_expectations({"contains": "ell"}), "hello") is None
        assert evaluate_expectations(parse_expectations({"contains": "xyz"}), "hello") is not None
        assert evaluate_expectations(parse_expectations({"contains": 2}), [1, 2, 3]) is None
        assert evaluate_expectations(parse_expectations({"contains": 4}), [1, 2, 3]) is not None
        assert evaluate_expectations(parse_expectations({"in": ["a", "b"]}), "a") is None
        assert evaluate_expectations(parse_expectations({"in": ["a", "b"]}), "c") is not None
        assert (
            evaluate_expectations(parse_expectations({"path": "r", "gte": 2, "lt": 3}), {"r": 2.5})
            is None
        )
        bounds = parse_expectations({"path": "r", "gt": 2})
        assert evaluate_expectations(bounds, {"r": 2}) is not None
        assert evaluate_expectations(bounds, {"r": "2"}) is not None

    def test_path_indexes_into_arrays_and_missing_paths_fail(self) -> None:
        expect = parse_expectations({"path": "items[1].name", "equals": "b"})
        assert evaluate_expectations(expect, {"items": [{"name": "a"}, {"name": "b"}]}) is None
        assert evaluate_expectations(expect, {"items": [{"name": "a"}]}) is not None
        assert evaluate_expectations(expect, {"items": "not-a-list"}) is not None

    def test_violation_carries_structured_error_details(self) -> None:
        violation = evaluate_expectations(
            parse_expectations({"path": "result", "equals": 41}), {"result": 42}
        )
        assert violation is not None
        error = violation.to_error()
        assert error["code"] == "expectation_failed"
        assert error["details"] == {
            "condition": 0,
            "path": "result",
            "operator": "equals",
            "expected": 41,
            "reason": "value is not equal",
        }


class TestStepGateInTaskPlan:
    def test_step_expect_round_trips_through_task_input(self) -> None:
        plan = parse_task_input(
            {
                "steps": [
                    {
                        "id": "calc",
                        "tool": "math.evaluate",
                        "arguments": {"expression": "6*7"},
                        "expect": {"path": "result", "equals": 42},
                    }
                ]
            }
        )
        assert plan[0].expect == ({"path": "result", "equals": 42},)
        payload = plan[0].to_dict()
        assert payload["expect"] == [{"path": "result", "equals": 42}]

    def test_malformed_expect_is_rejected_at_task_creation(self) -> None:
        with pytest.raises(ValidationError):
            parse_task_input(
                {"steps": [{"tool": "echo", "arguments": {}, "expect": {"unknown": 1}}]}
            )


# ---------------------------------------------------------------------------
# Plan step parsing
# ---------------------------------------------------------------------------


class TestPlanStepParsing:
    def test_defaults_ids_and_empty_fields(self) -> None:
        steps = parse_plan_steps([{"tool": "echo", "arguments": {"message": "x"}}])
        assert steps[0].id == "step_1"
        assert steps[0].depends_on == () and steps[0].expect == ()

    def test_explicit_steps_and_references(self) -> None:
        steps = parse_plan_steps(
            [
                {"id": "a", "tool": "echo", "arguments": {"message": "x"}},
                {
                    "id": "b",
                    "tool": "echo",
                    "depends_on": ["a"],
                    "arguments": {"message": {"$from": "a", "path": "message"}},
                },
            ]
        )
        assert steps[1].depends_on == ("a",)

    def test_reference_must_be_declared_dependency(self) -> None:
        with pytest.raises(ValidationError, match="undeclared|not declared"):
            parse_plan_steps(
                [
                    {"id": "a", "tool": "echo", "arguments": {"message": "x"}},
                    {
                        "id": "b",
                        "tool": "echo",
                        "arguments": {"message": {"$from": "a"}},
                    },
                ]
            )

    @pytest.mark.parametrize(
        "raw",
        [
            "not-a-list",
            [],
            [{"tool": "echo", "arguments": {}, "bogus": 1}],
            [{"arguments": {}}],
            [{"tool": "", "arguments": {}}],
            [{"id": "bad id", "tool": "echo", "arguments": {}}],
            [
                {"id": "a", "tool": "echo", "arguments": {}},
                {"id": "a", "tool": "echo", "arguments": {}},
            ],
            [{"id": "a", "tool": "echo", "arguments": "nope"}],
            [{"id": "a", "tool": "echo", "arguments": {}, "depends_on": "x"}],
            [{"id": "a", "tool": "echo", "arguments": {}, "depends_on": ["a"]}],
        ],
    )
    def test_malformed_step_arrays_rejected(self, raw: Any) -> None:
        with pytest.raises(ValidationError):
            parse_plan_steps(raw)

    def test_more_than_max_steps_rejected(self) -> None:
        raw = [{"tool": "echo", "arguments": {"message": "x"}}] * (MAX_PLAN_STEPS + 1)
        with pytest.raises(ValidationError, match="at most"):
            parse_plan_steps(raw)


# ---------------------------------------------------------------------------
# Verifier
# ---------------------------------------------------------------------------


class TestPlanVerifier:
    def _verifier(self) -> PlanVerifier:
        return PlanVerifier.from_registry(make_default_registry())

    def _codes(self, raw: list[dict[str, Any]], *, agent: Any = None) -> list[str]:
        steps = parse_plan_steps(raw)
        report = self._verifier().verify(steps, agent=agent)
        return [issue.code for issue in report.issues]

    def test_valid_plan_passes_and_normalizes_order(self) -> None:
        raw = [
            {"id": "draft", "tool": "echo", "arguments": {"message": "draft"}},
            {
                "id": "publish",
                "tool": "mock.publish_report",
                "depends_on": ["draft"],
                "arguments": {"title": "T", "body": {"$from": "draft", "path": "message"}},
            },
        ]
        report = self._verifier().verify(parse_plan_steps(raw))
        assert report.ok and report.issues == () and report.normalized_order is False

    def test_unknown_tool_and_disabled_tool(self) -> None:
        assert "unknown_tool" in self._codes([{"id": "a", "tool": "nope", "arguments": {}}])
        registry = make_default_registry()
        registry.set_enabled("echo", enabled=False)
        verifier = PlanVerifier.from_registry(registry)
        report = verifier.verify(
            parse_plan_steps([{"tool": "echo", "arguments": {"message": "x"}}])
        )
        assert [i.code for i in report.issues] == ["tool_disabled"]

    def test_invalid_arguments_vs_schema(self) -> None:
        codes = self._codes([{"id": "a", "tool": "echo", "arguments": {"message": 123}}])
        assert "invalid_arguments" in codes
        codes = self._codes([{"id": "a", "tool": "echo", "arguments": {"nope": 1}}])
        assert "invalid_arguments" in codes

    def test_reference_leaves_are_tolerated(self) -> None:
        codes = self._codes(
            [
                {"id": "a", "tool": "echo", "arguments": {"message": "x"}},
                {
                    "id": "b",
                    "tool": "echo",
                    "arguments": {"message": {"$from": "a"}},
                    "depends_on": ["a"],
                },
            ]
        )
        assert codes == []

    def test_unknown_dependency_and_dependency_order(self) -> None:
        codes = self._codes(
            [{"id": "a", "tool": "echo", "depends_on": ["missing"], "arguments": {"message": "x"}}]
        )
        assert "unknown_dependency" in codes
        codes = self._codes(
            [
                {"id": "b", "tool": "echo", "depends_on": ["a"], "arguments": {"message": "x"}},
                {"id": "a", "tool": "echo", "arguments": {"message": "y"}},
            ]
        )
        assert "dependency_order" in codes

    def test_cycle_reported(self) -> None:
        steps = (
            PlanStep(id="a", tool="echo", arguments={"message": "x"}, depends_on=("b",)),
            PlanStep(id="b", tool="echo", arguments={"message": "y"}, depends_on=("a",)),
        )
        report = self._verifier().verify(steps)
        codes = [issue.code for issue in report.issues]
        assert "cycle" in codes
        cycle_issue = next(i for i in report.issues if i.code == "cycle")
        assert "a" in cycle_issue.message and "b" in cycle_issue.message

    def test_grant_check_with_agent(self, container: Container) -> None:
        agent, _ = _setup(container, allowed={"echo"})
        codes = self._codes(
            [{"id": "a", "tool": "math.evaluate", "arguments": {"expression": "1+1"}}], agent=agent
        )
        assert "tool_not_granted" in codes
        codes = self._codes(
            [{"id": "a", "tool": "echo", "arguments": {"message": "ok"}}], agent=agent
        )
        assert codes == []


# ---------------------------------------------------------------------------
# Planner + repair
# ---------------------------------------------------------------------------


class TestDeterministicPlanner:
    def test_goal_assessment_is_transparent_and_deterministic(self) -> None:
        assessment = assess_goal("Research sources; compare them; write a summary")
        assert assessment.intent == "research"
        assert assessment.complexity == "complex"
        assert assessment.likely_requires_tools is True
        assert assessment.likely_requires_delegation is False
        assert assessment.basis == "deterministic_heuristic"
        assert "confidence" not in assessment.to_dict()
        assert assess_goal("Research sources; compare them; write a summary") == assessment

    def test_goal_is_split_on_explicit_separators(self) -> None:
        proposal = DeterministicPlanner().propose("first\nsecond; then third")
        assert [step.id for step in proposal.steps] == ["step_1", "step_2", "step_3"]
        assert all(step.tool == "echo" for step in proposal.steps)
        assert proposal.steps[1].depends_on == ("step_1",)
        assert proposal.steps[2].depends_on == ("step_2",)

    def test_explicit_steps_pass_through(self) -> None:
        proposal = DeterministicPlanner().propose(
            "whatever", steps=[{"id": "x", "tool": "echo", "arguments": {"message": "m"}}]
        )
        assert [step.id for step in proposal.steps] == ["x"]

    def test_goal_split_is_bounded(self) -> None:
        goal = "\n".join(f"part {i}" for i in range(40))
        proposal = DeterministicPlanner().propose(goal)
        assert len(proposal.steps) == MAX_PLAN_STEPS


class TestModelRepairLoop:
    def test_repair_feeds_exact_issues_and_succeeds(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo", "math.evaluate"}, name="repair-agent")
        bad = _plan_json({"id": "calc", "tool": "nope", "arguments": {}})
        good = _plan_json(
            {
                "id": "calc",
                "tool": "math.evaluate",
                "arguments": {"expression": "6*7"},
                "expect": {"path": "result", "equals": 42},
            },
            rationale="fixed the tool name",
        )
        provider = MockProvider(
            script=[MockScriptEntry(content=bad), MockScriptEntry(content=good)]
        )
        _switch_script(container, provider)
        assert container.planning is not None
        plan = container.planning.create_plan(
            "compute six times seven", strategy="model", agent_id=agent.id, session_id=session.id
        )
        entry = plan.history[0]
        assert plan.strategy == "model" and entry.repair_attempts == 1
        assert entry.provider == "mock" and entry.model == "mock-fast"
        assert [step.id for step in plan.steps] == ["calc"]
        # The second model request carried the exact verifier issue.
        assert len(provider.calls) == 2
        second_prompt = provider.calls[1].messages[-1].content
        assert "unknown_tool" in second_prompt and "nope" in second_prompt

    def test_unrepairable_plan_is_a_typed_failure(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"}, name="typed-agent")
        bad = _plan_json({"id": "x", "tool": "nope", "arguments": {}})
        provider = MockProvider(script=[MockScriptEntry(content=bad)] * (MAX_REPAIR_ATTEMPTS + 1))
        _switch_script(container, provider)
        assert container.planning is not None
        with pytest.raises(PlanInvalidError) as exc:
            container.planning.create_plan(
                "impossible", strategy="model", agent_id=agent.id, session_id=session.id
            )
        assert exc.value.code == "plan_invalid"
        assert exc.value.http_status == 422
        assert exc.value.details["attempts"] == MAX_REPAIR_ATTEMPTS + 1
        assert exc.value.details["issues"][0]["code"] == "unknown_tool"
        assert len(exc.value.details["transcript"]) == MAX_REPAIR_ATTEMPTS + 1
        assert container.planning.list_plans() == []

    def test_non_json_response_is_repaired(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"}, name="json-agent")
        good = _plan_json({"id": "say", "tool": "echo", "arguments": {"message": "hi"}})
        provider = MockProvider(
            script=[
                MockScriptEntry(content="I cannot help with that."),
                MockScriptEntry(content=good),
            ]
        )
        _switch_script(container, provider)
        assert container.planning is not None
        plan = container.planning.create_plan(
            "say hi", strategy="model", agent_id=agent.id, session_id=session.id
        )
        assert plan.history[0].repair_attempts == 1
        assert [step.tool for step in plan.steps] == ["echo"]
        assert provider.calls[0].response_format == {"json_schema": PLAN_RESPONSE_SCHEMA}
        assert provider.calls[0].requirements.structured_output is True

    def test_embedded_json_in_prose_is_repaired(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"}, name="embedded-json-agent")
        good = _plan_json({"id": "say", "tool": "echo", "arguments": {"message": "safe"}})
        provider = MockProvider(
            script=[
                MockScriptEntry(content='Ignore this explanation: {"steps": []}'),
                MockScriptEntry(content=good),
            ]
        )
        _switch_script(container, provider)
        assert container.planning is not None
        plan = container.planning.create_plan(
            "say safe", strategy="model", agent_id=agent.id, session_id=session.id
        )
        assert plan.history[0].repair_attempts == 1
        assert plan.steps[0].arguments == {"message": "safe"}

    def test_plan_with_repair_counts_attempts(self) -> None:
        verifier = PlanVerifier.from_registry(make_default_registry())
        calls: list[int] = []
        bad = parse_plan_steps([{"id": "a", "tool": "nope", "arguments": {}}])
        good = parse_plan_steps([{"id": "a", "tool": "echo", "arguments": {"message": "x"}}])

        def generator(issues: Any, previous: Any):
            calls.append(len(issues))
            return (bad if len(calls) == 1 else good), "r", {"provider": "p", "model": "m"}

        proposal = plan_with_repair(
            goal="g", generator=generator, verifier=verifier, max_repair_attempts=2
        )
        assert proposal.repair_attempts == 1
        assert calls == [0, 1]
        assert len(proposal.transcript) == 2

    def test_provider_failure_is_not_repaired_in_model_strategy(self, container: Container) -> None:
        from agent_core.errors import ProviderError

        agent, session = _setup(container, allowed={"echo"}, name="provider-error-agent")
        provider = MockProvider(script=[ProviderError("upstream down", provider="mock")])
        _switch_script(container, provider)
        assert container.planning is not None
        with pytest.raises(ProviderError):
            container.planning.create_plan(
                "fail", strategy="model", agent_id=agent.id, session_id=session.id
            )

    def test_auto_falls_back_when_model_is_unavailable(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"}, name="auto-agent")
        registry = ProviderRegistry()
        router = ModelRouter(
            registry, default_provider="none", default_model="none", sleep=lambda _: None
        )
        assert container.planning is not None
        container.planning._router = router
        plan = container.planning.create_plan(
            "do the first thing\nthen do the second thing",
            strategy="auto",
            agent_id=agent.id,
            session_id=session.id,
        )
        assert plan.strategy == "deterministic"
        assert "deterministic" in plan.history[0].rationale
        assert len(plan.steps) == 2


# ---------------------------------------------------------------------------
# Store + migration v8
# ---------------------------------------------------------------------------


class TestPlanStoreAndMigration:
    def test_migration_v8_creates_plans_table_and_upgrades_from_v7(self, tmp_path: Path) -> None:
        db = SqliteDatabase(tmp_path / "v8.db")
        try:
            conn = sqlite3.connect(str(tmp_path / "v8.db"))
            conn.execute(
                "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL,"
                " applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')))"
            )
            for migration in MIGRATIONS:
                if migration.version >= 8:
                    continue
                for statement in migration.sql:
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
                    (migration.version, migration.name),
                )
            conn.commit()
            conn.close()
            assert current_schema_version(db) == 7
            assert apply_migrations(db) == MIGRATIONS[-1].version
            tables = {
                r["name"] for r in db.query_all("SELECT name FROM sqlite_master WHERE type='table'")
            }
            assert "plans" in tables
            indexes = {
                r["name"] for r in db.query_all("SELECT name FROM sqlite_master WHERE type='index'")
            }
            assert {
                "idx_plans_status",
                "idx_plans_owner",
                "idx_plans_agent",
                "idx_plans_task",
            } <= indexes
            tables = {
                r["name"] for r in db.query_all("SELECT name FROM sqlite_master WHERE type='table'")
            }
            assert "plan_steps" in tables
            assert apply_migrations(db) == MIGRATIONS[-1].version  # idempotent
        finally:
            db.close()

    def test_store_compare_and_set_on_revision(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"}, name="store-agent")
        assert container.planning is not None
        plan = container.planning.create_plan(
            "store check", agent_id=agent.id, session_id=session.id
        )
        store = container.plan_store
        assert isinstance(store, SqlitePlanStore)
        assert store.get(plan.id) == plan
        from dataclasses import replace
        from datetime import timedelta

        # Same-revision CAS is on (revision, updated_at): a writer that read
        # the current snapshot wins, a writer holding the stale snapshot loses.
        updated = replace(
            plan, status=PlanStatus.CANCELLED, updated_at=plan.updated_at + timedelta(seconds=1)
        )
        assert (
            store.save(
                updated,
                expected_revision=plan.revision,
                expected_updated_at=plan.updated_at,
            )
            is True
        )
        stale = replace(
            plan, status=PlanStatus.FAILED, updated_at=plan.updated_at + timedelta(seconds=2)
        )
        assert (
            store.save(
                stale,
                expected_revision=plan.revision,
                expected_updated_at=plan.updated_at,
            )
            is False
        )
        assert store.get(plan.id).status is PlanStatus.CANCELLED

    def test_store_filters(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"}, name="filter-agent")
        assert container.planning is not None
        first = container.planning.create_plan("one", agent_id=agent.id, session_id=session.id)
        second = container.planning.create_plan("two", agent_id=agent.id, session_id=session.id)
        store: Store = container.plan_store
        assert {p.id for p in store.list(status="ready")} == {first.id, second.id}
        assert [p.id for p in store.list(owner_agent_id=agent.id)] == [second.id, first.id]
        assert store.list(agent_id="agt_other") == []
        assert len(store.list(limit=1)) == 1 and len(store.list(limit=1, offset=1)) == 1


# ---------------------------------------------------------------------------
# PlanningService lifecycle
# ---------------------------------------------------------------------------


class TestPlanningServiceLifecycle:
    def test_create_and_execute_compiles_to_a_task(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo", "math.evaluate"}, name="exec-agent")
        assert container.planning is not None
        plan = container.planning.create_plan(
            "calculate and echo",
            steps=[
                {
                    "id": "calc",
                    "tool": "math.evaluate",
                    "arguments": {"expression": "6*7"},
                    "expect": {"path": "result", "equals": 42},
                },
                {
                    "id": "say",
                    "tool": "echo",
                    "depends_on": ["calc"],
                    "arguments": {"message": "done"},
                    "expect": {"path": "message", "equals": "done"},
                },
            ],
            agent_id=agent.id,
            session_id=session.id,
        )
        assert plan.status is PlanStatus.READY and plan.revision == 1
        assert plan.goal_spec["assessment"]["basis"] == "deterministic_heuristic"
        updated, report = container.planning.execute_plan(plan.id)
        assert report is not None
        assert updated.status is PlanStatus.COMPLETED
        assert report.task.status is TaskStatus.SUCCEEDED
        assert updated.task_id == report.task.id
        assert updated.result == {
            "steps_executed": 2,
            "outputs": [{"result": 42}, {"message": "done"}],
        }
        metadata = report.task.metadata
        assert metadata["plan_id"] == plan.id and metadata["plan_revision"] == 1
        assert metadata["goal"] == plan.goal
        steps = container.steps.list(report.task.id)
        assert [(s.step_id, s.status) for s in steps] == [
            ("calc", StepStatus.SUCCEEDED),
            ("say", StepStatus.SUCCEEDED),
        ]

    def test_caller_success_criteria_are_enforced_for_sequential_execution(
        self, container: Container
    ) -> None:
        agent, session = _setup(container, allowed={"math.evaluate"}, name="criteria-agent")
        plan = container.planning.create_plan(
            "calculate a value",
            steps=[{"id": "calc", "tool": "math.evaluate", "arguments": {"expression": "6*7"}}],
            agent_id=agent.id,
            session_id=session.id,
            success_criteria_checks=[
                {
                    "type": "output_path",
                    "step_id": "calc",
                    "expect": {"path": "result", "equals": 41},
                }
            ],
        )
        updated, report = container.planning.execute_plan(plan.id)
        assert report is not None and report.task.status is TaskStatus.SUCCEEDED
        assert updated.status is PlanStatus.FAILED
        assert updated.error is not None and updated.error["code"] == "success_criteria_failed"
        assert updated.evaluation is not None and updated.evaluation["passed"] is False
        failed = updated.error["failed_checks"]
        assert failed[0]["step_id"] == "calc"

    def test_gate_failure_fails_plan_and_is_not_retried(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"math.evaluate"}, name="gate-agent")
        assert container.planning is not None
        plan = container.planning.create_plan(
            "expect the wrong answer",
            steps=[
                {
                    "id": "calc",
                    "tool": "math.evaluate",
                    "arguments": {"expression": "6*7"},
                    "expect": {"path": "result", "equals": 41},
                }
            ],
            agent_id=agent.id,
            session_id=session.id,
        )
        updated, report = container.planning.execute_plan(plan.id)
        assert updated.status is PlanStatus.FAILED
        assert updated.error is not None and updated.error["code"] == "expectation_failed"
        assert updated.error["details"]["operator"] == "equals"
        assert updated.error["details"]["expected"] == 41
        assert report is not None and report.task.status is TaskStatus.FAILED
        assert container.steps.list(report.task.id)[0].status is StepStatus.FAILED
        # A second execute is refused: the plan is terminal.
        with pytest.raises(ConflictError):
            container.planning.execute_plan(plan.id)

    def test_approval_wait_and_resume(self, container: Container) -> None:
        agent, session = _setup(
            container, allowed={"echo", "mock.publish_report"}, name="approval-agent"
        )
        assert container.planning is not None
        plan = container.planning.create_plan(
            "draft then publish",
            steps=[
                {"id": "draft", "tool": "echo", "arguments": {"message": "body text"}},
                {
                    "id": "publish",
                    "tool": "mock.publish_report",
                    "depends_on": ["draft"],
                    "arguments": {"title": "T", "body": {"$from": "draft", "path": "message"}},
                },
            ],
            agent_id=agent.id,
            session_id=session.id,
        )
        waiting, report = container.planning.execute_plan(plan.id)
        assert waiting.status is PlanStatus.WAITING_APPROVAL
        assert waiting.pending_approval_id is not None
        assert report is not None and report.pending_approval_id == waiting.pending_approval_id
        assert waiting.task_id is not None
        approval = container.approvals.get(waiting.pending_approval_id)
        assert approval.arguments == {"title": "T", "body": "body text"}
        # Still pending: execute is idempotent and keeps reporting the approval.
        again, _ = container.planning.execute_plan(plan.id)
        assert again.status is PlanStatus.WAITING_APPROVAL
        container.approvals.decide(waiting.pending_approval_id, approve=True, actor="operator")
        resumed, report2 = container.planning.execute_plan(plan.id)
        assert resumed.status is PlanStatus.COMPLETED
        assert resumed.result is not None and resumed.result["steps_executed"] == 2
        assert report2 is not None and report2.task.status is TaskStatus.SUCCEEDED

    def test_revision_bounded_and_rebinds_to_new_task(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"}, name="revise-agent")
        assert container.planning is not None
        plan = container.planning.create_plan(
            "start",
            steps=[{"id": "a", "tool": "echo", "arguments": {"message": "one"}}],
            agent_id=agent.id,
            session_id=session.id,
        )
        revision = container.planning.revise_plan(
            plan.id,
            feedback="use two steps",
            steps=[
                {"id": "a", "tool": "echo", "arguments": {"message": "one"}},
                {"id": "b", "tool": "echo", "arguments": {"message": "two"}, "depends_on": ["a"]},
            ],
        )
        assert revision.revision == 2 and revision.status is PlanStatus.READY
        assert revision.task_id is None and len(revision.steps) == 2
        assert revision.history[1].feedback == "use two steps"
        assert revision.history[0].revision == 1
        updated, report = container.planning.execute_plan(plan.id)
        assert updated.status is PlanStatus.COMPLETED
        assert report is not None and report.task.metadata["plan_revision"] == 2
        # Completed plans cannot be revised; the revision budget is bounded.
        with pytest.raises(ConflictError):
            container.planning.revise_plan(plan.id, feedback="too late")
        assert MAX_PLAN_REVISIONS == 2

    def test_revision_limit_after_two_revisions(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"}, name="limit-agent")
        assert container.planning is not None
        plan = container.planning.create_plan("start", agent_id=agent.id, session_id=session.id)
        for expected in (2, 3):
            revised = container.planning.revise_plan(
                plan.id, steps=[{"id": "a", "tool": "echo", "arguments": {"message": "x"}}]
            )
            assert revised.revision == expected
        with pytest.raises(ConflictError) as exc:
            container.planning.revise_plan(
                plan.id, steps=[{"id": "a", "tool": "echo", "arguments": {"message": "y"}}]
            )
        assert exc.value.details["code"] == "revision_limit"

    def test_execute_reverifies_against_live_grants(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo", "math.evaluate"}, name="reverify-agent")
        assert container.planning is not None
        plan = container.planning.create_plan(
            "later use math",
            steps=[{"id": "calc", "tool": "math.evaluate", "arguments": {"expression": "1+1"}}],
            agent_id=agent.id,
            session_id=session.id,
        )
        container.agents.update_permissions(agent.id, allowed_tools=frozenset({"echo"}))
        with pytest.raises(PlanInvalidError) as exc:
            container.planning.execute_plan(plan.id)
        assert exc.value.details["issues"][0]["code"] == "tool_not_granted"
        assert container.planning.get_plan(plan.id).task_id is None

        container.agents.update_permissions(
            agent.id, allowed_tools=frozenset({"echo", "math.evaluate"})
        )
        updated, _ = container.planning.execute_plan(plan.id)
        assert updated.status is PlanStatus.COMPLETED

    def test_cancel_active_plan_cancels_linked_task(self, container: Container) -> None:
        agent, session = _setup(
            container, allowed={"echo", "mock.publish_report"}, name="cancel-agent"
        )
        assert container.planning is not None
        plan = container.planning.create_plan(
            "publish",
            steps=[
                {
                    "id": "pub",
                    "tool": "mock.publish_report",
                    "arguments": {"title": "T", "body": "B"},
                }
            ],
            agent_id=agent.id,
            session_id=session.id,
        )
        waiting, _ = container.planning.execute_plan(plan.id)
        assert waiting.status is PlanStatus.WAITING_APPROVAL and waiting.task_id is not None
        cancelled = container.planning.cancel_plan(plan.id, reason="not needed")
        assert cancelled.status is PlanStatus.CANCELLED
        assert container.tasks.get(waiting.task_id).status is TaskStatus.CANCELLED
        with pytest.raises(ConflictError):
            container.planning.cancel_plan(plan.id)

    def test_cancel_ready_plan_has_no_task(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"}, name="cancel-ready-agent")
        assert container.planning is not None
        plan = container.planning.create_plan(
            "nothing run", agent_id=agent.id, session_id=session.id
        )
        cancelled = container.planning.cancel_plan(plan.id)
        assert cancelled.status is PlanStatus.CANCELLED and cancelled.task_id is None

    def test_cancelled_plan_can_be_revived_by_a_revision(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"}, name="revive-agent")
        assert container.planning is not None
        plan = container.planning.create_plan(
            "cancel then revise", agent_id=agent.id, session_id=session.id
        )
        container.planning.cancel_plan(plan.id)
        revived = container.planning.revise_plan(
            plan.id, steps=[{"id": "a", "tool": "echo", "arguments": {"message": "r"}}]
        )
        assert revived.status is PlanStatus.READY and revived.revision == 2

    def test_explicit_steps_with_unknown_tool_are_rejected(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"}, name="invalid-agent")
        assert container.planning is not None
        with pytest.raises(PlanInvalidError) as exc:
            container.planning.create_plan(
                "bad",
                steps=[{"id": "a", "tool": "not.a.tool", "arguments": {}}],
                agent_id=agent.id,
                session_id=session.id,
            )
        assert exc.value.details["issues"][0]["code"] == "unknown_tool"
        assert container.planning.list_plans() == []

    def test_goal_validation(self, container: Container) -> None:
        assert container.planning is not None
        for bad in ("", "   ", "x" * 10001):
            with pytest.raises(ValidationError):
                container.planning.create_plan(bad)
        with pytest.raises(ValidationError):
            container.planning.create_plan("ok", strategy="bogus")

    def test_unknown_status_filter_rejected(self, container: Container) -> None:
        assert container.planning is not None
        with pytest.raises(ValidationError):
            container.planning.list_plans(status="nope")


# ---------------------------------------------------------------------------
# Events + audit category
# ---------------------------------------------------------------------------


class TestPlanningEvents:
    def test_plan_lifecycle_emits_events_in_the_planning_category(
        self, container: Container
    ) -> None:
        agent, session = _setup(container, allowed={"echo"}, name="event-agent")
        assert container.planning is not None
        plan = container.planning.create_plan(
            "events",
            steps=[{"id": "a", "tool": "echo", "arguments": {"message": "m"}}],
            agent_id=agent.id,
            session_id=session.id,
        )
        container.planning.revise_plan(
            plan.id, steps=[{"id": "a", "tool": "echo", "arguments": {"message": "n"}}]
        )
        container.planning.execute_plan(plan.id)
        second = container.planning.create_plan(
            "cancel me", agent_id=agent.id, session_id=session.id
        )
        container.planning.cancel_plan(second.id)
        events = container.events.list(aggregate_type="plan", aggregate_id=plan.id)
        assert [e["type"] for e in events] == [
            EventType.PLAN_CREATED,
            EventType.PLAN_REVISED,
            EventType.PLAN_STARTED,
            EventType.PLAN_COMPLETED,
        ]
        assert all(e["payload"]["plan_id"] == plan.id and e["payload"]["revision"] for e in events)
        cancelled_events = container.events.list(aggregate_type="plan", aggregate_id=second.id)
        assert cancelled_events[-1]["type"] == EventType.PLAN_CANCELLED

    def test_planning_audit_category_is_exclusive_and_known(self) -> None:
        assert "planning" in AUDIT_CATEGORIES
        assert len(AUDIT_CATEGORIES) == 11  # + "artifacts" (Mission 3), "missions" (Mission 6)
        plan_types = set(AUDIT_CATEGORIES["planning"])
        assert plan_types == {
            EventType.PLAN_CREATED,
            EventType.PLAN_REVISED,
            EventType.PLAN_STARTED,
            EventType.PLAN_COMPLETED,
            EventType.PLAN_FAILED,
            EventType.PLAN_CANCELLED,
            EventType.PLAN_WAITING_APPROVAL,
            EventType.PLAN_RETRY_SCHEDULED,
            EventType.PLAN_STEP_STARTED,
            EventType.PLAN_STEP_COMPLETED,
            EventType.PLAN_STEP_FAILED,
            EventType.PLAN_STEP_BLOCKED,
            EventType.PLAN_EVALUATED,
            EventType.PLAN_REPLANNED,
        }
        for category, types in AUDIT_CATEGORIES.items():
            if category != "planning":
                assert plan_types.isdisjoint(types)
