"""Regression coverage for reasoning JSON contracts and canonical budget settlement."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.errors import ProviderTimeoutError, ProviderUnavailableError
from agent_core.providers.base import ModelResponse, ModelUsage
from agent_core.providers.config import ProviderConfig, RetryPolicy
from agent_core.providers.intelligence import BudgetLedger
from agent_core.providers.mock import MockProvider, MockScriptEntry
from agent_core.providers.registry import ProviderRegistry
from agent_core.providers.router import ModelRouter
from agent_core.reasoning import ModelRouterDecisionModel, ReasoningSession
from agent_core.reasoning.model_adapter import _system_prompt

_ALLOWED_KINDS = "['block', 'clarify', 'fail', 'replan', 'respond', 'tool_call']"


def _session() -> ReasoningSession:
    return ReasoningSession(
        session_id="rsn_json_contract",
        task_id="tsk_json_contract",
        agent_id="agt_json_contract",
        original_request="Test JSON contract",
        objective="Test JSON contract",
    )


@pytest.mark.parametrize("mode", ["plan", "decide"])
def test_mode_prompt_contains_explicit_json_schema(mode: str) -> None:
    prompt = _system_prompt(mode)
    assert "Return exactly one JSON object" in prompt
    if mode == "plan":
        assert '"steps"' in prompt
        assert '"step_id":"string"' in prompt
        assert '"description":"string"' in prompt
        assert "non-empty" in prompt
    else:
        assert '"kind"' in prompt
        assert _ALLOWED_KINDS in prompt
        for required in (
            '"tool_call":{"tool_name":"string"',
            '"arguments":{}',
            '"response"',
            '"clarification":{"question":"string"}',
            '"plan_revision":{"steps":[{"step_id":"string"',
            '"error"',
            '"rationale"',
        ):
            assert required in prompt


def test_reasoning_adapter_enables_structured_output_when_requested() -> None:
    class CaptureRouter:
        budget_ledger = None

        def __init__(self) -> None:
            self.requests: list[Any] = []

        def generate(self, request: Any) -> Any:
            self.requests.append(request)
            content = (
                "{}" if request.metadata["mode"] == "plan" else '{"kind":"respond","response":"ok"}'
            )
            return SimpleNamespace(
                response=ModelResponse(
                    request_id=request.request_id,
                    provider="mock",
                    model="mock-fast",
                    content=content,
                )
            )

    router = CaptureRouter()
    adapter = ModelRouterDecisionModel(router, require_json_output=True)  # type: ignore[arg-type]
    adapter.build_plan(_session())
    adapter.decide_next(_session())
    assert [request.requirements.structured_output for request in router.requests] == [True, True]
    assert "required plan JSON schema" in router.requests[0].system
    assert _ALLOWED_KINDS in router.requests[1].system


def test_two_reasoning_calls_are_settled_once_with_provider_usage(tmp_path: Path) -> None:
    class UsageReportingMockProvider(MockProvider):
        def __init__(self) -> None:
            super().__init__(
                script=[
                    MockScriptEntry(content="{}"),
                    MockScriptEntry(content='{"kind":"respond","response":"finished"}'),
                ]
            )
            self._reported_usage = [
                ModelUsage(input_tokens=170, output_tokens=255),
                ModelUsage(input_tokens=171, output_tokens=171),
            ]

        def generate(self, request: Any) -> ModelResponse:
            response = super().generate(request)
            return replace(response, usage=self._reported_usage.pop(0))

    provider = UsageReportingMockProvider()
    providers = ProviderRegistry()
    providers.register(
        provider,
        ProviderConfig(name="mock", kind="mock", default_model="mock-fast"),
    )
    container = build_container(
        Settings(
            db_path=Path(tmp_path) / "reasoning-budget.db",
            model_provider="mock",
            model="mock-fast",
            model_max_retries=0,
        ),
        provider_registry=providers,
    )
    try:
        assert container.reasoning_service is not None
        assert container.router is not None
        assert container.budget_ledger is not None
        decision_model = ModelRouterDecisionModel(
            container.router,
            budget_ledger=container.budget_ledger,
            require_json_output=True,
        )
        session = container.reasoning_service.create_session(
            request="Return a short completion",
            agent_id="agt_budget_once",
            auto_start=True,
            model=decision_model,
        )
        assert session.final_response == "finished"
        usage = container.budget_ledger.snapshot()
        assert usage.settled_requests == 2
        assert usage.used_input_tokens == 341
        assert usage.used_output_tokens == 426
        assert usage.used_tokens == 767
        assert usage.unknown_cost_requests == 0
    finally:
        container.close()


def test_router_owned_timeout_reservation_is_uncertain_not_double_settled() -> None:
    ledger = BudgetLedger()
    provider = MockProvider(
        script=[
            ProviderTimeoutError(
                "provider timed out",
                provider="mock",
                upstream_status=503,
                upstream_code="UNAVAILABLE",
            )
        ]
    )
    providers = ProviderRegistry()
    providers.register(
        provider,
        ProviderConfig(name="mock", kind="mock", default_model="mock-fast", max_retries=0),
    )
    router = ModelRouter(
        providers,
        default_provider="mock",
        default_model="mock-fast",
        retry_policy=RetryPolicy(max_attempts=1),
        budget_ledger=ledger,
    )
    adapter = ModelRouterDecisionModel(router, budget_ledger=ledger)
    with pytest.raises(ProviderTimeoutError) as raised:
        adapter.decide_next(_session())
    assert "upstream_status=503" in str(raised.value)
    assert "upstream_code=UNAVAILABLE" in str(raised.value)
    snapshot = ledger.snapshot()
    assert snapshot.uncertain_requests == 1
    assert snapshot.released_requests == 0
    assert snapshot.settled_requests == 0


def test_provider_error_summary_keeps_safe_upstream_fields_only() -> None:
    class FailingRouter:
        budget_ledger = None

        def generate(self, _request: Any) -> Any:
            raise ProviderUnavailableError(
                "provider unavailable; key=AIzaSyDUMMYSECRET",
                provider="mock",
                upstream_status=503,
                upstream_code="RESOURCE_EXHAUSTED",
                details={"api_key": "AIzaSyDUMMYSECRET"},
            )

    adapter = ModelRouterDecisionModel(FailingRouter())  # type: ignore[arg-type]
    with pytest.raises(ProviderUnavailableError) as raised:
        adapter.decide_next(_session())
    summary = str(raised.value)
    assert "upstream_status=503" in summary
    assert "upstream_code=RESOURCE_EXHAUSTED" in summary
    assert "AIzaSyDUMMYSECRET" not in summary
    assert "api_key" not in raised.value.details
