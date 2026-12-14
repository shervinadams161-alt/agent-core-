"""Shared helpers for the opt-in real Gemini integration tests.

Nothing here makes a request at import time.  Real tests are gated by
:func:`real_gemini_enabled`, which requires *both* a credential and an explicit
opt-in flag (``AGENT_CORE_REAL_GEMINI_TESTS=1``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from agent_core.bootstrap import Container, build_container
from agent_core.config import Settings
from agent_core.providers.base import ModelUsage
from agent_core.providers.gemini import DEFAULT_BASE_URL, DEFAULT_GEMINI_MODELS, GeminiProvider
from agent_core.providers.http import UrllibTransport

# Token usage actually reported by the Gemini API during this run (never the
# prompt/response text and never the API key).  Printed as a terminal summary
# at the end of a real run so the operator sees real consumption.
USAGE_RECORDS: list[dict[str, Any]] = []


def record_usage(test: str, usage: ModelUsage | dict[str, Any], *, model: str) -> None:
    if isinstance(usage, ModelUsage):
        payload = {
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "total_tokens": usage.total_tokens,
        }
    else:
        payload = {
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            "total_tokens": int(usage.get("total_tokens") or 0),
        }
    USAGE_RECORDS.append({"test": test, "model": model, **payload})


def gemini_api_key() -> str | None:
    """Return the configured Gemini key, or None. Never log the returned value."""
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("AGENT_CORE_GEMINI_API_KEY")
    return key or None


def real_gemini_enabled() -> bool:
    """True only when a key is present AND the explicit opt-in flag is set."""
    return bool(gemini_api_key()) and os.environ.get("AGENT_CORE_REAL_GEMINI_TESTS") == "1"


def selected_model() -> str:
    """Model identifier for real tests (configurable; never silently substituted)."""
    return os.environ.get("AGENT_CORE_REAL_GEMINI_MODEL") or DEFAULT_GEMINI_MODELS[0].name


def gemini_base_url() -> str:
    return os.environ.get("AGENT_CORE_GEMINI_BASE_URL") or DEFAULT_BASE_URL


def require_real_gemini() -> None:
    """Skip the calling test unless the real suite is enabled."""
    if not real_gemini_enabled():
        pytest.skip(
            "real Gemini tests disabled: set GEMINI_API_KEY and "
            "AGENT_CORE_REAL_GEMINI_TESTS=1 to run"
        )


@dataclass(frozen=True)
class RealConfig:
    api_key: str
    model: str
    base_url: str
    timeout_seconds: float = 60.0


def real_config() -> RealConfig:
    require_real_gemini()
    key = gemini_api_key()
    assert key, "real_gemini_enabled() guarantees a key"
    return RealConfig(api_key=key, model=selected_model(), base_url=gemini_base_url())


def make_live_provider(cfg: RealConfig, **overrides: Any) -> GeminiProvider:
    """Provider wired to the real transport with conservative limits.

    Defaults ``thinking_level`` to ``low`` (or the operator's explicit
    ``AGENT_CORE_GEMINI_THINKING_LEVEL``): Gemini 4 models think at ``high`` by
    default, and a small ``max_output_tokens`` shared with thinking tokens can
    otherwise truncate a one-word answer.  ``low`` keeps latency, tokens and
    cost down for these tiny test prompts.
    """
    values: dict[str, Any] = {
        "api_key": cfg.api_key,
        "base_url": cfg.base_url,
        "transport": UrllibTransport(),
        "timeout_seconds": cfg.timeout_seconds,
        "thinking_level": os.environ.get("AGENT_CORE_GEMINI_THINKING_LEVEL", "low"),
    }
    values.update(overrides)
    return GeminiProvider(**values)


def live_container(
    tmp_path: Path,
    *,
    model_provider: str = "gemini",
    model: str | None = None,
    streaming: bool = False,
) -> Container:
    """Build a real container using the Gemini provider from env config."""
    key = gemini_api_key()
    assert key, "real tests require GEMINI_API_KEY"
    settings = Settings(
        db_path=str(tmp_path / "real_gemini.db"),
        api_host="127.0.0.1",
        api_port=0,
        api_token="real-test-token",
        operator_key="real-test-operator-key",
        log_level="ERROR",
        model_provider=model_provider,
        model=model or selected_model(),
        model_max_retries=0,  # no automatic retry storms against the real API
        model_timeout_seconds=60.0,
        model_streaming=streaming,
        model_max_output_tokens=256,
    )
    env = {
        "GEMINI_API_KEY": key,
        "AGENT_CORE_MOCK_PROVIDERS": "mock",
        "AGENT_CORE_MODEL_MAX_RETRIES": "0",  # one attempt only: no retry storms
        "AGENT_CORE_GEMINI_MODELS": model or selected_model(),
        "AGENT_CORE_GEMINI_THINKING_LEVEL": os.environ.get(
            "AGENT_CORE_GEMINI_THINKING_LEVEL", "low"
        ),
    }
    base_url = os.environ.get("AGENT_CORE_GEMINI_BASE_URL")
    if base_url:
        env["AGENT_CORE_GEMINI_BASE_URL"] = base_url
    return build_container(settings, env=env)
