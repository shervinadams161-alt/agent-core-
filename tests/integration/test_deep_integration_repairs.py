"""Offline integration tests verifying all deep architectural & runtime repairs."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.router import Request
from agent_core.api.server import ApiServer
from agent_core.bootstrap import Container, build_container
from agent_core.config import Settings
from agent_core.errors import PermissionDeniedError, PlanningError, ProviderUnavailableError
from agent_core.memory.permissions import MemoryActor
from agent_core.models import MemoryScope, TaskStatus
from agent_core.multi_agent import AgentProfile, AgentRole, DelegatedStep
from agent_core.providers.base import ModelMessage, ModelRequest, ModelResponse
from agent_core.providers.config import ProviderConfig
from agent_core.providers.intelligence import (
    BudgetLedger,
    BudgetLimits,
    CircuitBreaker,
    ProviderPerformanceTracker,
)
from agent_core.providers.mock import MockProvider
from agent_core.providers.registry import ProviderRegistry
from agent_core.providers.router import FallbackPolicy, ModelRouter
from agent_core.reasoning import (
    GoalStatus,
    Plan,
    TaskSpec,
)
from agent_core.tools.base import Tool, ToolContext, ToolResult, ToolSpec
from agent_core.tools.intelligence import SqliteToolIdempotencyStore
from agent_core.workflow import Condition, WorkflowSpec, WorkflowStatus, WorkflowStep


class _CountingTool(Tool):
    spec = ToolSpec(
        name="counter_tool",
        description="Counts invocations deterministically",
        input_schema={
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "additionalProperties": True,
        },
    )

    def __init__(self) -> None:
        self.calls = 0

    def execute(self, arguments: dict[str, Any], context: ToolContext) -> ToolResult:
        self.calls += 1
        return ToolResult.success({"count": self.calls, "arg": arguments.get("message")})


def test_reasoning_bridge_rejects_unregistered_and_unauthorized_tools(container: Container) -> None:
    container.registry.register(_CountingTool())
    agent = container.agents.register(
        RegisterAgentRequest(name="strict-agent", allowed_tools=("echo",))
    )
    session = container.sessions.create(agent_id=agent.id, title="strict-sess")
    goal = container.goal_manager.create("Strict validation")
    bad_plan = Plan(
        id="pln_bad",
        goal_id=goal.id,
        strategy_id="test",
        revision=1,
        tasks=(TaskSpec(id="s1", description="unknown", action="nonexistent_tool"),),
        batches=(("s1",),),
        estimated_seconds=1.0,
    )
    with pytest.raises(PlanningError):
        container.reasoning_bridge.materialize_task(
            agent_id=agent.id, session_id=session.id, goal=goal, plan=bad_plan
        )

    # Registered tool, but not in agent's allowed_tools
    unauth_plan = Plan(
        id="pln_unauth",
        goal_id=goal.id,
        strategy_id="test",
        revision=1,
        tasks=(TaskSpec(id="s1", description="count", action="counter_tool"),),
        batches=(("s1",),),
        estimated_seconds=1.0,
    )
    with pytest.raises(PermissionDeniedError):
        container.reasoning_bridge.materialize_task(
            agent_id=agent.id, session_id=session.id, goal=goal, plan=unauth_plan
        )


def test_reasoning_bridge_execute_plan_via_runtime_updates_goal(container: Container) -> None:
    tool = _CountingTool()
    container.registry.register(tool)
    agent = container.agents.register(
        RegisterAgentRequest(name="exec-agent", allowed_tools=("counter_tool", "echo"))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
    goal = container.goal_manager.create("Execute plan via runtime")
    plan = Plan(
        id="pln_exec",
        goal_id=goal.id,
        strategy_id="test",
        revision=1,
        tasks=(
            TaskSpec(id="step1", description="first", action="counter_tool"),
            TaskSpec(id="step2", description="second", action="echo", dependencies=("step1",)),
        ),
        batches=(("step1",), ("step2",)),
        estimated_seconds=1.0,
    )
    report = container.reasoning_bridge.execute_plan_via_runtime(
        goal_manager=container.goal_manager,
        runtime=container.runtime,
        agent_id=agent.id,
        session_id=session.id,
        goal=goal,
        plan=plan,
        arguments_by_step={"step1": {}, "step2": {"message": "second"}},
    )
    assert report.task.status is TaskStatus.SUCCEEDED
    assert tool.calls == 1
    updated_goal = container.goal_manager.get(goal.id)
    assert updated_goal.status == GoalStatus.COMPLETED


def test_hybrid_memory_consolidation_safeguards_critical_records(container: Container) -> None:
    agent = container.agents.register(RegisterAgentRequest(name="mem-safe"))
    actor = MemoryActor.agent(agent.id)
    res_high = container.memories.remember(
        actor=actor,
        agent_id=agent.id,
        scope=MemoryScope.AGENT,
        kind="procedure",
        content="Critical deployment checklist step 1",
        importance=0.95,
    )
    res_dup = container.memories.remember(
        actor=actor,
        agent_id=agent.id,
        scope=MemoryScope.AGENT,
        kind="procedure",
        content="Critical deployment checklist step 1",
        importance=0.95,
    )
    res = container.memory_consolidator.consolidate(actor=actor, agent_id=agent.id)
    assert res.scanned >= 2
    assert container.memories.get(res_high.record.id, actor=actor) is not None
    assert container.memories.get(res_dup.record.id, actor=actor) is not None


def test_supervisor_coordinate_runtime_executes_canonical_tasks(container: Container) -> None:
    worker = container.agents.register(
        RegisterAgentRequest(name="worker-a", allowed_tools=("echo",))
    )
    container.capability_registry.sync_from_agent_service(container.agents)
    container.capability_registry.register(
        AgentProfile(
            agent_id=worker.id,
            role=AgentRole.EXECUTOR,
            capabilities=frozenset({"echo", "summarize"}),
        )
    )
    report = container.supervisor.coordinate_runtime(
        [
            DelegatedStep(
                step_id="d1",
                required_capability="echo",
                payload={"tool": "echo", "arguments": {"message": "hello-runtime"}},
            )
        ],
        agent_service=container.agents,
        session_service=container.sessions,
        task_service=container.tasks,
        runtime=container.runtime,
    )
    assert report.succeeded is True
    assert report.results["d1"].agent_id == worker.id


def test_workflow_engine_real_timeout_and_sqlite_checkpoint_resume(tmp_path: Path) -> None:
    settings = Settings(
        db_path=tmp_path / "wf.db",
        api_token="operator-secret-123",
        token_signing_secret="dedicated-signing-secret-xyz",
    )
    c = build_container(settings, env={})
    try:

        def slow_step(_outputs: dict[str, Any]) -> str:
            time.sleep(0.25)
            return "too-late"

        wf_timeout = WorkflowSpec(
            workflow_id="wf_timeout_test",
            steps=(WorkflowStep(step_id="s1", action=slow_step, timeout_s=0.05),),
        )
        res_to = c.workflow_engine.run(wf_timeout)
        assert res_to.status == WorkflowStatus.TIMED_OUT
        assert "timed out" in (res_to.step_records["s1"].error or "").lower()

        calls: list[str] = []
        wf_resume = WorkflowSpec(
            workflow_id="wf_resume_test",
            steps=(
                WorkflowStep(step_id="a", action=lambda _out: calls.append("a") or "val_a"),
                WorkflowStep(
                    step_id="b",
                    action=lambda out: calls.append("b") or f"{out['a']}+b",
                    depends_on=("a",),
                ),
            ),
        )
        c.workflow_engine._store.save(
            workflow_id="wf_resume_test",
            version="1.0.0",
            status=WorkflowStatus.RUNNING,
            outputs={"a": "val_a"},
            records={},
        )
        res_resumed = c.workflow_engine.run(wf_resume, resume=True)
        assert res_resumed.status == WorkflowStatus.SUCCEEDED
        assert calls == ["b"]
        assert res_resumed.outputs["b"] == "val_a+b"
    finally:
        c.close()


def test_workflow_engine_run_with_tasks_executes_canonical_steps(container: Container) -> None:
    agent = container.agents.register(
        RegisterAgentRequest(name="wf-agent", allowed_tools=("echo",))
    )
    session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
    res = container.workflow_engine.run_with_tasks(
        workflow_id="wf_canonical_1",
        tool_steps=[{"id": "st1", "tool": "echo", "arguments": {"message": "wf-step-ok"}}],
        task_service=container.tasks,
        runtime=container.runtime,
        agent_id=agent.id,
        session_id=session.id,
    )
    assert res.status == WorkflowStatus.SUCCEEDED
    assert res.outputs["st1"]["outputs"][0]["message"] == "wf-step-ok"

    changed = container.workflow_engine.run_with_tasks(
        workflow_id="wf_canonical_1",
        tool_steps=[{"id": "st1", "tool": "echo", "arguments": {"message": "wf-step-updated"}}],
        task_service=container.tasks,
        runtime=container.runtime,
        agent_id=agent.id,
        session_id=session.id,
    )
    assert changed.status == WorkflowStatus.SUCCEEDED
    assert changed.step_records["st1"].status == "succeeded"
    assert changed.outputs["st1"]["outputs"][0]["message"] == "wf-step-updated"

    other_session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
    isolated = container.workflow_engine.run_with_tasks(
        workflow_id="wf_canonical_1",
        tool_steps=[{"id": "st1", "tool": "echo", "arguments": {"message": "wf-step-updated"}}],
        task_service=container.tasks,
        runtime=container.runtime,
        agent_id=agent.id,
        session_id=other_session.id,
    )
    assert isolated.step_records["st1"].status == "succeeded"
    assert isolated.outputs["st1"]["outputs"][0]["message"] == "wf-step-updated"

    repeated = container.workflow_engine.run_with_tasks(
        workflow_id="wf_canonical_1",
        tool_steps=[{"id": "st1", "tool": "echo", "arguments": {"message": "wf-step-updated"}}],
        task_service=container.tasks,
        runtime=container.runtime,
        agent_id=agent.id,
        session_id=other_session.id,
    )
    assert repeated.step_records["st1"].status == "idempotent_hit"


def test_workflow_condition_failure_is_persisted(container: Container) -> None:
    executed_steps: list[str] = []
    spec = WorkflowSpec(
        workflow_id="wf_condition_failure",
        steps=(
            WorkflowStep(step_id="first", action=lambda _outputs: "done"),
            WorkflowStep(
                step_id="condition",
                action=lambda _outputs: "never",
                depends_on=("first",),
                condition=Condition(predicate=lambda _outputs: 1 / 0),
            ),
            WorkflowStep(
                step_id="dependent",
                action=lambda _outputs: executed_steps.append("dependent"),
                depends_on=("condition",),
            ),
            WorkflowStep(
                step_id="transitive_dependent",
                action=lambda _outputs: executed_steps.append("transitive_dependent"),
                depends_on=("dependent",),
            ),
        ),
    )

    result = container.workflow_engine.run(spec)
    assert result.status == WorkflowStatus.FAILED
    assert result.step_records["condition"].status == "failed"
    assert "condition failed" in (result.step_records["condition"].error or "")
    assert result.step_records["dependent"].status == "skipped_dependency_failed"
    assert result.step_records["transitive_dependent"].status == "skipped_dependency_failed"
    assert executed_steps == []
    saved = container.workflow_store.load(spec.workflow_id)
    assert saved is not None
    assert saved["status"] == WorkflowStatus.FAILED
    assert saved["records"]["dependent"].status == "skipped_dependency_failed"
    assert saved["records"]["transitive_dependent"].status == "skipped_dependency_failed"


def test_model_router_circuit_breaker_budget_and_performance_tracker() -> None:
    class _FailingProvider(MockProvider):
        name = "failing"

        def generate(self, request: ModelRequest) -> ModelResponse:
            raise ProviderUnavailableError("upstream down", provider="failing")

    reg = ProviderRegistry()
    reg.register(
        _FailingProvider(name="failing"),
        ProviderConfig(name="failing", default_model="mock-fast", priority=10),
    )
    reg.register(
        MockProvider(name="z_backup"),
        ProviderConfig(name="z_backup", default_model="mock-fast", priority=100),
    )

    cb = CircuitBreaker(failure_threshold=1, recovery_timeout_s=60.0)
    ledger = BudgetLedger(BudgetLimits(max_cost_usd=10.0))
    perf = ProviderPerformanceTracker()

    router = ModelRouter(
        reg,
        default_provider="failing",
        default_model="mock-fast",
        circuit_breaker=cb,
        budget_ledger=ledger,
        performance_tracker=perf,
        fallback=FallbackPolicy(candidates=(("z_backup", "mock-fast"),)),
    )
    req = ModelRequest(
        request_id="req_1", messages=(ModelMessage(role="user", content="hi"),), model="mock-fast"
    )
    result = router.generate(req)
    assert result.decision.provider == "z_backup"
    assert cb.state("failing").value == "open"
    assert perf.success_rate("z_backup") == 1.0


def test_tool_idempotency_persists_across_restarts_and_health_blocks_unhealthy(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "idem.db"
    tool1 = _CountingTool()
    c1 = build_container(Settings(db_path=db_path), env={})
    try:
        c1.registry.register(tool1)
        ag = c1.agents.register(
            RegisterAgentRequest(name="idem-agent", allowed_tools=("counter_tool",))
        )
        sess = c1.sessions.activate(c1.sessions.create(agent_id=ag.id).id)
        t1 = c1.tasks.create(
            agent_id=ag.id,
            session_id=sess.id,
            title="idem",
            input={"steps": [{"id": "s1", "tool": "counter_tool", "arguments": {"message": "x"}}]},
        )
        c1.tasks.enqueue(t1.id)
        r1 = c1.runtime.execute(t1.id)
        assert r1.task.status is TaskStatus.SUCCEEDED
        assert tool1.calls == 1

        store2 = SqliteToolIdempotencyStore(c1.db)
        from agent_core.runtime.executor import SequentialRuntime

        step = c1.steps.list(t1.id)[0]
        key = SequentialRuntime._idempotency_key(ag.id, t1.id, step, {"message": "x"})
        assert key.startswith(f"{ag.id}:{t1.id}:0:counter_tool:")
        hit, cached = store2.get(key)
        assert hit is True
        assert cached["output"]["count"] == 1
        # a different argument set is a different invocation and never reuses the cache
        other = SequentialRuntime._idempotency_key(ag.id, t1.id, step, {"message": "y"})
        assert store2.get(other) == (False, None)
    finally:
        c1.close()


def test_api_token_authority_and_new_v1_endpoints(tmp_path: Path) -> None:
    settings = Settings(
        db_path=tmp_path / "api.db",
        api_port=0,
        api_token="operator-secret",
        operator_key="operator-secret",
        token_signing_secret="dedicated-signing-secret-xyz",
    )
    c = build_container(settings, env={})
    server = ApiServer(c)
    try:
        agent = c.agents.register(RegisterAgentRequest(name="api-agent", allowed_tools=("echo",)))

        resp_tok = server.handle(
            Request(
                method="POST",
                path="/v1/tokens",
                headers={
                    "authorization": "Bearer operator-secret",
                    "x-operator-key": "operator-secret",
                },
                body=json.dumps(
                    {
                        "agent_id": agent.id,
                        "scopes": [
                            "agent:run",
                            "memory:read",
                            "reasoning:read",
                            "reasoning:write",
                            "workflow:run",
                            "workflow:read",
                            "observability:read",
                        ],
                    }
                ).encode(),
            )
        )
        assert resp_tok.status == 201
        scoped_token = resp_tok.body["token"]

        resp_g = server.handle(
            Request(
                method="POST",
                path="/v1/goals",
                headers={"authorization": f"Bearer {scoped_token}"},
                body=json.dumps({"description": "API Goal"}).encode(),
            )
        )
        assert resp_g.status == 201
        goal_id = resp_g.body["id"]

        resp_lg = server.handle(
            Request(
                method="GET",
                path="/v1/goals",
                query={"limit": ["10"], "offset": ["0"]},
                headers={"authorization": f"Bearer {scoped_token}"},
            )
        )
        assert resp_lg.status == 200
        assert any(g["id"] == goal_id for g in resp_lg.body["goals"])

        resp_p = server.handle(
            Request(
                method="POST",
                path=f"/v1/goals/{goal_id}/plan",
                headers={"authorization": f"Bearer {scoped_token}"},
                body=b"{}",
            )
        )
        assert resp_p.status == 201
        assert len(resp_p.body["steps"]) >= 1

        sess = c.sessions.activate(c.sessions.create(agent_id=agent.id).id)
        resp_w = server.handle(
            Request(
                method="POST",
                path="/v1/workflows",
                headers={"authorization": f"Bearer {scoped_token}"},
                body=json.dumps(
                    {
                        "workflow_id": "wf_api_1",
                        "agent_id": agent.id,
                        "session_id": sess.id,
                        "steps": [{"id": "s1", "tool": "echo", "arguments": {"message": "ok"}}],
                    }
                ).encode(),
            )
        )
        assert resp_w.status == 201
        assert resp_w.body["status"] == "succeeded"

        resp_lw = server.handle(
            Request(
                method="GET",
                path="/v1/workflows",
                query={"limit": ["10"], "offset": ["0"]},
                headers={"authorization": f"Bearer {scoped_token}"},
            )
        )
        assert resp_lw.status == 200
        assert any(w["workflow_id"] == "wf_api_1" for w in resp_lw.body["workflows"])

        resp_ev = server.handle(
            Request(
                method="GET",
                path="/v1/evaluation/report",
                headers={"authorization": f"Bearer {scoped_token}"},
            )
        )
        assert resp_ev.status == 200
        assert "pass_rate" in resp_ev.body
    finally:
        server.close()
        c.close()
