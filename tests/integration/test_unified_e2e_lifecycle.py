"""End-to-end integration test exercising the complete unified Agent Core lifecycle."""

from __future__ import annotations

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.memory.permissions import MemoryActor
from agent_core.models import MemoryScope
from agent_core.multi_agent import AgentProfile, AgentRole, DelegatedStep
from agent_core.observability.evaluation import EvaluationCase
from agent_core.reasoning import DeterministicPlanningStrategy, PlanningContext
from agent_core.workflow import WorkflowStatus, plan_to_workflow


def test_end_to_end_unified_agent_lifecycle(container: Container) -> None:
    assert container.token_authority is not None
    assert container.goal_manager is not None
    assert container.planning_engine is not None
    assert container.reasoning_bridge is not None
    assert container.workflow_engine is not None
    assert container.capability_registry is not None
    assert container.supervisor is not None
    assert container.hybrid_memory is not None
    assert container.memory_consolidator is not None
    assert container.system_evaluator is not None

    # 1. Identity & Agent setup
    agent = container.agents.register(
        RegisterAgentRequest(name="e2e-lead", allowed_tools=("echo",))
    )
    session = container.sessions.create(agent_id=agent.id, title="e2e-session")
    token = container.token_authority.issue(agent.id, scopes=("agent:run", "memory:write"))
    identity = container.token_authority.verify(token, required_scope="agent:run")
    assert identity.agent_id == agent.id

    # 2. Goal -> Plan -> Canonical Task materialization
    goal = container.goal_manager.create("Verify unified lifecycle")
    plan = container.planning_engine.plan(
        goal,
        DeterministicPlanningStrategy(),
        PlanningContext(),
    )
    persisted_task = container.reasoning_bridge.materialize_task(
        agent_id=agent.id,
        session_id=session.id,
        goal=goal,
        plan=plan,
        tool_mapping={"analyze": "echo", "execute": "echo", "complete": "echo"},
        arguments_by_step={t.id: {"message": t.description} for t in plan.tasks},
    )
    assert container.tasks.get(persisted_task.id).id == persisted_task.id

    # 3. Compile Plan -> WorkflowSpec & delegate via SupervisorAgent
    container.capability_registry.register(
        AgentProfile(
            agent_id="worker-exec", role=AgentRole.EXECUTOR, capabilities=frozenset({"step_exec"})
        )
    )
    # The bus is default-deny: delegation to a worker needs an explicit route grant.
    container.agent_bus.allow_route(container.supervisor.supervisor_id, "worker-exec")

    def step_action_factory(task_id: str, desc: str):
        def _run(outputs):
            rep = container.supervisor.coordinate(
                [
                    DelegatedStep(
                        step_id=task_id, required_capability="step_exec", payload={"desc": desc}
                    )
                ],
                lambda prof, sid, pl: f"{prof.agent_id}:{sid}:ok",
            )
            assert rep.succeeded is True
            return rep.results[task_id].output

        return _run

    wf = plan_to_workflow(plan, step_action_factory)
    wf_res = container.workflow_engine.run(wf)
    assert wf_res.status == WorkflowStatus.SUCCEEDED

    # 4. Store outcome in Memory & retrieve via HybridMemoryRetriever
    actor = MemoryActor.agent(agent.id)
    container.memories.remember(
        actor=actor,
        agent_id=agent.id,
        scope=MemoryScope.AGENT,
        kind="episode",
        content=f"Completed {goal.description} with {len(wf_res.outputs)} workflow steps",
        importance=0.9,
    )
    hits = container.hybrid_memory.search(
        actor=actor, agent_id=agent.id, query="Completed workflow steps"
    )
    assert len(hits) >= 1

    # 5. Behavioral evaluation
    eval_report = container.system_evaluator.evaluate(
        [
            EvaluationCase(
                "e2e",
                "Unified lifecycle succeeded",
                lambda: wf_res.status,
                lambda s: s == WorkflowStatus.SUCCEEDED,
            )
        ]
    )
    assert eval_report.passed == 1
    assert eval_report.pass_rate == 1.0
