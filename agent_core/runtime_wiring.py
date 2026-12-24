"""Clean runtime wiring helpers for Maturity Phase 1 subsystems.

Keeps ``bootstrap.py`` changes minimal and strictly backwards-compatible:
every optional subsystem defaults to disabled or ``None`` so existing tests
and deployments see zero behavior change unless explicitly opted in.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

from .config import Settings
from .execution import (
    BrowserConfig,
    BrowserSessionManager,
    ColabBackend,
    ExecutionRouter,
    LocalSandboxBackend,
    ResourceProbe,
)
from .persona import (
    AdaptiveBehaviorStore,
    CorePersona,
    PersonaUIFormatter,
    TaskModelPolicy,
)
from .providers.rate_limiter import (
    AdaptiveModelRateLimiter,
    KeyCooldownPool,
    RateLimitPolicy,
)


def build_model_rate_limiter(settings: Settings) -> AdaptiveModelRateLimiter:
    """Build an AdaptiveModelRateLimiter configured from Settings."""
    policy = RateLimitPolicy(
        enabled=bool(settings.rate_limit_enabled),
        min_interval_seconds=max(0.0, float(settings.rate_limit_min_interval_seconds)),
    )
    return AdaptiveModelRateLimiter(policy=policy)


def build_gemini_key_pool(
    settings: Settings,
    *,
    env: Mapping[str, str] | None = None,
) -> KeyCooldownPool | None:
    """Build a redacted KeyCooldownPool when Gemini API keys are configured."""
    source: Mapping[str, str] = os.environ if env is None else env
    keys: list[str] = []
    seen: set[str] = set()

    def _add(raw: str | None) -> None:
        if not raw:
            return
        for piece in re.split(r"[,\n]+", raw):
            cleaned = piece.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                keys.append(cleaned)

    for item in settings.gemini_api_keys:
        _add(item)
    _add(source.get("GEMINI_API_KEY"))
    _add(source.get("AGENT_CORE_GEMINI_API_KEY"))
    _add(source.get("GEMINI_API_KEYS"))
    if not keys:
        return None
    return KeyCooldownPool(keys)


def build_persona_bundle(
    settings: Settings,
) -> tuple[
    CorePersona | None,
    AdaptiveBehaviorStore | None,
    PersonaUIFormatter | None,
    TaskModelPolicy,
]:
    """Build optional CorePersona, AdaptiveBehaviorStore, UI formatter, and routing policy."""
    persona: CorePersona | None = None
    if settings.persona_config_path is not None:
        persona = CorePersona.from_json_file(Path(settings.persona_config_path))

    adaptive: AdaptiveBehaviorStore | None = None
    if settings.adaptive_memory_path is not None or persona is not None:
        adaptive = AdaptiveBehaviorStore(persistence_path=settings.adaptive_memory_path)

    formatter: PersonaUIFormatter | None = (
        PersonaUIFormatter(persona) if persona is not None else None
    )
    policy = TaskModelPolicy.default_policy()
    return persona, adaptive, formatter, policy


def build_execution_router(settings: Settings) -> ExecutionRouter:
    """Build ExecutionRouter using Settings.workspace_root."""
    root = Path(settings.workspace_root).resolve()
    probe = ResourceProbe(disk_path=root, check_gpu=False)
    local_backend = LocalSandboxBackend(root / "local_jobs")
    colab_backend = ColabBackend(root / "colab_bundles")
    return ExecutionRouter(probe, local_backend, colab_backend)


def build_browser_manager(settings: Settings) -> BrowserSessionManager | None:
    """Build optional persistent BrowserSessionManager when profile dir is set."""
    if settings.browser_profile_dir is None:
        return None
    cfg = BrowserConfig(profile_dir=Path(settings.browser_profile_dir))
    return BrowserSessionManager(cfg)


__all__ = [
    "build_browser_manager",
    "build_execution_router",
    "build_gemini_key_pool",
    "build_model_rate_limiter",
    "build_persona_bundle",
]
