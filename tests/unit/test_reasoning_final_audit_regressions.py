"""Regression tests for defects discovered during the final Priority 1 audit."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.errors import ProviderTimeoutError, ValidationError
from agent_core.providers.intelligence import BudgetLedger, BudgetLimits
from agent_core.reasoning import (
    ModelRouterDecisionModel,
    ReasoningAction,
    ReasoningOutcome,
    ReasoningSession,
    ReasoningState,
    ToolCallProposal,
)
from agent_core.tools.base import RiskLevel, Tool, ToolContext, ToolResult, ToolSpec


class _TimeoutRouter:
    """Minimal router stub raising ProviderTimeoutError."""

    def generate(self, request: Any, *, trace: Any = None) -> Any:
        raise ProviderTimeoutError("upstream timed out", provider="mock")


class _SensitiveTool(Tool):
    def __init__(self, name: str = "danger_op") -> None:
        self._spec = ToolSpec(
            name=name,
            description="Sensitive operation",
            input_schema={
                "type": "object",
                "properties": {"target": {"type": "string"}},
                "required": ["target"],
            },
            sensitive=True,
            risk=RiskLevel.HIGH,
        )
        self.calls: list[dict[str, Any]] = []

    @property
    def spec(self) -> ToolSpec:
        return self._spec

    def execute(self, arguments: dict[str, Any], context: ToolContext) -> ToolResult:
        self.calls.append(dict(arguments))
        return ToolResult.success({"done": arguments["target"]})


class _SingleToolModel:
    def __init__(self, tool_name: str, args: dict[str, Any]) -> None:
        self._tool_name = tool_name
        self._args = args
        self.decide_calls = 0

    def build_plan(self, session: ReasoningSession) -> None:
        return None

    def decide_next(self, session: ReasoningSession) -> ReasoningAction:
        self.decide_calls += 1
        return ReasoningAction(
            kind="tool_call",
            tool_call=ToolCallProposal(
                call_id=f"c_{self.decide_calls}",
                tool_name=self._tool_name,
                arguments=self._args,
            ),
        )


def test_provider_timeout_marks_budget_reservation_uncertain() -> None:
    budget = BudgetLedger(BudgetLimits(max_tokens=10_000))
    adapter = ModelRouterDecisionModel(_TimeoutRouter(), budget_ledger=budget)  # type: ignore[arg-type]
    session = ReasoningSession(
        session_id="rsn_to",
        task_id="tsk_to",
        agent_id="agt_to",
        original_request="trigger timeout",
        objective="trigger timeout",
    )
    with pytest.raises(ProviderTimeoutError):
        adapter.decide_next(session)
    snap = budget.snapshot()
    assert snap.uncertain_requests == 1
    assert snap.released_requests == 0


def test_unapproved_sensitive_tool_pauses_loop_in_awaiting_approval(tmp_path: Path) -> None:
    container = build_container(Settings(db_path=tmp_path / "p1.db", operator_key="op"))
    try:
        tool = _SensitiveTool("danger_op")
        container.registry.register(tool)
        agent = container.agents.register(
            RegisterAgentRequest(name="a1", allowed_tools=("danger_op",))
        )
        assert container.reasoning_service is not None
        model = _SingleToolModel("danger_op", {"target": "prod"})
        session = container.reasoning_service.create_session(
            request="Run danger op",
            agent_id=agent.id,
            max_iterations=5,
            auto_start=True,
            model=model,
        )
        assert session.state == ReasoningState.AWAITING_APPROVAL
        assert session.outcome == ReasoningOutcome.AWAITING_APPROVAL
        assert session.active_attempt_id is None
        assert model.decide_calls == 1
        assert tool.calls == []
        assert len(session.pending_tool_calls) == 1
        assert session.tool_results[-1].status == "approval_required"
    finally:
        container.close()


def test_submit_approval_decision_checks_pending_id_and_blocks_on_denial(tmp_path: Path) -> None:
    container = build_container(Settings(db_path=tmp_path / "p2.db", operator_key="op"))
    try:
        tool = _SensitiveTool("danger_op")
        container.registry.register(tool)
        agent = container.agents.register(
            RegisterAgentRequest(name="a2", allowed_tools=("danger_op",))
        )
        conv_session = container.sessions.create(agent_id=agent.id, title="audit")
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=conv_session.id,
            title="danger op",
            input={"tool": "danger_op", "arguments": {"target": "prod"}},
        )
        ap_pending = container.approvals.request(
            task_id=task.id,
            agent_id=agent.id,
            tool_name="danger_op",
            session_id=conv_session.id,
            reason="audit pending",
            arguments={"target": "prod"},
        )
        ap_other = container.approvals.request(
            task_id=task.id,
            agent_id=agent.id,
            tool_name="danger_op",
            session_id=conv_session.id,
            reason="audit other",
            arguments={"target": "staging"},
        )
        assert container.reasoning_service is not None
        session = container.reasoning_service.create_session(
            request="Run danger op",
            agent_id=agent.id,
            task_id=task.id,
        )
        # Put session in AWAITING_APPROVAL bound to ap_pending
        paused = (
            session.transition(ReasoningState.ANALYZING)
            .transition(ReasoningState.PLANNING)
            .transition(ReasoningState.SELECTING_ACTION)
            .transition(ReasoningState.EXECUTING)
            .transition(
                ReasoningState.AWAITING_APPROVAL,
                outcome=ReasoningOutcome.AWAITING_APPROVAL,
                pending_approval_id=ap_pending.id,
            )
        )
        container.reasoning_session_store.save(paused, expected_revision=session.revision)

        # Deciding an unrelated approval for the same (task, agent) must fail
        with pytest.raises(ValidationError):
            container.reasoning_service.submit_approval_decision(
                session.session_id,
                approval_id=ap_other.id,
                approve=True,
                actor="operator",
            )

        # Denying the pending approval transitions session cleanly to BLOCKED
        res = container.reasoning_service.submit_approval_decision(
            session.session_id,
            approval_id=ap_pending.id,
            approve=False,
            actor="operator",
            reason="too risky",
        )
        assert res["approval"]["status"] == "rejected"
        updated = container.reasoning_service.get_session(session.session_id)
        assert updated.state == ReasoningState.BLOCKED
        assert updated.outcome == ReasoningOutcome.BLOCKED
        assert updated.pending_approval_id is None
        assert f"approval_denied:{ap_pending.id}" in updated.errors
        assert ap_pending.id in updated.approval_refs
    finally:
        container.close()
