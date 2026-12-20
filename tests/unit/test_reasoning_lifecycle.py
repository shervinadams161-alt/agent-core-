"""Comprehensive offline tests covering all 20 Reasoning & Intelligence Lifecycle categories."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_core.agents.service import AgentService, RegisterAgentRequest
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.errors import ConflictError
from agent_core.events.bus import EventBus
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations
from agent_core.persistence.repositories import SqliteUnitOfWork
from agent_core.reasoning import (
    ClarificationCategory,
    ClarificationRequest,
    GoalManager,
    GoalRunner,
    ReasoningAction,
    ReasoningLifecycleEngine,
    ReasoningOutcome,
    ReasoningPlan,
    ReasoningSession,
    ReasoningState,
    ReasoningStep,
    SqliteReasoningSessionStore,
    ToolCallProposal,
    ToolFeedbackExecutor,
)
from agent_core.tools.base import Tool, ToolContext, ToolResult, ToolSpec
from agent_core.tools.registry import ToolRegistry


class _EchoTool(Tool):
    def __init__(self, name: str = "lookup", *, idempotent: bool = True) -> None:
        self._spec = ToolSpec(
            name=name,
            description=f"Test tool {name}",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "default": 5},
                },
                "required": ["query"],
            },
        )
        self.calls: list[dict[str, Any]] = []
        self.fail_times = 0
        self.output_text: str | None = None
        self.delay_seconds = 0.0

    @property
    def spec(self) -> ToolSpec:
        return self._spec

    def execute(self, arguments: dict[str, Any], context: ToolContext) -> ToolResult:
        self.calls.append(dict(arguments))
        if self.delay_seconds > 0:
            time.sleep(self.delay_seconds)
        if self.fail_times > 0:
            self.fail_times -= 1
            return ToolResult.failure("transient_error", "temporary failure")
        out = (
            self.output_text
            if self.output_text is not None
            else f"found:{arguments['query']}:{arguments.get('limit', 5)}"
        )
        return ToolResult.success(out)


class _ScriptedModel:
    def __init__(
        self,
        plan: ReasoningPlan | None = None,
        actions: list[ReasoningAction | Exception] | None = None,
        *,
        on_decide: Any = None,
    ) -> None:
        self._plan = plan
        self._actions = list(actions or [])
        self._on_decide = on_decide
        self.seen_sessions: list[ReasoningSession] = []

    def build_plan(self, session: ReasoningSession) -> ReasoningPlan | None:
        return self._plan

    def decide_next(self, session: ReasoningSession) -> ReasoningAction:
        self.seen_sessions.append(session)
        if self._on_decide is not None:
            return self._on_decide(session)
        if not self._actions:
            return ReasoningAction(kind="respond", response="done", confidence=0.9)
        item = self._actions.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _ManualClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_env(
    tmp_path: Path,
    *,
    allowed_tools: tuple[str, ...] = ("lookup", "fetch", "summarize"),
    approval_check: Any = None,
    budget_check: Any = None,
    max_output_chars: int = 8192,
    clock: Any = None,
    default_max_iterations: int = 8,
    max_plan_revisions: int = 3,
):
    db = SqliteDatabase(tmp_path / "test_reasoning.db")
    apply_migrations(db)
    uow = SqliteUnitOfWork(db)
    registry = ToolRegistry()
    lookup = _EchoTool("lookup", idempotent=True)
    fetch = _EchoTool("fetch", idempotent=True)
    summarize = _EchoTool("summarize", idempotent=True)
    registry.register(lookup)
    registry.register(fetch)
    registry.register(summarize)
    agents = AgentService(uow, registry, events=EventBus(uow.events))
    agent = agents.register(
        RegisterAgentRequest(name="test-agent", allowed_tools=tuple(allowed_tools))
    )

    store = SqliteReasoningSessionStore(db)
    executor = ToolFeedbackExecutor(
        registry,
        agent_service=agents,
        approval_check=approval_check,
        budget_check=budget_check,
        max_output_chars=max_output_chars,
        default_timeout_seconds=2.0,
    )
    engine = ReasoningLifecycleEngine(
        store,
        executor,
        clock=clock or time.time,
        default_max_iterations=default_max_iterations,
        max_plan_revisions=max_plan_revisions,
    )
    return {
        "db": db,
        "uow": uow,
        "agents": agents,
        "agent": agent,
        "registry": registry,
        "lookup": lookup,
        "fetch": fetch,
        "summarize": summarize,
        "store": store,
        "executor": executor,
        "engine": engine,
    }


# 1. Basic lifecycle
def test_01_basic_lifecycle(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    engine = env["engine"]
    session = engine.create_session(request="Answer a direct question", agent_id=env["agent"].id)
    assert session.state == ReasoningState.CREATED
    model = _ScriptedModel(
        actions=[ReasoningAction(kind="respond", response="42 is the answer.", confidence=0.95)]
    )
    done = engine.run(session.session_id, model)
    assert done.state == ReasoningState.COMPLETED
    assert done.outcome == ReasoningOutcome.COMPLETED
    assert done.final_response == "42 is the answer."
    assert done.completion_verdict is not None
    assert done.completion_verdict.objective_achieved is True
    env["uow"].close()


# 2. Multi-iteration reasoning
def test_02_multi_iteration_reasoning(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    engine = env["engine"]
    session = engine.create_session(
        request="Research topic", agent_id=env["agent"].id, max_iterations=5
    )
    model = _ScriptedModel(
        actions=[
            ReasoningAction(
                kind="tool_call",
                tool_call=ToolCallProposal(
                    call_id="c1", tool_name="lookup", arguments={"query": "alpha"}
                ),
            ),
            ReasoningAction(
                kind="tool_call",
                tool_call=ToolCallProposal(
                    call_id="c2", tool_name="fetch", arguments={"query": "beta"}
                ),
            ),
            ReasoningAction(
                kind="respond",
                response="Combined alpha and beta findings.",
                confidence=0.9,
            ),
        ]
    )
    done = engine.run(session.session_id, model)
    assert done.outcome == ReasoningOutcome.COMPLETED
    assert done.iteration == 3
    assert len(done.tool_results) == 2
    # Second iteration saw first tool result in context
    assert "last_tool_result" in model.seen_sessions[1].context
    assert model.seen_sessions[1].context["last_tool_result"]["tool_name"] == "lookup"
    env["uow"].close()


# 3. Tool call + evaluation
def test_03_tool_call_and_evaluation(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    plan = ReasoningPlan(
        plan_id="pln_1",
        revision=1,
        objective="Look up weather",
        steps=(
            ReasoningStep(
                step_id="s1",
                description="Lookup weather",
                action_type="tool",
                tool_name="lookup",
                is_required=True,
            ),
        ),
    )
    session = env["engine"].create_session(request="Look up weather", agent_id=env["agent"].id)
    model = _ScriptedModel(
        plan=plan,
        actions=[
            ReasoningAction(
                kind="tool_call",
                tool_call=ToolCallProposal(
                    call_id="c1", tool_name="lookup", arguments={"query": "NYC"}, step_id="s1"
                ),
            ),
            ReasoningAction(kind="respond", response="Weather fetched.", confidence=0.9),
        ],
    )
    done = env["engine"].run(session.session_id, model)
    assert done.outcome == ReasoningOutcome.COMPLETED
    assert done.completion_verdict is not None
    assert done.completion_verdict.tool_evidence_present is True
    assert done.completion_verdict.required_actions_met is True
    assert done.plan is not None and done.plan.steps[0].status == "succeeded"
    env["uow"].close()


# 4. Sequential tool calls respecting plan dependencies
def test_04_sequential_tool_calls(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    plan = ReasoningPlan(
        plan_id="pln_seq",
        revision=1,
        objective="Lookup then summarize",
        steps=(
            ReasoningStep(
                step_id="s1", description="lookup", action_type="tool", tool_name="lookup"
            ),
            ReasoningStep(
                step_id="s2",
                description="summarize",
                action_type="tool",
                tool_name="summarize",
                dependencies=("s1",),
            ),
        ),
    )
    assert [s.step_id for s in plan.ordered_steps()] == ["s1", "s2"]
    session = env["engine"].create_session(
        request="Lookup then summarize", agent_id=env["agent"].id
    )
    model = _ScriptedModel(
        plan=plan,
        actions=[
            ReasoningAction(
                kind="tool_call",
                tool_call=ToolCallProposal(
                    call_id="c1", tool_name="lookup", arguments={"query": "doc"}, step_id="s1"
                ),
            ),
            ReasoningAction(
                kind="tool_call",
                tool_call=ToolCallProposal(
                    call_id="c2", tool_name="summarize", arguments={"query": "doc"}, step_id="s2"
                ),
            ),
            ReasoningAction(kind="respond", response="Summary ready.", confidence=0.92),
        ],
    )
    done = env["engine"].run(session.session_id, model)
    assert done.outcome == ReasoningOutcome.COMPLETED
    assert [r.tool_name for r in done.tool_results] == ["lookup", "summarize"]
    env["uow"].close()


# 5. Tool failure & recovery via idempotent retry
def test_05_tool_failure_and_recovery(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    env["lookup"].fail_times = 1  # Fail first attempt, succeed on retry
    session = env["engine"].create_session(
        request="Recover from transient error", agent_id=env["agent"].id
    )
    model = _ScriptedModel(
        actions=[
            ReasoningAction(
                kind="tool_call",
                tool_call=ToolCallProposal(
                    call_id="c1",
                    tool_name="lookup",
                    arguments={"query": "retry"},
                    idempotency_key="idem_retry_1",
                ),
            ),
            ReasoningAction(kind="respond", response="Recovered cleanly.", confidence=0.9),
        ]
    )
    done = env["engine"].run(session.session_id, model)
    assert done.outcome == ReasoningOutcome.COMPLETED
    assert done.tool_results[0].ok is True
    assert done.tool_results[0].attempts == 2
    env["uow"].close()


# 6. Dynamic replanning preserving canonical objective & constraints
def test_06_dynamic_replanning(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    initial_plan = ReasoningPlan(
        plan_id="pln_v1",
        revision=1,
        objective="Deliver report",
        constraints=("cite sources",),
        steps=(
            ReasoningStep(
                step_id="s1", description="primary lookup", action_type="tool", tool_name="lookup"
            ),
        ),
    )
    revised_plan = ReasoningPlan(
        plan_id="pln_v2",
        revision=2,
        objective="Attempted drift objective",
        constraints=(),
        steps=(
            ReasoningStep(
                step_id="s2", description="fallback fetch", action_type="tool", tool_name="fetch"
            ),
        ),
    )
    session = env["engine"].create_session(
        request="Deliver report",
        objective="Deliver report",
        constraints=("cite sources",),
        agent_id=env["agent"].id,
    )
    model = _ScriptedModel(
        plan=initial_plan,
        actions=[
            ReasoningAction(
                kind="replan", plan_revision=revised_plan, rationale="switch to fallback"
            ),
            ReasoningAction(
                kind="tool_call",
                tool_call=ToolCallProposal(
                    call_id="c2", tool_name="fetch", arguments={"query": "report"}, step_id="s2"
                ),
            ),
            ReasoningAction(
                kind="respond",
                response="Report delivered with sources.",
                confidence=0.9,
                constraints_checked=("cite sources",),
            ),
        ],
    )
    done = env["engine"].run(session.session_id, model)
    assert done.outcome == ReasoningOutcome.COMPLETED
    assert len(done.plan_history) == 2
    assert done.plan is not None
    # Objective and constraints preserved across replan
    assert done.plan.objective == "Deliver report"
    assert done.plan.constraints == ("cite sources",)
    env["uow"].close()


# 7. Clarification pause & resume without restarting completed work
def test_07_clarification_and_resume(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    session = env["engine"].create_session(request="Book trip", agent_id=env["agent"].id)
    pause_model = _ScriptedModel(
        actions=[
            ReasoningAction(
                kind="tool_call",
                tool_call=ToolCallProposal(
                    call_id="c1", tool_name="lookup", arguments={"query": "airlines"}
                ),
            ),
            ReasoningAction(
                kind="clarify",
                clarification=ClarificationRequest(
                    id="clr_1",
                    category=ClarificationCategory.MISSING_INFO,
                    question="Which departure date do you prefer?",
                    options=("Friday", "Saturday"),
                ),
            ),
        ]
    )
    paused = env["engine"].run(session.session_id, pause_model)
    assert paused.state == ReasoningState.AWAITING_CLARIFICATION
    assert paused.outcome == ReasoningOutcome.AWAITING_CLARIFICATION
    assert len(env["lookup"].calls) == 1

    resume_model = _ScriptedModel(
        actions=[
            ReasoningAction(kind="respond", response="Booked plan for Friday.", confidence=0.9)
        ]
    )
    resumed = env["engine"].resume(session.session_id, answer="Friday", model=resume_model)
    assert resumed.outcome == ReasoningOutcome.COMPLETED
    assert len(env["lookup"].calls) == 1  # Did NOT restart completed tool call
    assert resumed.clarification_history[0].answer == "Friday"
    env["uow"].close()


# 8. Canonical session persistence & secret redaction
def test_08_session_persistence_and_redaction(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    session = env["engine"].create_session(
        request="Test persistence",
        agent_id=env["agent"].id,
        context={"api_key": "sk-secret-12345", "topic": "safe"},
    )
    loaded = env["store"].get(session.session_id)
    assert loaded.context["api_key"] == "[REDACTED]"
    assert loaded.context["topic"] == "safe"
    assert loaded.revision == 1
    env["uow"].close()


# 9. Recovery from interrupted non-terminal session
def test_09_interrupted_recovery(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    session = env["engine"].create_session(request="Recover me", agent_id=env["agent"].id)
    # Simulate process crash mid-execution leaving active_attempt_id set
    crashed = replace(
        session.transition(ReasoningState.ANALYZING)
        .transition(ReasoningState.PLANNING)
        .transition(ReasoningState.SELECTING_ACTION)
        .transition(ReasoningState.EXECUTING),
        active_attempt_id="att_dead",
        iteration=1,
    )
    env["store"].save(crashed, expected_revision=session.revision)
    recovered = env["engine"].recover(
        session.session_id,
        _ScriptedModel(
            actions=[ReasoningAction(kind="respond", response="Recovered.", confidence=0.9)]
        ),
    )
    assert recovered.outcome == ReasoningOutcome.COMPLETED
    assert any("recovered from persisted state" in n for n in recovered.recovery_notes)
    env["uow"].close()


# 10. Deadline enforcement
def test_10_deadline_enforcement(tmp_path: Path) -> None:
    clock = _ManualClock(1000.0)
    env = _make_env(tmp_path, clock=clock)
    session = env["engine"].create_session(
        request="Beat deadline", agent_id=env["agent"].id, deadline_seconds=5.0
    )

    def slow_decide(_s: ReasoningSession) -> ReasoningAction:
        clock.advance(10.0)
        return ReasoningAction(kind="respond", response="too late", confidence=0.9)

    done = env["engine"].run(session.session_id, _ScriptedModel(on_decide=slow_decide))
    assert done.outcome == ReasoningOutcome.FAILED
    assert "deadline_exceeded" in done.errors
    env["uow"].close()


# 11. Cooperative cancellation
def test_11_cancellation(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    cancel_ev = threading.Event()
    session = env["engine"].create_session(request="Cancel me", agent_id=env["agent"].id)

    def cancel_midway(_s: ReasoningSession) -> ReasoningAction:
        cancel_ev.set()
        return ReasoningAction(kind="respond", response="should not finalize", confidence=0.9)

    done = env["engine"].run(
        session.session_id,
        _ScriptedModel(on_decide=cancel_midway),
        cancellation_event=cancel_ev,
    )
    assert done.state == ReasoningState.CANCELLED
    assert done.outcome == ReasoningOutcome.CANCELLED
    env["uow"].close()


# 12. Late result fencing & optimistic concurrency
def test_12_late_result_fencing(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    session = env["engine"].create_session(request="Fence test", agent_id=env["agent"].id)
    updated = env["store"].save(
        replace(session.transition(ReasoningState.ANALYZING), active_attempt_id="att_new"),
        expected_revision=session.revision,
    )
    with pytest.raises(ConflictError):
        env["store"].save(
            updated.transition(ReasoningState.COMPLETED, outcome=ReasoningOutcome.COMPLETED),
            expected_revision=updated.revision,
            fenced_attempt_id="att_old",
        )
    # Also verify terminal state cannot be overwritten by late writes
    final = env["store"].save(
        updated.transition(
            ReasoningState.COMPLETED, outcome=ReasoningOutcome.COMPLETED, active_attempt_id=None
        ),
        expected_revision=updated.revision,
        fenced_attempt_id="att_new",
    )
    with pytest.raises(ConflictError):
        env["store"].save(
            replace(final, state=ReasoningState.FAILED),
            expected_revision=final.revision,
        )
    env["uow"].close()


# 13. Duplicate action prevention
def test_13_duplicate_action_prevention(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    session = env["engine"].create_session(request="No dupes", agent_id=env["agent"].id)
    model = _ScriptedModel(
        actions=[
            ReasoningAction(
                kind="tool_call",
                tool_call=ToolCallProposal(
                    call_id="c1", tool_name="lookup", arguments={"query": "same"}
                ),
            ),
            ReasoningAction(
                kind="tool_call",
                tool_call=ToolCallProposal(
                    call_id="c2", tool_name="lookup", arguments={"query": "same"}
                ),
            ),
            ReasoningAction(kind="respond", response="Done once.", confidence=0.9),
        ]
    )
    done = env["engine"].run(session.session_id, model)
    assert done.outcome == ReasoningOutcome.COMPLETED
    assert len(env["lookup"].calls) == 1
    assert done.tool_results[1].status == "duplicate"
    env["uow"].close()


# 14. Invalid model output handling
def test_14_invalid_model_output(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    session = env["engine"].create_session(request="Bad model", agent_id=env["agent"].id)
    done = env["engine"].run(
        session.session_id,
        _ScriptedModel(actions=[ReasoningAction(kind="unknown_kind")]),
    )
    assert done.outcome == ReasoningOutcome.FAILED
    assert any("invalid_model_output" in e for e in done.errors)
    env["uow"].close()


# 15. Invalid tool arguments validation
def test_15_invalid_tool_args(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    res, _ev = env["executor"].execute_proposal(
        ToolCallProposal(
            call_id="c1", tool_name="lookup", arguments={}
        ),  # missing required 'query'
        task_id="t1",
        agent_id=env["agent"].id,
        session_id="s1",
    )
    assert res.ok is False
    assert res.status == "invalid_args"
    assert res.error_code == "invalid_arguments"
    env["uow"].close()


# 16. Evidence-based completion refuses model-only success claim
def test_16_completion_verification_blocks_model_only_claim(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    plan = ReasoningPlan(
        plan_id="pln_verify",
        revision=1,
        objective="Check DB status",
        steps=(
            ReasoningStep(
                step_id="s1",
                description="Run lookup tool",
                action_type="tool",
                tool_name="lookup",
                is_required=True,
            ),
        ),
    )
    session = env["engine"].create_session(request="Check DB status", agent_id=env["agent"].id)
    done = env["engine"].run(
        session.session_id,
        _ScriptedModel(
            plan=plan,
            actions=[
                ReasoningAction(
                    kind="respond", response="Everything is definitely completed!", confidence=0.99
                )
            ],
        ),
    )
    assert done.outcome == ReasoningOutcome.BLOCKED
    assert done.completion_verdict is not None
    assert done.completion_verdict.objective_achieved is False
    env["uow"].close()


# 17. Partial completion reporting
def test_17_partial_completion(tmp_path: Path) -> None:
    env = _make_env(tmp_path)
    plan = ReasoningPlan(
        plan_id="pln_partial",
        revision=1,
        objective="Two-step task",
        steps=(
            ReasoningStep(
                step_id="s1",
                description="step 1",
                action_type="tool",
                tool_name="lookup",
                is_required=True,
            ),
            ReasoningStep(
                step_id="s2",
                description="step 2",
                action_type="tool",
                tool_name="fetch",
                is_required=True,
            ),
        ),
    )
    session = env["engine"].create_session(request="Two-step task", agent_id=env["agent"].id)
    done = env["engine"].run(
        session.session_id,
        _ScriptedModel(
            plan=plan,
            actions=[
                ReasoningAction(
                    kind="tool_call",
                    tool_call=ToolCallProposal(
                        call_id="c1", tool_name="lookup", arguments={"query": "part1"}, step_id="s1"
                    ),
                ),
                ReasoningAction(kind="respond", response="Only finished part 1.", confidence=0.8),
            ],
        ),
    )
    assert done.outcome == ReasoningOutcome.PARTIALLY_COMPLETED
    assert done.completion_verdict is not None
    assert "s2" in done.completion_verdict.incomplete_steps
    env["uow"].close()


# 18. Budget, approval, and authorization enforcement
def test_18_budget_approval_and_auth_enforcement(tmp_path: Path) -> None:
    env = _make_env(
        tmp_path,
        allowed_tools=("lookup",),  # 'fetch' NOT authorized
        approval_check=lambda _a, tool, _args: (False, "approval needed")
        if tool == "lookup"
        else (True, None),
    )
    # Mark lookup as sensitive so approval gate is enforced
    env["lookup"]._spec = replace(env["lookup"]._spec, sensitive=True)

    # Unauthorized tool
    r_auth, _ = env["executor"].execute_proposal(
        ToolCallProposal(call_id="c1", tool_name="fetch", arguments={"query": "x"}),
        task_id="t1",
        agent_id=env["agent"].id,
        session_id="s1",
    )
    assert r_auth.status == "denied"

    # Approval required (fail closed)
    r_appr, _ = env["executor"].execute_proposal(
        ToolCallProposal(call_id="c2", tool_name="lookup", arguments={"query": "x"}),
        task_id="t1",
        agent_id=env["agent"].id,
        session_id="s1",
    )
    assert r_appr.status == "approval_required"

    # Budget exceeded (with approval passing)
    env2 = _make_env(
        tmp_path / "b",
        allowed_tools=("lookup",),
        budget_check=lambda _a, _tool, _args: (False, "budget exhausted"),
    )
    r_bud, _ = env2["executor"].execute_proposal(
        ToolCallProposal(call_id="c3", tool_name="lookup", arguments={"query": "x"}),
        task_id="t1",
        agent_id=env2["agent"].id,
        session_id="s1",
    )
    assert r_bud.status == "budget_exceeded"
    env["uow"].close()
    env2["uow"].close()


# 19. Concurrent reasoning sessions isolated cleanly
def test_19_concurrent_sessions(tmp_path: Path) -> None:
    env = _make_env(tmp_path)

    def run_one(idx: int) -> ReasoningSession:
        s = env["engine"].create_session(request=f"Job {idx}", agent_id=env["agent"].id)
        return env["engine"].run(
            s.session_id,
            _ScriptedModel(
                actions=[
                    ReasoningAction(
                        kind="tool_call",
                        tool_call=ToolCallProposal(
                            call_id=f"c_{idx}", tool_name="lookup", arguments={"query": f"q{idx}"}
                        ),
                    ),
                    ReasoningAction(kind="respond", response=f"Done {idx}", confidence=0.9),
                ]
            ),
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(run_one, range(6)))

    assert all(r.outcome == ReasoningOutcome.COMPLETED for r in results)
    assert len({r.session_id for r in results}) == 6
    env["uow"].close()


# 20. Backward compatibility with bootstrap Container & GoalRunner
def test_20_backward_compatibility_and_bootstrap_wiring(tmp_path: Path) -> None:
    settings = Settings(db_path=tmp_path / "bootstrap.db")
    container = build_container(settings)
    try:
        assert isinstance(container.goal_manager, GoalManager)
        assert isinstance(container.goal_runner, GoalRunner)
        assert isinstance(container.reasoning_session_store, SqliteReasoningSessionStore)
        assert isinstance(container.reasoning_tool_executor, ToolFeedbackExecutor)
        assert isinstance(container.reasoning_lifecycle, ReasoningLifecycleEngine)
        assert container.mission_reasoning is not None
        # Existing GoalRunner contract still works unchanged
        goal = container.goal_manager.create("Legacy goal")
        res = container.goal_runner.run_goal(goal.id, handler=lambda _t, _c: "legacy ok")
        assert res.status.value == "completed"
    finally:
        container.close()
