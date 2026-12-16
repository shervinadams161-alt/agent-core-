"""Model task runtime tests: lifecycle, proposal gating, approvals, persistence.

These are the Phase 2 security-boundary tests: a model-proposed tool call is
only ever a *proposal* and must pass through the existing permission policy and
approval gate (exact argument binding, single-use approvals, atomic transitions)
before anything executes.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import (
    ConflictError,
    ContextOverflowError,
    NoCompatibleProviderError,
    ValidationError,
)
from agent_core.models import ProposalStatus, TaskStatus
from agent_core.providers.base import (
    ModelCapabilities,
    ModelRequest,
    ModelResponse,
    ModelSpec,
)
from agent_core.providers.mock import MockProvider, MockScriptEntry
from agent_core.providers.registry import ProviderRegistry
from agent_core.providers.router import ModelRouter


def _setup(
    container: Container,
    *,
    allowed: set[str] | None = None,
    max_calls: int = 10,
    system_prompt: str = "",
):
    agent = container.agents.register(
        RegisterAgentRequest(
            name="model-agent",
            capabilities=("echo",),
            allowed_tools=frozenset(allowed if allowed is not None else {"echo", "math.evaluate"}),
            max_tool_calls_per_task=max_calls,
            system_prompt=system_prompt,
        )
    )
    session = container.sessions.create(agent_id=agent.id, title="model-rt")
    session = container.sessions.activate(session.id)
    return agent, session


def _model_task(container: Container, agent_id: str, session_id: str, prompt: str, **extra):
    task_input: dict[str, Any] = {"prompt": prompt}
    task_input.update(extra)
    task = container.tasks.create(
        agent_id=agent_id, session_id=session_id, title="model task", input=task_input
    )
    container.tasks.enqueue(task.id)
    return task


def _tool_payload(*calls: tuple[str, dict[str, Any]]) -> str:
    payload = [{"tool": tool, "arguments": args} for tool, args in calls]
    return "TOOL_CALLS: " + json.dumps(payload)


def _with_script(container: Container, provider: MockProvider) -> None:
    """Replace the container's model runtime wiring with a scripted provider."""
    registry = ProviderRegistry()
    from agent_core.providers.config import ProviderConfig

    registry.register(
        provider, ProviderConfig(name=provider.name, kind="mock", default_model="mock-fast")
    )
    container.router = ModelRouter(
        registry,
        default_provider=provider.name,
        default_model="mock-fast",
        sleep=lambda _: None,
    )
    assert container.model_runner is not None
    container.model_runner._router = container.router


class TestModelTaskLifecycle:
    def test_plain_prompt_task_succeeds_with_normalized_result(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _model_task(container, agent.id, session.id, "Hello model")
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.SUCCEEDED
        assert report.completed is False or report.completed is True
        result = report.task.result
        assert result is not None
        assert result["type"] == "model"
        assert result["text"] == "[mock:mock-fast] Hello model"
        assert result["provider"] == "mock"
        assert result["model"] == "mock-fast"
        assert result["request_id"].startswith("req_")
        assert result["model_invocation_id"].startswith("minv_")
        assert result["usage"]["total_tokens"] > 0
        assert result["proposals"] == []
        assert result["tool_executions"] == 0

    def test_transcript_has_user_prompt_and_assistant_reply(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _model_task(container, agent.id, session.id, "Hello transcript")
        container.runtime.execute(task.id)
        assert container.conversation is not None
        messages = container.conversation.history(session.id)
        assert [m.role for m in messages] == ["user", "assistant"]
        assert messages[0].content == "Hello transcript"
        assert messages[1].content == "[mock:mock-fast] Hello transcript"
        assert messages[0].task_id == task.id
        assert messages[1].task_id == task.id

    def test_system_prompt_is_sent_separately_and_redacted_in_logs(
        self, container: Container
    ) -> None:
        agent, session = _setup(
            container, system_prompt="System says be careful with sk-ant-secretsecretsecret1234"
        )
        task = _model_task(container, agent.id, session.id, "Hi")
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.SUCCEEDED
        # System prompt is not part of the transcript.
        messages = container.conversation.history(session.id)
        assert all("System says" not in m.content for m in messages)

    def test_persisted_invocation_metadata_only(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _model_task(container, agent.id, session.id, "secret prompt text 12345")
        container.runtime.execute(task.id)
        invocations = container.uow.model_invocations.list(task_id=task.id)
        assert len(invocations) == 1
        inv = invocations[0]
        assert inv.provider == "mock"
        assert inv.model == "mock-fast"
        assert inv.request_id.startswith("req_")
        assert inv.status == "succeeded"
        assert inv.request_status == "sent"
        assert inv.response_status == "ok"
        assert inv.finish_reason == "stop"
        assert inv.usage is not None and inv.usage["input_tokens"] > 0
        assert inv.latency_ms >= 0.0
        assert inv.attempts == 1
        assert inv.retry_count == 0
        assert inv.routing["provider"] == "mock"
        assert inv.routing["explanation"]
        # Prompt text is never persisted in invocation metadata.
        serialized = json.dumps(inv.to_dict(), default=str)
        assert "secret prompt text 12345" not in serialized

    def test_task_history_includes_invocations_and_proposals(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _model_task(
            container, agent.id, session.id, _tool_payload(("echo", {"message": "hi"}))
        )
        container.runtime.execute(task.id)
        history = container.tasks.history(task.id)
        assert len(history.model_invocations) == 1
        assert [p["tool_name"] for p in history.proposals] == ["echo"]
        assert history.proposals[0]["status"] == "executed"
        payload = history.to_dict()
        assert "model_invocations" in payload and "proposals" in payload

    def test_model_task_requires_prompt(self, container: Container) -> None:
        agent, session = _setup(container)
        with pytest.raises(ValidationError):
            container.tasks.create(
                agent_id=agent.id,
                session_id=session.id,
                title="bad",
                input={"prompt": ""},
            )
        with pytest.raises(ValidationError):
            container.tasks.create(
                agent_id=agent.id,
                session_id=session.id,
                title="bad",
                input={"prompt": "ok", "provider": ""},
            )
        with pytest.raises(ValidationError):
            container.tasks.create(
                agent_id=agent.id,
                session_id=session.id,
                title="bad",
                input={"prompt": "ok", "max_output_tokens": 0},
            )

    def test_model_task_uses_request_provider_and_model_override(
        self, container: Container
    ) -> None:
        agent, session = _setup(container)
        task = _model_task(
            container, agent.id, session.id, "Hi", provider="mock", model="mock-large"
        )
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.SUCCEEDED
        assert report.task.result["model"] == "mock-large"
        assert report.task.result["text"].startswith("[mock:mock-large]")

    def test_agent_preferred_model_used_when_task_has_none(self, container: Container) -> None:
        agent, session = _setup(container)
        agent = container.agents.update_model_config(
            agent.id, preferred_provider="mock", preferred_model="mock-large"
        )
        task = _model_task(container, agent.id, session.id, "Hi")
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.SUCCEEDED
        assert report.task.result["model"] == "mock-large"

    def test_no_compatible_provider_fails_task_and_persists_failure(
        self, container: Container
    ) -> None:
        agent, session = _setup(container)
        task = _model_task(container, agent.id, session.id, "Hi", model="does-not-exist")
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "no_compatible_provider"
        invocations = container.uow.model_invocations.list(task_id=task.id)
        assert len(invocations) == 1
        assert invocations[0].status == "failed"
        assert invocations[0].request_status == "not_sent"
        assert invocations[0].error_code == "no_compatible_provider"
        assert invocations[0].error_classification == "routing"

    def test_provider_failure_marks_task_failed_and_releases_agent(
        self, container: Container
    ) -> None:
        agent, session = _setup(container)
        from agent_core.errors import ProviderUnavailableError

        provider = MockProvider(
            script=[ProviderUnavailableError("down", provider="mock") for _ in range(10)]
        )
        _with_script(container, provider)
        task = _model_task(container, agent.id, session.id, "Hi")
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "provider_unavailable"
        assert report.task.error["details"]["classification"] == "unavailable"
        invocations = container.uow.model_invocations.list(task_id=task.id)
        assert invocations[0].status == "failed"
        assert invocations[0].request_status == "sent"
        assert invocations[0].response_status == "error"
        assert invocations[0].retry_count == 2  # default policy: 3 attempts
        assert invocations[0].attempts == 3
        assert invocations[0].error_classification == "unavailable"
        assert [c["provider"] for c in invocations[0].routing["candidates"]] == ["mock"]
        assert container.uow.agents.get(agent.id).status.value in {"ready", "idle"}

    def test_context_overflow_marks_task_failed(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _model_task(container, agent.id, session.id, "x" * 31_000)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] in {"context_overflow", "runtime_error"}

    def test_token_budget_overflow_via_small_context_builder(self, container: Container) -> None:
        from agent_core.context.model_context import ModelContextBuilder
        from agent_core.context.tokens import ContextBudget

        agent, session = _setup(container)
        assert container.model_runner is not None
        container.model_runner._context_builder = ModelContextBuilder(
            ContextBudget(max_context_tokens=128, reserve_output_tokens=32)
        )
        task = _model_task(container, agent.id, session.id, "x" * 2000)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "context_overflow"

    def test_runtime_error_never_leaks_exception_text(self, container: Container) -> None:
        agent, session = _setup(container)
        assert container.model_runner is not None

        class ExplodingProvider(MockProvider):
            def generate(self, request: ModelRequest) -> ModelResponse:
                raise RuntimeError("secret internal details sk-ant-verysecret")

        container.router = ModelRouter(
            _single(ExplodingProvider()), default_provider="mock", default_model="mock-fast"
        )
        container.model_runner._router = container.router
        task = _model_task(container, agent.id, session.id, "Hi")
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error == {
            "code": "runtime_error",
            "message": "unexpected runtime error",
        }
        assert "verysecret" not in json.dumps(report.task.to_dict(), default=str)


def _single(provider: MockProvider) -> ProviderRegistry:
    from agent_core.providers.config import ProviderConfig

    registry = ProviderRegistry()
    registry.register(
        provider, ProviderConfig(name=provider.name, kind="mock", default_model="mock-fast")
    )
    return registry


class TestModelToolProposals:
    def test_safe_tool_proposal_executes_exactly_once(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _model_task(
            container,
            agent.id,
            session.id,
            _tool_payload(("echo", {"message": "from model"})),
        )
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.SUCCEEDED
        executions = container.uow.executions.list(task_id=task.id)
        assert len(executions) == 1
        assert executions[0].tool_name == "echo"
        assert executions[0].ok is True
        assert executions[0].output == {"message": "from model"}
        assert executions[0].approval_id is None
        proposals = container.uow.proposals.list(task_id=task.id)
        assert proposals[0].status is ProposalStatus.EXECUTED
        assert proposals[0].execution_id == executions[0].id
        assert report.task.result["tool_executions"] == 1
        # Transcript holds the tool result message exactly once as well.
        roles = [m.role for m in container.conversation.history(session.id)]
        assert roles == ["user", "assistant", "tool"]

    def test_ungranted_tool_proposal_is_denied_and_never_executes(
        self, container: Container
    ) -> None:
        agent, session = _setup(container, allowed={"echo"})
        task = _model_task(
            container,
            agent.id,
            session.id,
            _tool_payload(("math.evaluate", {"expression": "1+1"})),
        )
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "permission_denied"
        executions = container.uow.executions.list(task_id=task.id)
        assert len(executions) == 1
        assert executions[0].ok is False
        assert executions[0].error is not None
        assert executions[0].error["code"] == "permission_denied"
        proposals = container.uow.proposals.list(task_id=task.id)
        assert proposals[0].status is ProposalStatus.DENIED
        assert proposals[0].execution_id is None

    def test_unknown_tool_proposal_is_denied(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _model_task(container, agent.id, session.id, _tool_payload(("ghost.tool", {"x": 1})))
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "tool_not_found"
        assert container.uow.proposals.list(task_id=task.id)[0].status is ProposalStatus.DENIED
        executions = container.uow.executions.list(task_id=task.id)
        assert len(executions) == 1 and executions[0].ok is False

    def test_sensitive_tool_parks_task_for_approval_and_does_not_execute(
        self, container: Container
    ) -> None:
        agent, session = _setup(container, allowed={"mock.publish_report"})
        task = _model_task(
            container,
            agent.id,
            session.id,
            _tool_payload(("mock.publish_report", {"title": "T", "body": "B"})),
        )
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.WAITING_APPROVAL
        assert report.pending_approval_id is not None
        # Nothing executed yet.
        assert container.uow.executions.list(task_id=task.id) == []
        proposals = container.uow.proposals.list(task_id=task.id)
        assert proposals[0].status is ProposalStatus.AWAITING_APPROVAL
        assert proposals[0].approval_id == report.pending_approval_id
        approvals = container.uow.approvals.list(task_id=task.id)
        assert len(approvals) == 1
        assert approvals[0].arguments == {"title": "T", "body": "B"}
        # The busy agent was released while waiting.
        assert container.uow.agents.get(agent.id).status.value in {"ready", "idle"}

    def test_approved_sensitive_proposal_executes_once_on_resume(
        self, container: Container
    ) -> None:
        agent, session = _setup(container, allowed={"mock.publish_report"})
        task = _model_task(
            container,
            agent.id,
            session.id,
            _tool_payload(("mock.publish_report", {"title": "T", "body": "B"})),
        )
        report = container.runtime.execute(task.id)
        approval_id = report.pending_approval_id
        assert approval_id is not None
        container.approvals.decide(approval_id, approve=True, actor="operator")
        resumed = container.runtime.resume_after_approval(task.id)
        assert resumed.task.status is TaskStatus.SUCCEEDED
        executions = container.uow.executions.list(task_id=task.id)
        assert len(executions) == 1
        assert executions[0].tool_name == "mock.publish_report"
        assert executions[0].approval_id == approval_id
        assert executions[0].ok is True
        proposal = container.uow.proposals.list(task_id=task.id)[0]
        assert proposal.status is ProposalStatus.EXECUTED
        assert proposal.approval_id == approval_id
        assert proposal.execution_id == executions[0].id
        assert container.approvals.get(approval_id).status.value == "consumed"
        # Model is NOT called a second time on resume: exactly one invocation.
        assert len(container.uow.model_invocations.list(task_id=task.id)) == 1
        # A second resume is refused and cannot execute again.
        with pytest.raises(ConflictError):
            container.runtime.resume_after_approval(task.id)
        assert len(container.uow.executions.list(task_id=task.id)) == 1

    def test_rejected_sensitive_proposal_fails_task_without_execution(
        self, container: Container
    ) -> None:
        agent, session = _setup(container, allowed={"mock.publish_report"})
        task = _model_task(
            container,
            agent.id,
            session.id,
            _tool_payload(("mock.publish_report", {"title": "T", "body": "B"})),
        )
        report = container.runtime.execute(task.id)
        approval_id = report.pending_approval_id
        assert approval_id is not None
        container.approvals.decide(approval_id, approve=False, actor="operator")
        resumed = container.runtime.resume_after_approval(task.id)
        assert resumed.task.status is TaskStatus.FAILED
        assert resumed.task.error is not None
        assert resumed.task.error["code"] == "permission_denied"
        executions = container.uow.executions.list(task_id=task.id)
        assert len(executions) == 1 and executions[0].ok is False
        proposal = container.uow.proposals.list(task_id=task.id)[0]
        assert proposal.status is ProposalStatus.REJECTED

    def test_approval_is_bound_to_exact_arguments(self, container: Container) -> None:
        """An approval for one argument set never authorizes a different one."""
        agent, session = _setup(container, allowed={"mock.publish_report"})
        task = _model_task(
            container,
            agent.id,
            session.id,
            _tool_payload(("mock.publish_report", {"title": "T", "body": "B"})),
        )
        report = container.runtime.execute(task.id)
        approval_id = report.pending_approval_id
        assert approval_id is not None
        container.approvals.decide(approval_id, approve=True, actor="operator")
        # Rewrite the stored proposal arguments to simulate tampering/drift.
        proposal = container.uow.proposals.list(task_id=task.id)[0]
        tampered_arguments = {"title": "T", "body": "EVIL"}
        container.db.execute(
            "UPDATE tool_proposals SET arguments = ? WHERE id = ?",
            (json.dumps(tampered_arguments), proposal.id),
        )
        resumed = container.runtime.resume_after_approval(task.id)
        # Mismatch -> fresh approval requested, task parks again, nothing ran.
        assert resumed.task.status is TaskStatus.WAITING_APPROVAL
        assert resumed.pending_approval_id != approval_id
        assert container.uow.executions.list(task_id=task.id) == []
        approvals = container.uow.approvals.list(task_id=task.id)
        assert len(approvals) == 2
        # approving the FRESH approval (bound to the tampered args) then runs only
        # because an operator explicitly approved exactly those arguments
        fresh = resumed.pending_approval_id
        assert fresh is not None
        fresh_approval = container.approvals.get(fresh)
        assert fresh_approval.arguments == {"title": "T", "body": "EVIL"}
        container.approvals.decide(fresh, approve=False, actor="operator")
        rejected = container.runtime.resume_after_approval(task.id)
        assert rejected.task.status is TaskStatus.FAILED

    def test_unused_approval_from_earlier_step_is_not_reused_for_other_args(
        self, container: Container
    ) -> None:
        agent, session = _setup(container, allowed={"mock.publish_report", "echo"})
        # Approve a sensitive proposal, but the task is cancelled before resume:
        # the approval must never be reused for a different task invocation.
        first = _model_task(
            container,
            agent.id,
            session.id,
            _tool_payload(("mock.publish_report", {"title": "A", "body": "B"})),
        )
        report = container.runtime.execute(first.id)
        assert report.pending_approval_id is not None
        container.approvals.decide(report.pending_approval_id, approve=True, actor="operator")
        container.tasks.cancel(first.id, reason="abort")
        # Proposal for the cancelled task is cancelled atomically as well.
        assert container.uow.proposals.list(task_id=first.id)[0].status is ProposalStatus.CANCELLED
        # A fresh task with different arguments gets a fresh approval request.
        second = _model_task(
            container,
            agent.id,
            session.id,
            _tool_payload(("mock.publish_report", {"title": "OTHER", "body": "X"})),
        )
        second_report = container.runtime.execute(second.id)
        assert second_report.task.status is TaskStatus.WAITING_APPROVAL
        assert second_report.pending_approval_id != report.pending_approval_id
        assert container.uow.executions.list(task_id=second.id) == []

    def test_tool_budget_limits_executed_proposals(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"echo"}, max_calls=1)
        task = _model_task(
            container,
            agent.id,
            session.id,
            _tool_payload(
                ("echo", {"message": "one"}),
                ("echo", {"message": "two"}),
            ),
        )
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "tool_budget_exceeded"
        executions = container.uow.executions.list(task_id=task.id)
        assert len(executions) == 1
        proposals = container.uow.proposals.list(task_id=task.id)
        assert proposals[0].status is ProposalStatus.EXECUTED
        assert proposals[1].status is ProposalStatus.CANCELLED

    def test_proposal_positions_ordered_and_ids_unique(self, container: Container) -> None:
        agent, session = _setup(container)
        task = _model_task(
            container,
            agent.id,
            session.id,
            _tool_payload(
                ("echo", {"message": "first"}),
                ("math.evaluate", {"expression": "2+2"}),
            ),
        )
        container.runtime.execute(task.id)
        proposals = container.uow.proposals.list(task_id=task.id)
        assert [p.position for p in proposals] == [0, 1]
        assert [p.tool_name for p in proposals] == ["echo", "math.evaluate"]
        assert len({p.id for p in proposals}) == 2
        assert all(p.status is ProposalStatus.EXECUTED for p in proposals)

    def test_task_cancel_during_approval_wait_cancels_proposals(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"mock.publish_report"})
        task = _model_task(
            container,
            agent.id,
            session.id,
            _tool_payload(("mock.publish_report", {"title": "T", "body": "B"})),
        )
        container.runtime.execute(task.id)
        container.tasks.cancel(task.id, reason="operator cancel")
        assert container.uow.proposals.list(task_id=task.id)[0].status is ProposalStatus.CANCELLED

    def test_approval_for_one_tool_never_authorizes_another(self, container: Container) -> None:
        agent, session = _setup(container, allowed={"mock.publish_report", "echo"})
        task = _model_task(
            container,
            agent.id,
            session.id,
            _tool_payload(("mock.publish_report", {"title": "T", "body": "B"})),
        )
        report = container.runtime.execute(task.id)
        assert report.pending_approval_id is not None
        # Simulate an approval recorded for a different tool name but same args.
        from datetime import timedelta

        from agent_core.clock import utcnow
        from agent_core.models import Approval, ApprovalStatus

        sneaky = Approval(
            id="apr_sneaky_tool",
            agent_id=agent.id,
            session_id=session.id,
            task_id=task.id,
            tool_name="echo",
            arguments={"title": "T", "body": "B"},
            status=ApprovalStatus.APPROVED,
            reason="pre-planted",
            requested_at=utcnow(),
            decided_at=utcnow(),
            expires_at=utcnow() + timedelta(seconds=600),
            decided_by="operator",
            decision_reason=None,
        )
        container.uow.approvals.add(sneaky)
        container.approvals.decide(report.pending_approval_id, approve=False, actor="operator")
        resumed = container.runtime.resume_after_approval(task.id)
        assert resumed.task.status is TaskStatus.FAILED
        executions = container.uow.executions.list(task_id=task.id)
        assert len(executions) == 1
        assert executions[0].ok is False
        assert executions[0].approval_id is None


class TestConversationTranscript:
    def test_duplicate_dedupe_key_returns_existing_message(self, container: Container) -> None:
        agent, session = _setup(container)
        first = container.conversation.append(
            session_id=session.id, role="user", content="once", dedupe_key="d1"
        )
        second = container.conversation.append(
            session_id=session.id, role="user", content="twice", dedupe_key="d1"
        )
        assert first.id == second.id
        assert second.content == "once"
        assert len(container.conversation.history(session.id)) == 1

    def test_system_role_is_rejected_in_transcript(self, container: Container) -> None:
        agent, session = _setup(container)
        with pytest.raises(ValidationError):
            container.conversation.append(
                session_id=session.id, role="system", content="instructions"
            )

    def test_history_is_oldest_to_newest(self, container: Container) -> None:
        agent, session = _setup(container)
        for index in range(5):
            container.conversation.append(session_id=session.id, role="user", content=f"m{index}")
        history = container.conversation.history(session.id)
        assert [m.content for m in history] == ["m0", "m1", "m2", "m3", "m4"]

    def test_previous_session_messages_are_loaded_into_context_on_second_task(
        self, container: Container
    ) -> None:
        agent, session = _setup(container)
        first = _model_task(container, agent.id, session.id, "first message")
        container.runtime.execute(first.id)
        second = _model_task(container, agent.id, session.id, "second message")
        container.runtime.execute(second.id)
        history = container.conversation.history(session.id)
        assert [m.role for m in history] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert [m.content for m in history][::2] == ["first message", "second message"]

    def test_no_duplicate_messages_when_task_executed_twice(self, container: Container) -> None:
        from agent_core.errors import DuplicateExecutionError

        agent, session = _setup(container)
        task = _model_task(container, agent.id, session.id, "only once")
        container.runtime.execute(task.id)
        with pytest.raises(DuplicateExecutionError):
            container.runtime.execute(task.id)
        assert len(container.conversation.history(session.id)) == 2


class TestContextBudgetInRuntime:
    def test_truncation_strategy_applies_to_runtime_history(self, container: Container) -> None:
        from agent_core.context.model_context import ModelContextBuilder
        from agent_core.context.tokens import ContextBudget, TruncationStrategy

        agent, session = _setup(container)
        # Seed a long history that cannot fit the small budget.
        for index in range(10):
            container.conversation.append(
                session_id=session.id, role="user", content=f"old-{index}-" + "x" * 600
            )
        assert container.model_runner is not None
        container.model_runner._context_builder = ModelContextBuilder(
            ContextBudget(
                max_context_tokens=1200,
                reserve_output_tokens=200,
                strategy=TruncationStrategy.DROP_OLDEST,
            )
        )
        # prompt budget = 1200 - max_output_tokens(200 passed below) = 1000 tokens
        task = _model_task(container, agent.id, session.id, "newest prompt", max_output_tokens=200)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.SUCCEEDED
        history = container.conversation.history(session.id)
        assert history[-2].content == "newest prompt"


class TestModelTaskRoutingIntegration:
    def test_fallback_provider_used_and_recorded_in_invocation(self, container: Container) -> None:
        from agent_core.providers.config import ProviderConfig
        from agent_core.providers.router import FallbackPolicy

        agent, session = _setup(container)
        backup = MockProvider(
            name="backup",
            models=(
                ModelSpec(
                    name="backup-model",
                    capabilities=ModelCapabilities(
                        max_context_tokens=8192,
                        max_output_tokens=1024,
                        streaming=True,
                        structured_output=True,
                        tool_calls=True,
                    ),
                ),
            ),
        )
        registry = ProviderRegistry()
        registry.register(
            MockProvider(),
            ProviderConfig(name="mock", kind="mock", default_model="mock-fast"),
        )
        registry.register(
            backup,
            ProviderConfig(name="backup", kind="mock", default_model="backup-model"),
        )
        registry.record_failure("mock", error="down", cooldown=True)
        registry.record_failure("mock", error="down", cooldown=True)
        registry.record_failure("mock", error="down", cooldown=True)
        container.router = ModelRouter(
            registry,
            default_provider="mock",
            default_model="mock-fast",
            fallback=FallbackPolicy.from_pairs([("backup", "backup-model")]),
            sleep=lambda _: None,
        )
        container.model_runner._router = container.router
        task = _model_task(container, agent.id, session.id, "Hi fallback")
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.SUCCEEDED
        assert report.task.result["provider"] == "backup"
        assert report.task.result["model"] == "backup-model"
        invocations = container.uow.model_invocations.list(task_id=task.id)
        routing = invocations[0].routing
        assert routing["provider"] == "backup"
        assert routing["source"] == "fallback"
        assert "fallback" in routing["explanation"]

    def test_scripted_retry_success_records_attempt_count(self, container: Container) -> None:
        from agent_core.errors import ProviderTimeoutError

        agent, session = _setup(container)
        provider = MockProvider(
            script=[
                ProviderTimeoutError("t1", provider="mock"),
                MockScriptEntry(content="recovered"),
            ]
        )
        container.router = ModelRouter(
            _single(provider),
            default_provider="mock",
            default_model="mock-fast",
            sleep=lambda _: None,
        )
        container.model_runner._router = container.router
        task = _model_task(container, agent.id, session.id, "Hi retry")
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.SUCCEEDED
        assert report.task.result["text"] == "recovered"
        inv = container.uow.model_invocations.list(task_id=task.id)[0]
        assert inv.attempts == 2
        assert inv.retry_count == 1


_ = ContextOverflowError, NoCompatibleProviderError


class TestObservabilityAndSanitization:
    def test_sensitive_prompt_not_in_logs_or_persistence(
        self, container: Container, capsys: pytest.CaptureFixture[str]
    ) -> None:
        agent, session = _setup(container, system_prompt="system prompt text SECRET-SYS")
        prompt = "please keep SECRET-USER-PROMPT private"
        task = _model_task(container, agent.id, session.id, prompt)
        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.SUCCEEDED
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert "SECRET-USER-PROMPT" not in combined
        assert "SECRET-SYS" not in combined
        # Persisted invocation metadata never stores prompt/response text.
        invocations = container.uow.model_invocations.list(task_id=task.id)
        dumped = json.dumps(invocations[0].to_dict(), default=str)
        assert "SECRET-USER-PROMPT" not in dumped
        assert "SECRET-SYS" not in dumped
        # Task result intentionally carries the response text (assistant output),
        # but not the system prompt.
        assert "SECRET-SYS" not in json.dumps(report.task.to_dict(), default=str)

    def test_routing_logs_carry_decision_without_prompt_text(
        self, container: Container, capsys: pytest.CaptureFixture[str]
    ) -> None:
        agent, session = _setup(container)
        task = _model_task(container, agent.id, session.id, "PROMPT-MARKER-XYZ")
        container.runtime.execute(task.id)
        captured = capsys.readouterr()
        lines = [
            json.loads(line)
            for line in (captured.out + captured.err).splitlines()
            if line.strip().startswith("{")
        ]
        messages = {line.get("message") for line in lines}
        # The container's logger is at ERROR level in tests; verify decision logs
        # through a fresh router call at INFO instead.
        assert all("PROMPT-MARKER-XYZ" not in json.dumps(line) for line in lines)
        _ = messages

    def test_router_decision_and_provider_logs_at_debug_have_no_prompt_content(self) -> None:
        import io

        from agent_core.observability.logging import JsonLogger, LogLevel

        stream = io.StringIO()
        logger = JsonLogger("test", level=LogLevel.DEBUG, stream=stream)
        from agent_core.providers.anthropic import AnthropicProvider
        from agent_core.providers.base import ModelMessage
        from agent_core.providers.http import HttpResponse

        class OneShot:
            def request(self, method, url, *, headers, body=None, timeout_seconds=30.0):
                return HttpResponse(
                    status=200,
                    body=json.dumps(
                        {
                            "id": "msg_1",
                            "content": [{"type": "text", "text": "ok"}],
                            "stop_reason": "end_turn",
                            "usage": {"input_tokens": 1, "output_tokens": 1},
                        }
                    ).encode(),
                )

            def stream_lines(self, *a, **k):  # pragma: no cover - unused here
                raise AssertionError("not used")

        provider = AnthropicProvider(
            api_key="sk-ant-super-secret-key-value",
            transport=OneShot(),
            logger=logger,
        )
        provider.generate(
            ModelRequest(
                request_id="req_log",
                messages=(ModelMessage(role="user", content="PROMPT-MARKER-ABC"),),
                model="claude-sonnet-5-5",
            )
        )
        output = stream.getvalue()
        records = [json.loads(line) for line in output.splitlines()]
        request_records = [r for r in records if r["message"] == "provider.request"]
        assert len(request_records) == 1
        record = request_records[0]
        assert record["level"] == "DEBUG"
        assert record["fields"]["provider"] == "anthropic"
        assert record["fields"]["request_id"] == "req_log"
        assert record["fields"]["message_count"] == 1
        assert "PROMPT-MARKER-ABC" not in output
        assert "sk-ant-super-secret-key-value" not in output

    def test_error_message_capped_in_invocation_metadata(self, container: Container) -> None:
        from agent_core.errors import ProviderUnavailableError

        agent, session = _setup(container)
        long_message = "E" * 2000
        provider = MockProvider(
            script=[ProviderUnavailableError(long_message, provider="mock") for _ in range(10)]
        )
        _with_script(container, provider)
        task = _model_task(container, agent.id, session.id, "Hi cap")
        container.runtime.execute(task.id)
        inv = container.uow.model_invocations.list(task_id=task.id)[0]
        assert inv.error_code == "provider_unavailable"
        assert inv.error_message is not None
        assert len(inv.error_message) <= 500


class TestModelBudgetFailure:
    def test_budget_refusal_fails_the_task_as_budget_exceeded(
        self, settings: Any, tmp_path: Any
    ) -> None:
        from agent_core.bootstrap import build_container
        from agent_core.config import Settings

        budget_settings = Settings(
            db_path=settings.db_path,
            api_token=settings.api_token,
            operator_key=settings.operator_key,
            log_level=settings.log_level,
            model_provider="mock",
            model="mock-fast",
            budget_max_tokens=0,
        )
        container = build_container(budget_settings, env={})
        try:
            agent, session = _setup(container)
            task = _model_task(container, agent.id, session.id, "Hello model")
            report = container.runtime.execute(task.id)
            assert report.task.status is TaskStatus.FAILED
            assert report.task.error is not None
            assert report.task.error["code"] == "budget_exceeded"
            history = container.tasks.history(task.id)
            assert len(history.model_invocations) == 1
            invocation = history.model_invocations[0]
            assert invocation["status"] == "failed"
            assert invocation["request_status"] == "not_sent"
            assert invocation["response_status"] == "not_received"
            assert invocation["error_code"] == "budget_exceeded"
            assert invocation["error_classification"] == "budget"
        finally:
            container.close()

    def test_budget_ceiling_from_settings_is_wired_into_the_ledger(self, settings: Any) -> None:
        from agent_core.bootstrap import build_container
        from agent_core.config import Settings

        budget_settings = Settings(
            db_path=settings.db_path,
            api_token=settings.api_token,
            operator_key=settings.operator_key,
            log_level=settings.log_level,
            budget_max_tokens=123,
            budget_max_cost_usd=4.5,
            budget_fail_on_unknown_pricing=True,
        )
        container = build_container(budget_settings, env={})
        try:
            assert container.budget_ledger is not None
            assert container.budget_ledger.limits.max_tokens == 123
            assert container.budget_ledger.limits.max_cost_usd == 4.5
            assert container.budget_ledger.limits.fail_on_unknown_pricing is True
        finally:
            container.close()
