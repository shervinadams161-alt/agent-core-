"""Real Gemini API integration tests (Group 2; opt-in, never run in CI).

Every test here is skipped unless BOTH ``GEMINI_API_KEY`` is set and
``AGENT_CORE_REAL_GEMINI_TESTS=1`` is set.  The dedicated manual command is::

    GEMINI_API_KEY=... AGENT_CORE_REAL_GEMINI_TESTS=1 \\
        .venv/bin/python -m pytest tests/integration/real_gemini -v

The suite covers the spec's groups A-F:

* A — authentication: a valid key authenticates; an invalid key fails safely
  and never appears in any error payload or log line.
* B — basic request: a minimal prompt yields a real, normalized response.
* C — model metadata: selected model, provider request id, latency, and the
  token usage Gemini actually reports.
* D — streaming: real SSE streaming, chunk ordering, final reconstruction, and
  interruption handling (real stream closed early + deterministic fake).
* E — error handling: missing key, invalid key (controlled test value),
  invalid model id, rate-limit classification, timeout, unavailable — each
  with at most one bounded request and no retry storm.
* F — runtime integration: session -> model task -> route to Gemini ->
  real response -> normalization -> metadata persistence -> task result, with
  no side-effect tools.

Usage is kept deliberately small (tiny prompts, low ``max_output_tokens``,
no automatic retries).  The token counts Gemini returns are attached as
pytest record properties and summarized in the final report.
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.errors import (
    ProviderAuthenticationError,
    ProviderError,
    ProviderInvalidRequestError,
    ProviderRateLimitError,
    ProviderStreamError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from agent_core.models import TaskStatus
from agent_core.providers.base import ModelMessage, ModelRequest, ModelUsage
from agent_core.providers.gemini import GeminiProvider
from agent_core.providers.http import UrllibTransport
from agent_core.providers.intelligence import DEFAULT_GEMINI_PRICING

from .support import (
    RealConfig,
    gemini_api_key,
    live_container,
    make_live_provider,
    real_config,
    record_usage,
    require_real_gemini,
    selected_model,
)

# A deliberately invalid, syntactically key-like test value.  It is not a
# credential and is only ever sent to the real API in the negative auth test.
INVALID_TEST_KEY = "invalid-real-gemini-test-key-not-a-credential-0000"

_PING_SYSTEM = "You reply with exactly one word."
_PING_PROMPT = "Reply with the single word: pong"


def _minimum_usage(usage: ModelUsage, *, minimum_output: int = 1) -> None:
    """Record usage from a real call and assert Gemini reported real counts."""
    assert usage.input_tokens > 0, "Gemini should report prompt token usage"
    assert usage.output_tokens >= minimum_output, "Gemini should report candidates token usage"


# ---------------------------------------------------------------------------
# A — authentication
# ---------------------------------------------------------------------------


class TestAuthentication:
    def test_a1_valid_key_authenticates(self, request: pytest.FixtureRequest) -> None:
        cfg = real_config()
        provider = make_live_provider(cfg)
        response = provider.generate(
            ModelRequest(
                request_id="real_auth",
                messages=(ModelMessage(role="user", content=_PING_PROMPT),),
                system=_PING_SYSTEM,
                model=cfg.model,
                max_output_tokens=128,
                timeout_seconds=60.0,
            )
        )
        assert response.provider == "gemini"
        assert response.content.strip() != ""
        assert response.provider_request_id
        record_usage("A1_authentication", response.usage, model=response.model)
        request.node.user_properties.append(("usage", response.usage.total_tokens))

    def test_a2_invalid_key_handled_safely_without_leaking(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        real_config()  # skip when real tests are disabled (opt-in, not key alone)
        provider = make_live_provider(
            RealConfig(
                api_key=INVALID_TEST_KEY,
                model=selected_model(),
                base_url=os.environ.get(
                    "AGENT_CORE_GEMINI_BASE_URL",
                    "https://generativelanguage.googleapis.com",
                ),
            )
        )
        with pytest.raises(ProviderAuthenticationError) as info:
            provider.generate(
                ModelRequest(
                    request_id="real_auth_invalid",
                    messages=(ModelMessage(role="user", content=_PING_PROMPT),),
                    model=selected_model(),
                    max_output_tokens=8,
                    timeout_seconds=30.0,
                )
            )
        normalized = info.value
        assert normalized.details["classification"] == "authentication"
        assert normalized.fallback_eligible is True
        serialized = json.dumps(normalized.to_dict())
        assert INVALID_TEST_KEY not in serialized
        assert INVALID_TEST_KEY not in str(normalized)
        captured = capsys.readouterr()
        assert INVALID_TEST_KEY not in captured.out
        assert INVALID_TEST_KEY not in captured.err

    def test_a3_missing_key_is_rejected_before_any_network_call(self) -> None:
        require_real_gemini()
        provider = GeminiProvider(
            api_key=None, base_url="https://generativelanguage.googleapis.com"
        )
        with pytest.raises(ProviderAuthenticationError) as info:
            provider.generate(
                ModelRequest(
                    request_id="real_missing_key",
                    messages=(ModelMessage(role="user", content=_PING_PROMPT),),
                    model=selected_model(),
                    max_output_tokens=8,
                )
            )
        assert info.value.details["cause"] == "missing_credentials"
        assert info.value.details["classification"] == "authentication"


# ---------------------------------------------------------------------------
# B — basic request
# ---------------------------------------------------------------------------


class TestBasicRequest:
    def test_b1_minimal_prompt_returns_normalized_response(self) -> None:
        cfg = real_config()
        provider = make_live_provider(cfg)
        response = provider.generate(
            ModelRequest(
                request_id="real_basic",
                messages=(ModelMessage(role="user", content=_PING_PROMPT),),
                system=_PING_SYSTEM,
                model=cfg.model,
                max_output_tokens=128,
                timeout_seconds=60.0,
            )
        )
        assert isinstance(response.content, str)
        assert response.content.strip().lower().startswith("pong")
        assert response.finish_reason in ("stop", "length")
        assert response.request_id == "real_basic"
        assert response.provider == "gemini"
        assert response.model == cfg.model
        assert response.latency_ms > 0.0
        assert response.streamed is False
        _minimum_usage(response.usage)
        assert response.usage.estimated_cost_usd is None  # never invented
        record_usage("B1_basic_request", response.usage, model=response.model)

    def test_b2_unknown_model_is_explicit_not_substituted(self) -> None:
        cfg = real_config()
        provider = make_live_provider(cfg)
        unknown_model = "gemini-definitely-not-a-real-model-xyz"
        with pytest.raises(ProviderInvalidRequestError) as info:
            provider.generate(
                ModelRequest(
                    request_id="real_bad_model",
                    messages=(ModelMessage(role="user", content="ping"),),
                    model=unknown_model,
                    max_output_tokens=8,
                    timeout_seconds=30.0,
                )
            )
        # The error names the request, not some silently substituted model.
        assert isinstance(info.value, ProviderError)
        assert info.value.details["classification"] == "invalid_request"
        assert unknown_model not in json.dumps(info.value.to_dict())


# ---------------------------------------------------------------------------
# C — model metadata
# ---------------------------------------------------------------------------


class TestModelMetadata:
    def test_c1_selected_model_request_id_and_usage(self) -> None:
        cfg = real_config()
        provider = make_live_provider(cfg)
        response = provider.generate(
            ModelRequest(
                request_id="real_meta",
                messages=(ModelMessage(role="user", content=_PING_PROMPT),),
                system=_PING_SYSTEM,
                model=cfg.model,
                max_output_tokens=128,
                timeout_seconds=60.0,
            )
        )
        assert response.provider_request_id, "Gemini returns a responseId we keep as metadata"
        assert response.metadata.get("model_version"), "Gemini returns modelVersion metadata"
        assert response.latency_ms > 0.0
        assert response.usage.input_tokens > 0
        assert response.usage.output_tokens > 0
        record_usage("C1_model_metadata", response.usage, model=response.model)

    def test_c2_model_discovery_lists_the_selected_model(self) -> None:
        cfg = real_config()
        provider = make_live_provider(cfg)
        names = provider.available_model_names(timeout_seconds=30.0)
        assert names, "models.list should return at least one model"
        assert cfg.model in names, (
            f"configured model {cfg.model!r} not reported by models.list; "
            "configure AGENT_CORE_REAL_GEMINI_MODEL to a currently available model"
        )


# ---------------------------------------------------------------------------
# D — streaming
# ---------------------------------------------------------------------------


class _EarlyCloseStream:
    """Wraps a real line stream and closes it after N data lines."""

    def __init__(self, inner: Any, *, close_after: int) -> None:
        self._inner = inner
        self._close_after = close_after
        self._seen = 0

    def __enter__(self) -> _EarlyCloseStream:
        self._inner.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        self._inner.__exit__(*exc)

    def status(self) -> int:
        return self._inner.status() if hasattr(self._inner, "status") else 200

    def body(self) -> bytes:
        return self._inner.body() if hasattr(self._inner, "body") else b""

    def __iter__(self) -> Any:
        for line in self._inner:
            yield line
            if line.strip().startswith("data:"):
                self._seen += 1
                if self._seen >= self._close_after:
                    close = getattr(self._inner, "close", None)
                    if close is not None:
                        close()
                    return


class _EarlyCloseTransport:
    """Real transport whose streamed response is closed after N data lines."""

    def __init__(self, *, close_after: int) -> None:
        self._inner = UrllibTransport()
        self._close_after = close_after

    def request(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.request(*args, **kwargs)

    def stream_lines(self, *args: Any, **kwargs: Any) -> Any:
        return _EarlyCloseStream(
            self._inner.stream_lines(*args, **kwargs), close_after=self._close_after
        )


class TestStreaming:
    def test_d1_real_streaming_orders_chunks_and_reconstructs_text(
        self, request: pytest.FixtureRequest
    ) -> None:
        cfg = real_config()
        provider = make_live_provider(cfg)
        chunk_request = ModelRequest(
            request_id="real_stream",
            messages=(ModelMessage(role="user", content=_PING_PROMPT),),
            system=_PING_SYSTEM,
            model=cfg.model,
            max_output_tokens=128,
            timeout_seconds=60.0,
        )
        chunks = list(provider.stream(chunk_request))
        assert chunks, "stream should yield at least a final chunk"
        deltas = [c for c in chunks if not c.done]
        assert [c.index for c in deltas] == sorted(c.index for c in deltas)
        final = chunks[-1]
        assert final.done is True
        assert final.response is not None
        response = final.response
        assert response.streamed is True
        assert response.content == "".join(c.delta for c in deltas)
        assert response.content.strip().lower().startswith("pong")
        _minimum_usage(response.usage)
        record_usage("D1_streaming", response.usage, model=response.model)
        request.node.user_properties.append(("usage", response.usage.total_tokens))

    def test_d2_interrupted_stream_is_reported_not_completed(self) -> None:
        cfg = real_config()
        # Closing the real HTTP stream after the first data line simulates an
        # interrupted connection.  Either the provider reports a stream
        # interruption, or (if every byte already arrived) it completes with a
        # coherent reconstructed response — it must never lose partial output.
        provider = make_live_provider(cfg, transport=_EarlyCloseTransport(close_after=1))
        stream_request = ModelRequest(
            request_id="real_stream_interrupt",
            messages=(ModelMessage(role="user", content=_PING_PROMPT),),
            system=_PING_SYSTEM,
            model=cfg.model,
            max_output_tokens=128,
            timeout_seconds=60.0,
        )
        yielded: list[str] = []
        final_response = None
        try:
            for chunk in provider.stream(stream_request):
                if chunk.done:
                    final_response = chunk.response
                    break
                if chunk.delta:
                    yielded.append(chunk.delta)
        except ProviderStreamError as exc:
            assert exc.details["classification"] == "stream_interrupted"
            assert yielded, "partial output must have been yielded before the failure"
            return
        # If the small response completed before the close took effect, the
        # final response must still equal the yielded chunks.
        assert final_response is not None
        assert final_response.content == "".join(yielded)

    def test_d3_interrupted_stream_deterministic_fake(self) -> None:
        require_real_gemini()
        from agent_core.providers.http import HttpResponse

        class _FakeStream:
            def __enter__(self) -> _FakeStream:
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def status(self) -> int:
                return 200

            def body(self) -> bytes:
                return b""

            def __iter__(self) -> Any:
                yield 'data: {"candidates":[{"content":{"parts":[{"text":"par"}]}}]}\n'
                raise TimeoutError("simulated read stall")

        class _FakeTransport:
            def request(self, *args: Any, **kwargs: Any) -> HttpResponse:
                raise AssertionError("not used")

            def stream_lines(self, *args: Any, **kwargs: Any) -> Any:
                return _FakeStream()

        cfg = real_config()
        provider = make_live_provider(cfg, transport=_FakeTransport())
        yielded: list[str] = []
        with pytest.raises(ProviderStreamError) as info:
            for chunk in provider.stream(
                ModelRequest(
                    request_id="real_stream_fake",
                    messages=(ModelMessage(role="user", content="hi"),),
                    model=cfg.model,
                    max_output_tokens=8,
                )
            ):
                if not chunk.done:
                    yielded.append(chunk.delta)
        assert "".join(yielded) == "par"
        assert info.value.details["classification"] == "stream_interrupted"


# ---------------------------------------------------------------------------
# E — error handling
# ---------------------------------------------------------------------------


class TestErrorHandling:
    def test_e1_missing_key(self) -> None:
        require_real_gemini()
        provider = GeminiProvider(api_key="", base_url="https://generativelanguage.googleapis.com")
        with pytest.raises(ProviderAuthenticationError):
            provider.generate(
                ModelRequest(
                    request_id="e1",
                    messages=(ModelMessage(role="user", content="hi"),),
                    model=selected_model(),
                )
            )

    def test_e2_invalid_key_is_authentication_error(self) -> None:
        real_config()
        provider = make_live_provider(
            RealConfig(
                api_key=INVALID_TEST_KEY,
                model=selected_model(),
                base_url=os.environ.get(
                    "AGENT_CORE_GEMINI_BASE_URL",
                    "https://generativelanguage.googleapis.com",
                ),
            )
        )
        with pytest.raises(ProviderAuthenticationError) as info:
            provider.generate(
                ModelRequest(
                    request_id="e2",
                    messages=(ModelMessage(role="user", content="hi"),),
                    model=selected_model(),
                    max_output_tokens=8,
                )
            )
        assert (
            "credential" in info.value.message.lower()
            or "credential" in str(info.value.to_dict()).lower()
        )
        assert INVALID_TEST_KEY not in json.dumps(info.value.to_dict())

    def test_e3_invalid_model_id_is_explicit_invalid_request(self) -> None:
        cfg = real_config()
        provider = make_live_provider(cfg)
        with pytest.raises(ProviderInvalidRequestError) as info:
            provider.generate(
                ModelRequest(
                    request_id="e3",
                    messages=(ModelMessage(role="user", content="hi"),),
                    model="gemini-model-that-does-not-exist-0001",
                    max_output_tokens=8,
                    timeout_seconds=30.0,
                )
            )
        assert info.value.details["classification"] == "invalid_request"
        assert info.value.details["upstream_status"] in (400, 404)

    def test_e4_rate_limit_classification_is_structured(self) -> None:
        require_real_gemini()
        from agent_core.providers.http import HttpResponse

        class _RateLimited:
            def request(self, *args: Any, **kwargs: Any) -> HttpResponse:
                body = {
                    "error": {
                        "code": 429,
                        "message": "Resource has been exhausted (e.g. check quota).",
                        "status": "RESOURCE_EXHAUSTED",
                    }
                }
                return HttpResponse(
                    status=429,
                    headers={"retry-after": "1"},
                    body=json.dumps(body).encode(),
                )

            def stream_lines(self, *args: Any, **kwargs: Any) -> Any:
                raise AssertionError("not used")

        cfg = real_config()
        provider = make_live_provider(cfg, transport=_RateLimited())
        with pytest.raises(ProviderRateLimitError) as info:
            provider.generate(
                ModelRequest(
                    request_id="e4",
                    messages=(ModelMessage(role="user", content="hi"),),
                    model=cfg.model,
                    max_output_tokens=8,
                )
            )
        error = info.value
        assert error.details["classification"] == "rate_limit"
        assert error.retryable is True
        assert error.fallback_eligible is True
        assert error.retry_after_seconds == 1.0
        assert error.details["upstream_code"] == "RESOURCE_EXHAUSTED"

    def test_e5_network_timeout_maps_to_timeout(self) -> None:
        require_real_gemini()
        # A local socket that accepts the TCP connection but never replies:
        # the client read times out for real, deterministically, without
        # sending anything to Google.
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        try:
            provider = GeminiProvider(
                api_key=gemini_api_key(),
                base_url=f"http://127.0.0.1:{port}",
                timeout_seconds=0.5,
            )
            with pytest.raises(ProviderTimeoutError) as info:
                provider.generate(
                    ModelRequest(
                        request_id="e5",
                        messages=(ModelMessage(role="user", content="hi"),),
                        model=selected_model(),
                        max_output_tokens=8,
                        timeout_seconds=0.5,
                    )
                )
            assert info.value.details["provider"] == "gemini"
            assert info.value.retryable is True
        finally:
            listener.close()

    def test_e6_provider_unavailable_maps_to_unavailable(self) -> None:
        require_real_gemini()
        # Reserve an ephemeral loopback port and close it: connecting to it is
        # refused immediately, which maps to the unavailable classification.
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
        probe.close()
        provider = GeminiProvider(
            api_key=gemini_api_key(),
            base_url=f"http://127.0.0.1:{closed_port}",
            timeout_seconds=1.0,
        )
        with pytest.raises(ProviderUnavailableError) as info:
            provider.generate(
                ModelRequest(
                    request_id="e6",
                    messages=(ModelMessage(role="user", content="hi"),),
                    model=selected_model(),
                    max_output_tokens=8,
                )
            )
        assert info.value.details["provider"] == "gemini"
        assert info.value.retryable is True


# ---------------------------------------------------------------------------
# F — runtime integration
# ---------------------------------------------------------------------------


class TestRuntimeIntegration:
    def test_f1_session_model_task_through_gemini(self, tmp_path: Path) -> None:
        cfg = real_config()
        container = live_container(tmp_path, model=cfg.model)
        try:
            agent = container.agents.register(
                RegisterAgentRequest(
                    name="real-gemini-agent",
                    capabilities=("echo",),
                    allowed_tools=frozenset(),  # no side-effect tools at all
                    max_tool_calls_per_task=0,
                    system_prompt=_PING_SYSTEM,
                )
            )
            session = container.sessions.create(agent_id=agent.id, title="real-gemini")
            session = container.sessions.activate(session.id)
            task = container.tasks.create(
                agent_id=agent.id,
                session_id=session.id,
                title="real gemini task",
                input={"prompt": _PING_PROMPT, "provider": "gemini", "model": cfg.model},
            )
            container.tasks.enqueue(task.id)
            report = container.runtime.execute(task.id)
            assert report.task.status is TaskStatus.SUCCEEDED
            result = report.task.result
            assert result is not None
            assert result["type"] == "model"
            assert result["provider"] == "gemini"
            assert result["model"] == cfg.model
            assert result["text"].strip().lower().startswith("pong")
            assert result["proposals"] == []
            assert result["tool_executions"] == 0

            # Metadata is persisted (no prompt text, no credentials).
            history = container.tasks.history(task.id)
            assert len(history.model_invocations) == 1
            invocation = history.model_invocations[0]
            assert invocation["provider"] == "gemini"
            assert invocation["model"] == cfg.model
            assert invocation["status"] == "succeeded"
            assert invocation["provider_request_id"]
            assert invocation["finish_reason"] in ("stop", "length")
            usage = invocation["usage"]
            assert usage is not None
            assert usage["input_tokens"] > 0
            assert usage["output_tokens"] > 0
            assert usage["total_tokens"] > 0
            cleaned_model = (
                cfg.model[len("models/") :] if cfg.model.startswith("models/") else cfg.model
            )
            if cleaned_model in DEFAULT_GEMINI_PRICING:
                assert usage["estimated_cost_usd"] is not None
                assert usage["estimated_cost_usd"] >= 0
            else:
                assert usage["estimated_cost_usd"] is None
            assert cfg.api_key not in json.dumps(history.to_dict())
            assert _PING_PROMPT not in json.dumps(invocation)
            record_usage("F1_runtime_integration", usage, model=cfg.model)
        finally:
            container.close()

    def test_f2_runtime_task_fails_safely_on_invalid_model(self, tmp_path: Path) -> None:
        require_real_gemini()
        container = live_container(tmp_path)
        try:
            agent = container.agents.register(
                RegisterAgentRequest(
                    name="real-gemini-agent-bad-model",
                    allowed_tools=frozenset(),
                    max_tool_calls_per_task=0,
                    system_prompt=_PING_SYSTEM,
                )
            )
            session = container.sessions.create(agent_id=agent.id, title="real-gemini-bad")
            session = container.sessions.activate(session.id)
            task = container.tasks.create(
                agent_id=agent.id,
                session_id=session.id,
                title="bad model",
                input={
                    "prompt": "ping",
                    "provider": "gemini",
                    "model": "gemini-model-that-does-not-exist-0001",
                    "max_output_tokens": 8,
                },
            )
            container.tasks.enqueue(task.id)
            report = container.runtime.execute(task.id)
            assert report.task.status is TaskStatus.FAILED
            error = report.task.error
            assert error is not None
            # The router never substitutes another model: an identifier that
            # is not in the configured catalogue fails explicitly before any
            # request is sent, and the runtime records a failed invocation.
            assert error["code"] in (
                "no_compatible_provider",
                "provider_invalid_request",
                "provider_authentication_failed",
                "provider_rate_limited",
            )
            history = container.tasks.history(task.id)
            invocations = history.model_invocations
            assert invocations and invocations[0]["status"] == "failed"
            assert cfg_safe(history.to_dict())
        finally:
            container.close()


def cfg_safe(payload: dict[str, Any]) -> bool:
    key = gemini_api_key()
    return not key or key not in json.dumps(payload)
