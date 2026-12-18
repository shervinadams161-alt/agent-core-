"""Tests for integrated Goal-Oriented Reasoning Engine and Orchestration Bridge."""

from __future__ import annotations

import json

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.providers.config import ProviderConfig
from agent_core.providers.mock import MockProvider, MockScriptEntry
from agent_core.providers.registry import ProviderRegistry
from agent_core.providers.router import ModelRouter
from agent_core.reasoning import (
    DeterministicPlanningStrategy,
    EvaluationCriteria,
    GoalManager,
    GoalRunner,
    GoalStatus,
    PlanningContext,
    PlanningEngine,
    ReasoningConfig,
    ScriptedPlanningStrategy,
    TaskSpec,
)
from agent_core.reasoning.advanced import (
    MAX_MODEL_PLANNING_INPUT_CHARS,
    MODEL_REASONING_PLAN_SCHEMA,
    ConfidenceTracker,
    HierarchicalGoalPlanner,
    ModelBackedPlanningStrategy,
    ResourceBudget,
)
from agent_core.reasoning.bridge import ThreadPoolPlanOrchestrator
from agent_core.reasoning.models import PlanProposal
from agent_core.reasoning.planning import PlanningRequest


def test_hierarchical_goal_decomposition_and_budget() -> None:
    gm = GoalManager()
    parent = gm.create("Deliver unified core")
    planner = HierarchicalGoalPlanner(gm)
    children = planner.decompose(
        parent,
        [("Build memory", "Hybrid retrieval"), ("Build supervisor", "Multi-agent")],
        budget=ResourceBudget(max_steps=4),
    )
    assert len(children) == 2
    assert all(c.parent_id == parent.id for c in children)
    with pytest.raises(ValueError):
        planner.decompose(parent, [("a", "b"), ("c", "d")], budget=ResourceBudget(max_steps=1))


def test_confidence_tracker_triggers_replan_on_failures() -> None:
    tracker = ConfidenceTracker(replan_threshold=0.6)
    low = tracker.assess(succeeded_steps=1, failed_steps=2, total_steps=3, evaluation_score=0.3)
    assert low.should_replan is True
    assert low.confidence < 0.6
    assert low.uncertainty == pytest.approx(1.0 - low.confidence)

    high = tracker.assess(succeeded_steps=3, failed_steps=0, total_steps=3, evaluation_score=0.95)
    assert high.should_replan is False
    assert high.confidence > 0.8


def test_goal_runner_executes_and_replans_on_failure() -> None:
    gm = GoalManager()
    goal = gm.create("Run analysis", criteria=EvaluationCriteria(required_terms=("verified",)))
    orch = ThreadPoolPlanOrchestrator()
    try:
        runner = GoalRunner(
            gm, orch, planning_engine=PlanningEngine(ReasoningConfig(max_plan_revisions=2))
        )
        strat = ScriptedPlanningStrategy(
            {
                0: [
                    PlanProposal(
                        strategy_id="primary",
                        tasks=(TaskSpec(id="step1", description="First attempt"),),
                        rationale="Primary strategy",
                    )
                ],
                1: [
                    PlanProposal(
                        strategy_id="fallback",
                        tasks=(TaskSpec(id="step2", description="Recovery attempt"),),
                        rationale="Fallback strategy",
                    )
                ],
            }
        )

        def handler(task: TaskSpec, ctx) -> str:
            if task.id == "step1":
                raise RuntimeError("transient failure")
            return f"{task.id}: verified output"

        res = runner.run_goal(
            goal.id,
            strategy=strat,
            handler=handler,
            context=PlanningContext(),
            evidence_provider=lambda er: ["retry_evidence"],
        )
        assert res.status == GoalStatus.COMPLETED
        assert res.revisions >= 1
        assert "verified" in res.output
    finally:
        orch.close()


def test_goal_runner_uses_configured_agent_as_default_handler() -> None:
    class AgentConfig:
        default_timeout = 8.0

    class StubAgent:
        def __init__(self) -> None:
            self.config = AgentConfig()
            self.prompts: list[str] = []
            self.timeouts: list[float] = []

        def run(self, prompt: str, *, timeout: float) -> str:
            self.prompts.append(prompt)
            self.timeouts.append(timeout)
            return "verified by the configured agent"

    goals = GoalManager()
    goal = goals.create(
        "Run an agent task",
        criteria=EvaluationCriteria(required_terms=("verified",)),
    )
    agent = StubAgent()
    orchestrator = ThreadPoolPlanOrchestrator()
    try:
        runner = GoalRunner(goals, orchestrator, agent=agent)
        strategy = ScriptedPlanningStrategy(
            {
                0: [
                    PlanProposal(
                        strategy_id="agent-plan",
                        tasks=(TaskSpec(id="agent-task", description="Verify the result"),),
                        rationale="Exercise the configured agent handler.",
                    )
                ]
            }
        )
        result = runner.run_goal(goal.id, strategy=strategy, context=PlanningContext())
    finally:
        orchestrator.close()

    assert result.status == GoalStatus.COMPLETED
    assert len(agent.prompts) == 1
    assert "Action:" in agent.prompts[0]
    assert agent.timeouts[0] > 0
    assert "verified" in result.output


def test_reasoning_bridge_materializes_canonical_task(container: Container) -> None:
    agent = container.agents.register(
        RegisterAgentRequest(name="reasoner", allowed_tools=("echo",))
    )
    session = container.sessions.create(agent_id=agent.id, title="reasoning-session")
    assert container.goal_manager is not None
    assert container.planning_engine is not None
    assert container.reasoning_bridge is not None

    goal = container.goal_manager.create("Materialize into TaskService")

    plan = container.planning_engine.plan(
        goal,
        DeterministicPlanningStrategy(),
        PlanningContext(),
    )
    task = container.reasoning_bridge.materialize_task(
        agent_id=agent.id,
        session_id=session.id,
        goal=goal,
        plan=plan,
        tool_mapping={"analyze": "echo", "execute": "echo", "complete": "echo"},
        arguments_by_step={t.id: {"message": t.description} for t in plan.tasks},
    )
    persisted = container.tasks.get(task.id)
    assert persisted.metadata["goal_id"] == goal.id
    assert persisted.metadata["plan_id"] == plan.id
    assert len(persisted.input["steps"]) == len(plan.tasks)


def test_model_backed_planning_strategy_with_fallback(container: Container) -> None:
    assert container.router is not None
    strat = ModelBackedPlanningStrategy(container.router, model="mock-fast")
    gm = GoalManager()
    goal = gm.create("Summarize logs")
    proposals = strat.propose(PlanningRequest(goal=goal, context=PlanningContext()))
    assert len(proposals) >= 1
    assert len(proposals[0].tasks) >= 1
    assert "invalid_response:not_json" in proposals[0].rationale
    assert "deterministic_fallback" in proposals[0].strategy_id


def test_model_backed_planner_returns_verified_candidate_inputs_and_schema() -> None:
    response = {
        "alternatives": [
            {
                "strategy_id": "short_path",
                "rationale": "One bounded retrieval step.",
                "tasks": [
                    {
                        "id": "retrieve",
                        "description": "Find relevant log lines",
                        "action": "research",
                    }
                ],
            },
            {
                "strategy_id": "staged_path",
                "rationale": "Separate retrieval from synthesis.",
                "tasks": [
                    {
                        "id": "retrieve",
                        "description": "Find relevant log lines",
                        "action": "research",
                    },
                    {
                        "id": "summarize",
                        "description": "Summarize retrieved log lines",
                        "action": "analyze",
                        "depends_on": ["retrieve"],
                    },
                ],
            },
        ]
    }
    provider = MockProvider(script=[MockScriptEntry(content=json.dumps(response))])
    registry = ProviderRegistry()
    registry.register(
        provider,
        ProviderConfig(name=provider.name, kind="mock", default_model="mock-fast"),
    )
    router = ModelRouter(
        registry,
        default_provider=provider.name,
        default_model="mock-fast",
        sleep=lambda _: None,
    )
    goal = GoalManager().create("Summarize logs")
    request = PlanningRequest(
        goal=goal,
        context=PlanningContext(available_prerequisites=frozenset({"logs_access"})),
        revision=1,
        completed_results={"already_done": "prior output"},
        additional_evidence=("fresh evidence",),
        excluded_strategy_ids=frozenset({"already_failed"}),
    )
    proposals = ModelBackedPlanningStrategy(router).propose(request)
    assert [item.strategy_id for item in proposals] == ["short_path", "staged_path"]
    assert proposals[1].tasks[1].dependencies == ("retrieve",)
    engine = PlanningEngine()
    validations = [
        (
            proposal,
            engine.validate(
                goal,
                proposal,
                request.context,
                completed_results=request.completed_results,
            ),
        )
        for proposal in proposals
    ]
    selected, decision = engine.decisions.choose_plan(goal, validations, request.context)
    assert validations[selected][0].strategy_id == "short_path"
    assert decision.chosen_option == "short_path"
    assert len(decision.considered_options) == 2
    routed_request = provider.calls[0]
    assert routed_request.requirements.structured_output is True
    assert routed_request.response_format == {"json_schema": MODEL_REASONING_PLAN_SCHEMA}
    prompt = routed_request.messages[0].content
    assert "fresh evidence" in prompt and "prior output" in prompt
    assert "already_failed" in prompt


def test_reasoning_planner_bounds_prompt_and_trims_old_supporting_evidence() -> None:
    payload = {
        "objective": "Core goal " + "x" * 10_000,
        "acceptance_criteria": {"required_terms": ["must remain"]},
        "new_evidence": [f"evidence-{index}-" + "e" * 1000 for index in range(40)],
        "recent_failures": [],
        "completed_results": {},
        "constraints": {},
    }
    prompt = ModelBackedPlanningStrategy._bounded_prompt(payload)
    assert len(prompt) <= MAX_MODEL_PLANNING_INPUT_CHARS
    assert "Core goal" in prompt and "must remain" in prompt
    assert "evidence-39-" in prompt
