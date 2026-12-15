"""Provider contract, registry, mock provider and retry policy tests."""

from __future__ import annotations

import threading

import pytest

from agent_core.clock import ManualClock, utcnow
from agent_core.errors import (
    ConfigError,
    ConflictError,
    ProviderAuthenticationError,
    ProviderError,
    ProviderInvalidResponseError,
    ProviderNotFoundError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from agent_core.models import (
    Approval,
    ApprovalStatus,
    ModelInvocation,
    ProposalStatus,
    ToolExecution,
    ToolProposal,
)
from agent_core.providers.base import (
    ModelCapabilities,
    ModelMessage,
    ModelProvider,
    ModelRequest,
    ModelRequirements,
    ModelResponse,
    ModelUsage,
    StreamChunk,
    ToolCallProposal,
    ToolDefinition,
    estimate_tokens,
)
from agent_core.providers.config import ProviderConfig, RetryPolicy
from agent_core.providers.mock import MockProvider, MockScriptEntry
from agent_core.providers.registry import ProviderRegistry
from agent_core.providers.retry import is_retryable, run_with_retries


def _mock_config(name: str = "mock", **overrides) -> ProviderConfig:
    values = {
        "name": name,
        "kind": "mock",
        "default_model": "mock-fast",
    }
    values.update(overrides)
    return ProviderConfig(**values)


def _request(**overrides) -> ModelRequest:
    values = {
        "request_id": "req_test",
        "messages": (ModelMessage(role="user", content="hello"),),
        "model": "mock-fast",
    }
    values.update(overrides)
    return ModelRequest(**values)


class TestContracts:
    def test_mock_provider_satisfies_model_provider_protocol(self) -> None:
        provider = MockProvider()
        assert isinstance(provider, ModelProvider)
        assert provider.models()
        assert provider.capabilities("mock-fast") is not None
        assert provider.capabilities("does-not-exist") is None

    def test_capabilities_supports_and_missing(self) -> None:
        caps = ModelCapabilities(
            max_context_tokens=1000,
            max_output_tokens=100,
            streaming=True,
            structured_output=True,
            tool_calls=True,
        )
        assert caps.supports(ModelRequirements(streaming=True, tool_calls=True)) is True
        assert caps.supports(ModelRequirements(min_context_tokens=1001)) is False
        assert caps.missing(ModelRequirements(min_output_tokens=200)) == ["max_output_tokens"]

        limited = ModelCapabilities(max_context_tokens=10, max_output_tokens=10)
        missing = limited.missing(
            ModelRequirements(streaming=True, structured_output=True, tool_calls=True)
        )
        assert missing == ["streaming", "structured_output", "tool_calls"]

    def test_estimate_tokens_is_deterministic(self) -> None:
        assert estimate_tokens("") == 0
        assert estimate_tokens("abcd") == 1
        assert estimate_tokens("a" * 400) == 100
        assert estimate_tokens("hello") == estimate_tokens("hello")

    def test_model_request_estimation_includes_system_messages_and_tools(self) -> None:
        request = ModelRequest(
            request_id="r",
            messages=(ModelMessage(role="user", content="hello world"),),
            system="system text",
            tools=(ToolDefinition(name="echo", description="d", input_schema={"type": "object"}),),
        )
        estimated = request.estimated_input_tokens()
        assert estimated > 10

    def test_request_with_route_returns_pinned_copy(self) -> None:
        request = _request()
        routed = request.with_route("mock", "mock-large")
        assert routed.provider == "mock" and routed.model == "mock-large"
        assert request.provider is None and request.model == "mock-fast"

    def test_usage_totals(self) -> None:
        usage = ModelUsage(input_tokens=10, output_tokens=5, estimated_cost_usd=0.01)
        assert usage.total_tokens == 15
        assert usage.to_dict()["estimated_cost_usd"] == 0.01

    def test_response_and_stream_chunk_serialize(self) -> None:
        response = ModelResponse(
            request_id="r",
            provider="mock",
            model="mock-fast",
            content="hi",
            tool_call_proposals=(ToolCallProposal(id="c1", tool_name="echo", arguments={}),),
            usage=ModelUsage(input_tokens=1, output_tokens=1),
        )
        payload = response.to_dict()
        assert payload["tool_call_proposals"][0]["tool_name"] == "echo"
        assert payload["usage"]["total_tokens"] == 2
        chunk = StreamChunk(done=True, response=response)
        assert chunk.response is response


class TestMockProviderDeterminism:
    def test_echoes_last_user_message_with_model_prefix(self) -> None:
        provider = MockProvider()
        response = provider.generate(_request())
        assert response.content == "[mock:mock-fast] hello"
        assert response.provider == "mock"
        assert response.model == "mock-fast"
        assert response.finish_reason == "stop"

    def test_same_request_same_response_twice(self) -> None:
        provider = MockProvider()
        first = provider.generate(_request())
        second = provider.generate(_request())
        assert first.content == second.content
        assert first.usage.input_tokens == second.usage.input_tokens

    def test_tool_calls_payload_becomes_structured_proposals(self) -> None:
        provider = MockProvider()
        content = 'TOOL_CALLS: [{"tool": "echo", "arguments": {"message": "hi"}}]'
        response = provider.generate(
            ModelRequest(
                request_id="r",
                messages=(ModelMessage(role="user", content=content),),
                model="mock-fast",
            )
        )
        assert response.finish_reason == "tool_calls"
        assert len(response.tool_call_proposals) == 1
        proposal = response.tool_call_proposals[0]
        assert proposal.tool_name == "echo"
        assert proposal.arguments == {"message": "hi"}

    def test_tool_calls_payload_is_not_parsed_for_model_without_tools(self) -> None:
        provider = MockProvider()
        content = 'TOOL_CALLS: [{"tool": "echo", "arguments": {}}]'
        response = provider.generate(
            ModelRequest(
                request_id="r",
                messages=(ModelMessage(role="user", content=content),),
                model="mock-basic",
            )
        )
        assert response.tool_call_proposals == ()
        assert response.content.startswith("[mock:mock-basic]")

    def test_structured_json_output_for_capable_model(self) -> None:
        provider = MockProvider()
        response = provider.generate(
            ModelRequest(
                request_id="r",
                messages=(ModelMessage(role="user", content='JSON: {"answer": 42}'),),
                model="mock-fast",
            )
        )
        assert response.content == '{"answer": 42}'

    def test_usage_estimation_includes_cost_metadata_only_when_configured(self) -> None:
        provider = MockProvider()
        priced = provider.generate(_request(model="mock-fast"))
        free = provider.generate(_request(model="mock-basic"))
        assert priced.usage.estimated_cost_usd is not None
        assert free.usage.estimated_cost_usd is None

    def test_scripted_errors_and_responses(self) -> None:
        provider = MockProvider(
            script=[
                ProviderRateLimitError("slow down", provider="mock"),
                MockScriptEntry(content="scripted answer"),
            ]
        )
        with pytest.raises(ProviderRateLimitError):
            provider.generate(_request())
        second = provider.generate(_request())
        assert second.content == "scripted answer"

    def test_unknown_model_is_invalid_response(self) -> None:
        provider = MockProvider()
        with pytest.raises(ProviderInvalidResponseError):
            provider.generate(_request(model="nope"))

    def test_credential_requirement_can_be_enforced(self) -> None:
        provider = MockProvider(require_credentials=True, api_key=None)
        with pytest.raises(ProviderAuthenticationError):
            provider.generate(_request())
        configured = MockProvider(require_credentials=True, api_key="secret")
        assert configured.generate(_request()).content

    def test_streaming_yields_deltas_and_final_response(self) -> None:
        provider = MockProvider()
        request = _request(
            messages=(ModelMessage(role="user", content="x" * 50),),
        )
        chunks = list(provider.stream(request))
        assert chunks[-1].done is True
        assert chunks[-1].response is not None
        assert chunks[-1].response.streamed is True
        text = "".join(c.delta for c in chunks if not c.done)
        assert text == chunks[-1].response.content
        assert len([c for c in chunks if not c.done]) > 1

    def test_tool_calls_survive_streaming(self) -> None:
        provider = MockProvider()
        content = 'TOOL_CALLS: [{"tool": "time.now", "arguments": {}}]'
        chunks = list(
            provider.stream(
                ModelRequest(
                    request_id="r",
                    messages=(ModelMessage(role="user", content=content),),
                    model="mock-fast",
                )
            )
        )
        final = chunks[-1].response
        assert final is not None
        assert final.tool_call_proposals[0].tool_name == "time.now"


class TestRegistryAndHealth:
    def test_register_get_and_duplicate(self) -> None:
        registry = ProviderRegistry()
        provider = MockProvider()
        registry.register(provider, _mock_config())
        assert registry.has("mock") is True
        assert registry.get("mock") is provider
        assert registry.names() == ["mock"]
        with pytest.raises(ConflictError):
            registry.register(MockProvider(), _mock_config())

    def test_unknown_provider_raises_not_found(self) -> None:
        registry = ProviderRegistry()
        with pytest.raises(ProviderNotFoundError):
            registry.get("missing")

    def test_name_mismatch_between_instance_and_config(self) -> None:
        registry = ProviderRegistry()
        with pytest.raises(ConfigError):
            registry.register(MockProvider(name="mock"), _mock_config(name="other"))

    def test_health_lifecycle_with_manual_clock(self) -> None:
        clock = ManualClock()
        registry = ProviderRegistry(clock=clock)
        registry.register(MockProvider(), _mock_config(failure_threshold=2, cooldown_seconds=60))
        initial = registry.health("mock")
        assert initial.status == "unknown"
        assert initial.available is True
        registry.record_success("mock", latency_ms=12.5)
        healthy = registry.health("mock")
        assert healthy.status == "healthy"
        assert healthy.last_latency_ms == 12.5
        registry.record_failure("mock", error="boom", cooldown=True)
        degraded = registry.health("mock")
        assert degraded.status == "degraded"
        assert degraded.available is True
        registry.record_failure("mock", error="boom again", cooldown=True)
        unavailable = registry.health("mock")
        assert unavailable.status == "unavailable"
        assert unavailable.available is False
        assert unavailable.unavailable_reason == "cooldown_after_failures"
        clock.advance(61)
        recovered = registry.health("mock")
        assert recovered.status == "degraded"
        assert recovered.available is True
        registry.reset_health("mock")
        assert registry.health("mock").status == "unknown"
        registry.record_success("mock")
        assert registry.health("mock").status == "healthy"

    def test_disabled_provider_is_unavailable(self) -> None:
        registry = ProviderRegistry()
        registry.register(MockProvider(), _mock_config(enabled=False))
        health = registry.health("mock")
        assert health.status == "disabled"
        assert health.available is False
        assert registry.is_available("mock") is False

    def test_provider_missing_credentials_is_unavailable_for_real_kinds(self) -> None:
        registry = ProviderRegistry()
        registry.register(
            MockProvider(),
            ProviderConfig(name="mock", kind="anthropic", base_url="https://example.invalid"),
        )
        health = registry.health("mock")
        assert health.status == "credentials_missing"
        assert health.available is False

    def test_health_is_thread_safe(self) -> None:
        registry = ProviderRegistry()
        registry.register(MockProvider(), _mock_config(failure_threshold=100))
        barrier = threading.Barrier(8)

        def worker() -> None:
            barrier.wait()
            for _ in range(50):
                registry.record_failure("mock", error="x")

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert registry.health("mock").consecutive_failures == 400


class TestProviderConfigValidation:
    def test_valid_config(self) -> None:
        config = _mock_config()
        config.validate()
        assert config.to_public_dict()["api_key_configured"] is False

    @pytest.mark.parametrize(
        "overrides",
        [
            {"name": ""},
            {"kind": "unknown-kind"},
            {"kind": "anthropic", "base_url": None},
            {"base_url": "ftp://example.invalid"},
            {"timeout_seconds": 0},
            {"timeout_seconds": 1000},
            {"max_output_tokens": 0},
            {"max_retries": -1},
            {"max_retries": 11},
            {"failure_threshold": 0},
            {"cooldown_seconds": -1},
        ],
    )
    def test_invalid_configs_raise_config_error(self, overrides: dict) -> None:
        with pytest.raises(ConfigError):
            _mock_config(**overrides).validate()

    def test_public_dict_never_contains_api_key(self) -> None:
        config = ProviderConfig(
            name="anthropic",
            kind="anthropic",
            base_url="https://api.example.com",
            api_key="super-secret-key-value",
        )
        public = config.to_public_dict()
        assert "api_key" not in public
        assert public["api_key_configured"] is True
        assert "super-secret-key-value" not in str(public)


class TestRetryPolicy:
    def test_delay_is_exponential_and_bounded(self) -> None:
        policy = RetryPolicy(max_attempts=5, base_delay_seconds=1.0, max_delay_seconds=3.0)
        assert policy.delay_for(0) == 0.0
        assert policy.delay_for(1) == 1.0
        assert policy.delay_for(2) == 2.0
        assert policy.delay_for(3) == 3.0
        assert policy.delay_for(10) == 3.0

    def test_retryable_classification(self) -> None:
        assert is_retryable(ProviderRateLimitError("x")) is True
        assert is_retryable(ProviderTimeoutError("x")) is True
        assert is_retryable(ProviderUnavailableError("x")) is True
        assert is_retryable(ProviderAuthenticationError("x")) is False
        assert is_retryable(ValueError("x")) is False

    def test_bounded_retries_then_success(self) -> None:
        attempts: list[int] = []
        sleeps: list[float] = []

        def operation() -> str:
            attempts.append(1)
            if len(attempts) < 3:
                raise ProviderUnavailableError("down")
            return "ok"

        result, outcome = run_with_retries(
            operation,
            policy=RetryPolicy(max_attempts=5, base_delay_seconds=0.5, max_delay_seconds=2),
            idempotent=True,
            sleep=sleeps.append,
        )
        assert result == "ok"
        assert outcome.attempts == 3
        assert outcome.retries == 2
        assert sleeps == [0.5, 1.0]

    def test_exhausted_retries_raise_last_normalized_error(self) -> None:
        calls: list[int] = []

        def operation() -> str:
            calls.append(1)
            raise ProviderRateLimitError("limited", retry_after_seconds=0.1)

        with pytest.raises(ProviderRateLimitError) as info:
            run_with_retries(
                operation,
                policy=RetryPolicy(max_attempts=3, base_delay_seconds=0.2),
                idempotent=True,
                sleep=lambda _: None,
            )
        assert len(calls) == 3
        assert info.value.details["classification"] == "rate_limit"

    def test_non_retryable_error_is_not_retried(self) -> None:
        calls: list[int] = []

        def operation() -> str:
            calls.append(1)
            raise ProviderAuthenticationError("bad key")

        with pytest.raises(ProviderAuthenticationError):
            run_with_retries(
                operation,
                policy=RetryPolicy(max_attempts=5),
                idempotent=True,
                sleep=lambda _: None,
            )
        assert len(calls) == 1

    def test_non_idempotent_operation_runs_exactly_once(self) -> None:
        calls: list[int] = []

        def operation() -> str:
            calls.append(1)
            raise ProviderUnavailableError("down")

        with pytest.raises(ProviderUnavailableError):
            run_with_retries(
                operation,
                policy=RetryPolicy(max_attempts=5),
                idempotent=False,
                sleep=lambda _: None,
            )
        assert len(calls) == 1

    def test_retry_after_header_sets_minimum_delay(self) -> None:
        sleeps: list[float] = []
        calls: list[int] = []

        def operation() -> str:
            calls.append(1)
            if len(calls) == 1:
                raise ProviderRateLimitError("limited", retry_after_seconds=1.5)
            return "ok"

        run_with_retries(
            operation,
            policy=RetryPolicy(max_attempts=3, base_delay_seconds=0.1, max_delay_seconds=5),
            idempotent=True,
            sleep=sleeps.append,
        )
        assert sleeps == [1.5]

    def test_on_retry_hook_is_called(self) -> None:
        events: list[tuple[int, float]] = []
        calls: list[int] = []

        def operation() -> str:
            calls.append(1)
            if len(calls) < 2:
                raise ProviderTimeoutError("t")
            return "ok"

        run_with_retries(
            operation,
            policy=RetryPolicy(max_attempts=2, base_delay_seconds=0.3),
            idempotent=True,
            sleep=lambda _: None,
            on_retry=lambda attempt, delay, exc: events.append((attempt, delay)),
        )
        assert events == [(1, 0.3)]

    def test_error_hierarchy_is_normalized(self) -> None:
        error = ProviderRateLimitError(
            "limited", provider="p", upstream_code="rate_limit", upstream_status=429
        )
        assert isinstance(error, ProviderError)
        assert error.details["provider"] == "p"
        assert error.details["classification"] == "rate_limit"
        assert error.details["upstream_status"] == 429

    def test_model_domain_dataclasses_round_trip(self) -> None:
        proposal = ToolProposal(
            id="prp_1",
            task_id="tsk_1",
            session_id="ses_1",
            agent_id="agt_1",
            model_invocation_id="minv_1",
            position=0,
            tool_name="echo",
            arguments={"message": "hi"},
            status=ProposalStatus.PENDING,
            approval_id=None,
            execution_id=None,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        assert proposal.to_dict()["status"] == "pending"
        invocation = ModelInvocation(
            id="minv_1",
            request_id="req_1",
            task_id="tsk_1",
            session_id="ses_1",
            agent_id="agt_1",
            provider="mock",
            model="mock-fast",
            status="succeeded",
            request_status="sent",
            response_status="ok",
            finish_reason="stop",
            provider_request_id=None,
            usage={"input_tokens": 1},
            latency_ms=1.0,
            attempts=1,
            retry_count=0,
            error_code=None,
            error_classification=None,
            error_message=None,
            routing={},
            streamed=False,
            created_at=utcnow(),
        )
        assert invocation.to_dict()["provider"] == "mock"
        # keep unused imports referenced for the type checker
        _ = (Approval, ApprovalStatus, ToolExecution)
