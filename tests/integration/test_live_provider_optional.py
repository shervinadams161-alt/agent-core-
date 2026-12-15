"""Optional live Anthropic provider test (never runs in CI by default).

Skipped unless BOTH:
  * ``AGENT_CORE_ANTHROPIC_API_KEY`` is set to a real key, and
  * ``AGENT_CORE_LIVE_PROVIDER_TESTS=1`` is explicitly set.

This is the only test that touches a real network / consumes tokens. CI keeps
it skipped: no credentials are ever required or stored for the test suite.
"""

from __future__ import annotations

import os

import pytest

from agent_core.providers.anthropic import AnthropicProvider
from agent_core.providers.base import ModelMessage, ModelRequest


def _live_enabled() -> bool:
    return (
        bool(os.environ.get("AGENT_CORE_ANTHROPIC_API_KEY"))
        and os.environ.get("AGENT_CORE_LIVE_PROVIDER_TESTS") == "1"
    )


pytestmark = pytest.mark.skipif(
    not _live_enabled(),
    reason=(
        "live provider test disabled: set AGENT_CORE_ANTHROPIC_API_KEY and "
        "AGENT_CORE_LIVE_PROVIDER_TESTS=1 to run"
    ),
)


def test_live_anthropic_simple_completion() -> None:
    provider = AnthropicProvider(
        api_key=os.environ["AGENT_CORE_ANTHROPIC_API_KEY"],
        base_url=os.environ.get("AGENT_CORE_ANTHROPIC_BASE_URL", "https://api.anthropic.com"),
        timeout_seconds=30.0,
    )
    models = provider.models()
    model = os.environ.get("AGENT_CORE_LIVE_ANTHROPIC_MODEL", models[0].name)
    response = provider.generate(
        ModelRequest(
            request_id="req_live_test",
            messages=(ModelMessage(role="user", content="Reply with the single word: pong"),),
            system="You answer with exactly one word.",
            model=model,
            max_output_tokens=16,
            timeout_seconds=30.0,
        )
    )
    assert response.content.strip().lower().startswith("pong")
    assert response.usage.input_tokens > 0
    assert response.usage.output_tokens > 0
    assert response.provider == "anthropic"
    assert response.model
