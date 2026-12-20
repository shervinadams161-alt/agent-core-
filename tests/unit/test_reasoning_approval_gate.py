"""Regression tests verifying fail-closed Approval Gate enforcement in ToolFeedbackExecutor."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_core.agents.service import AgentService, RegisterAgentRequest
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.events.bus import EventBus
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations
from agent_core.persistence.repositories import SqliteUnitOfWork
from agent_core.reasoning import ToolCallProposal, ToolFeedbackExecutor
from agent_core.tools.base import RiskLevel, Tool, ToolContext, ToolResult, ToolSpec
from agent_core.tools.registry import ToolRegistry


class _SensitiveTool(Tool):
    def __init__(
        self,
        name: str = "danger",
        *,
        sensitive: bool = True,
        risk: RiskLevel = RiskLevel.LOW,
    ) -> None:
        self._spec = ToolSpec(
            name=name,
            description=f"Test tool {name}",
            input_schema={
                "type": "object",
                "properties": {"target": {"type": "string"}},
                "required": ["target"],
            },
            sensitive=sensitive,
            risk=risk,
        )
        self.calls: list[dict[str, Any]] = []

    @property
    def spec(self) -> ToolSpec:
        return self._spec

    def execute(self, arguments: dict[str, Any], context: ToolContext) -> ToolResult:
        self.calls.append(dict(arguments))
        return ToolResult.success({"executed": arguments["target"]})


def _setup_registry(
    tmp_path: Path,
    *,
    tool: _SensitiveTool,
    approval_check: Any = None,
):
    db = SqliteDatabase(tmp_path / "approval_gate.db")
    apply_migrations(db)
    uow = SqliteUnitOfWork(db)
    registry = ToolRegistry()
    registry.register(tool)
    agents = AgentService(uow, registry, events=EventBus(uow.events))
    agent = agents.register(
        RegisterAgentRequest(name="gate-agent", allowed_tools=(tool.spec.name,))
    )
    executor = ToolFeedbackExecutor(
        registry,
        agent_service=agents,
        approval_check=approval_check,
    )
    return uow, registry, agent, executor


def test_sensitive_tool_blocked_when_approval_check_is_none(tmp_path: Path) -> None:
    tool = _SensitiveTool("danger", sensitive=True)
    uow, registry, agent, executor = _setup_registry(tmp_path, tool=tool, approval_check=None)
    try:
        grant_calls = 0
        orig_grant = registry._grant_execution

        def _spy_grant(name: str) -> str:
            nonlocal grant_calls
            grant_calls += 1
            return orig_grant(name)

        registry._grant_execution = _spy_grant  # type: ignore[method-assign]

        res, _ev = executor.execute_proposal(
            ToolCallProposal(call_id="c1", tool_name="danger", arguments={"target": "prod"}),
            task_id="tsk_1",
            agent_id=agent.id,
            session_id="ses_1",
        )
        assert res.ok is False
        assert res.status == "approval_required"
        assert res.error_code == "approval_required"
        assert grant_calls == 0
        assert tool.calls == []
    finally:
        uow.close()


def test_high_risk_tool_blocked_when_approval_check_is_none(tmp_path: Path) -> None:
    tool = _SensitiveTool("high_risk_op", sensitive=False, risk=RiskLevel.HIGH)
    uow, _registry, agent, executor = _setup_registry(tmp_path, tool=tool, approval_check=None)
    try:
        res, _ev = executor.execute_proposal(
            ToolCallProposal(call_id="c1", tool_name="high_risk_op", arguments={"target": "db"}),
            task_id="tsk_1",
            agent_id=agent.id,
            session_id="ses_1",
        )
        assert res.ok is False
        assert res.status == "approval_required"
        assert tool.calls == []
    finally:
        uow.close()


def test_sensitive_tool_blocked_on_denial_invalid_proof_and_exception(tmp_path: Path) -> None:
    bad_checks = [
        lambda _a, _t, _args: (False, "denied by policy"),
        lambda _a, _t, _args: "approved",  # invalid non-tuple proof
        lambda _a, _t, _args: (1, "truthy int is not bool"),  # invalid non-bool proof
        lambda _a, _t, _args: (_ for _ in ()).throw(RuntimeError("boom")),  # exception
    ]
    for idx, check in enumerate(bad_checks):
        tool = _SensitiveTool(f"danger_{idx}", sensitive=True)
        uow, _registry, agent, executor = _setup_registry(
            tmp_path / f"case_{idx}", tool=tool, approval_check=check
        )
        try:
            res, _ev = executor.execute_proposal(
                ToolCallProposal(
                    call_id=f"c_{idx}", tool_name=f"danger_{idx}", arguments={"target": "prod"}
                ),
                task_id="tsk_1",
                agent_id=agent.id,
                session_id="ses_1",
            )
            assert res.ok is False, f"case {idx} should fail closed"
            assert res.status == "approval_required"
            assert tool.calls == []
        finally:
            uow.close()


def test_sensitive_tool_executes_only_with_verified_approval(tmp_path: Path) -> None:
    tool = _SensitiveTool("danger", sensitive=True)
    seen: list[tuple[str, str, dict[str, Any]]] = []

    def _approve(agent_id: str, tool_name: str, args: dict[str, Any]) -> tuple[bool, str | None]:
        seen.append((agent_id, tool_name, dict(args)))
        return (args.get("target") == "staging", "apr_verified")

    uow, _registry, agent, executor = _setup_registry(tmp_path, tool=tool, approval_check=_approve)
    try:
        denied, _ = executor.execute_proposal(
            ToolCallProposal(call_id="c1", tool_name="danger", arguments={"target": "prod"}),
            task_id="tsk_1",
            agent_id=agent.id,
            session_id="ses_1",
        )
        assert denied.ok is False
        assert denied.status == "approval_required"
        assert tool.calls == []

        allowed, _ = executor.execute_proposal(
            ToolCallProposal(call_id="c2", tool_name="danger", arguments={"target": "staging"}),
            task_id="tsk_1",
            agent_id=agent.id,
            session_id="ses_1",
        )
        assert allowed.ok is True
        assert allowed.status == "succeeded"
        assert tool.calls == [{"target": "staging"}]
        assert len(seen) == 2
    finally:
        uow.close()


def test_bootstrap_container_wires_fail_closed_canonical_approval_service(tmp_path: Path) -> None:
    container = build_container(Settings(db_path=tmp_path / "boot.db"))
    try:
        assert container.reasoning_tool_executor is not None
        assert container.reasoning_tool_executor.approval_check is not None

        sensitive = _SensitiveTool("deploy_prod", sensitive=True)
        safe = _SensitiveTool("read_status", sensitive=False, risk=RiskLevel.LOW)
        container.registry.register(sensitive)
        container.registry.register(safe)

        agent = container.agents.register(
            RegisterAgentRequest(
                name="deploy-agent",
                allowed_tools=("deploy_prod", "read_status"),
            )
        )
        session = container.sessions.create(agent_id=agent.id, title="deploy-session")
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="Deploy",
            input={"tool": "deploy_prod", "arguments": {"target": "prod"}},
        )

        # 1. Safe (non-approval) tool succeeds without an approval record
        safe_res, _ = container.reasoning_tool_executor.execute_proposal(
            ToolCallProposal(call_id="s1", tool_name="read_status", arguments={"target": "prod"}),
            task_id=task.id,
            agent_id=agent.id,
            session_id=session.id,
        )
        assert safe_res.ok is True
        assert safe.calls == [{"target": "prod"}]

        # 2. Sensitive tool fails closed with no persisted approval
        blocked, _ = container.reasoning_tool_executor.execute_proposal(
            ToolCallProposal(call_id="d1", tool_name="deploy_prod", arguments={"target": "prod"}),
            task_id=task.id,
            agent_id=agent.id,
            session_id=session.id,
        )
        assert blocked.ok is False
        assert blocked.status == "approval_required"
        assert sensitive.calls == []

        # 3. Persisted approval for wrong args still fails closed
        approval = container.approvals.request(
            task_id=task.id,
            agent_id=agent.id,
            session_id=session.id,
            tool_name="deploy_prod",
            arguments={"target": "staging"},
            reason="approved staging only",
        )
        container.approvals.decide(
            approval.id, approve=True, actor="operator", decision_reason="ok staging"
        )
        wrong_args, _ = container.reasoning_tool_executor.execute_proposal(
            ToolCallProposal(call_id="d2", tool_name="deploy_prod", arguments={"target": "prod"}),
            task_id=task.id,
            agent_id=agent.id,
            session_id=session.id,
        )
        assert wrong_args.ok is False
        assert wrong_args.status == "approval_required"
        assert sensitive.calls == []

        # 4. Exact persisted approval allows ONE execution
        exact = container.approvals.request(
            task_id=task.id,
            agent_id=agent.id,
            session_id=session.id,
            tool_name="deploy_prod",
            arguments={"target": "prod"},
            reason="approved prod",
        )
        container.approvals.decide(
            exact.id, approve=True, actor="operator", decision_reason="ok prod"
        )
        ok_res, _ = container.reasoning_tool_executor.execute_proposal(
            ToolCallProposal(call_id="d3", tool_name="deploy_prod", arguments={"target": "prod"}),
            task_id=task.id,
            agent_id=agent.id,
            session_id=session.id,
        )
        assert ok_res.ok is True
        assert sensitive.calls == [{"target": "prod"}]

        # 5. Replay after single-use approval consumption is blocked
        replay, _ = container.reasoning_tool_executor.execute_proposal(
            ToolCallProposal(call_id="d4", tool_name="deploy_prod", arguments={"target": "prod"}),
            task_id=task.id,
            agent_id=agent.id,
            session_id=session.id,
        )
        assert replay.ok is False
        assert replay.status == "approval_required"
        assert len(sensitive.calls) == 1
    finally:
        container.close()
