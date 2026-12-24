"""Typed configuration loaded from environment variables (no secrets in code).

Every value has a safe default.  ``api_token`` and ``operator_key`` are read
from the environment only and are never logged; the API refuses to bind a
non-loopback address unless a token is configured.

``AGENT_CORE_ENV`` selects the environment profile:

* ``development`` (default) — permissive; the implicit mock provider is
  registered when no real provider is configured.
* ``test`` — same rules as development, used by test harnesses.
* ``production`` — startup fails unless an API token and an operator key are
  configured and the log level is not ``DEBUG``; the implicit mock provider is
  never registered (an explicit ``AGENT_CORE_MOCK_PROVIDERS`` still is).
"""

from __future__ import annotations

import ipaddress
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .multi_agent.decision import DecisionPolicy

#: Accepted values of ``AGENT_CORE_ENV``.
ENVIRONMENTS = frozenset({"development", "test", "production"})


@dataclass(frozen=True, slots=True)
class Settings:
    db_path: str = "var/agent_core.db"
    api_host: str = "127.0.0.1"
    api_port: int = 8430
    api_token: str | None = None
    operator_key: str | None = None
    log_level: str = "INFO"
    max_body_bytes: int = 262144
    approval_ttl_seconds: int = 900
    # ---- Phase 2: model router / providers / context ----
    model_provider: str | None = None
    model: str | None = None
    model_fallbacks: str = ""  # "provider:model,provider2:model2" (explicit, empty = none)
    model_timeout_seconds: float = 30.0
    model_max_retries: int = 2
    model_retry_base_delay_seconds: float = 0.25
    model_streaming: bool = False
    model_max_output_tokens: int = 1024
    context_max_tokens: int = 8000
    context_truncation: str = "drop_oldest"
    # ---- Phase 3: task orchestration / worker ----
    task_retry_base_delay_seconds: float = 1.0
    task_retry_max_delay_seconds: float = 300.0
    worker_enabled: bool = False
    worker_poll_interval_seconds: float = 1.0
    worker_batch_size: int = 10
    # ---- Phase 3: memory and session expiry ----
    memory_max_records_per_agent: int = 500
    # ---- Mission 3: artifact store (local backend only) ----
    artifact_root: str = "var/artifacts"
    artifact_max_bytes: int = 262144
    # ---- Mission 4: resume window (unset = no expiry, the default) ----
    mission_resume_max_age_seconds: float | None = None
    #: Lifetime of an open worker request (clarification, handoff, assignment).
    mission_request_ttl_seconds: int = 3600
    # ---- Mission 4: autonomous scheduler, worker leases, retention ----
    mission_scheduler_enabled: bool = True
    # Distributed dispatch: deliver mission assignments to bound worker nodes through the
    # durable transport. Off by default; local execution is unchanged when disabled.
    distributed_dispatch_enabled: bool = False
    distributed_lease_seconds: float = 30.0
    distributed_max_attempts: int = 3
    distributed_node_timeout_seconds: float = 30.0
    mission_scheduler_concurrency: int = 4
    mission_scheduler_poll_interval_seconds: float = 1.0
    #: How long a scheduler holds a mission claim before another instance may take it over.
    mission_claim_lease_seconds: float = 30.0
    #: Consecutive failed advances before a mission is quarantined (an event re-arms it).
    mission_max_attempts: int = 5
    mission_backoff_base_seconds: float = 1.0
    mission_backoff_max_seconds: float = 300.0
    #: Longest gap between safety polls of a mission that waits on a worker or approval.
    mission_parked_poll_max_seconds: float = 30.0
    #: Worker lease: an assignment with no heartbeat for this long is treated as expired.
    mission_worker_lease_seconds: int = 60
    #: Extra dispatches after an idempotent assignment expires (bounded retry).
    mission_max_redispatch: int = 2
    #: Backpressure: refuse new missions while this many are active.
    mission_max_active: int = 1000
    #: Finished missions older than this are pruned. Unset disables pruning.
    mission_retention_seconds: float | None = 2592000.0
    mission_prune_batch: int = 100
    #: Budget reservations left by a dead process are quarantined after this long.
    budget_reservation_stale_seconds: float = 3600.0
    # ---- Decision policy (evidence, consensus and quorum) ----
    #: When True, coordinations without a request-level decision_policy use the
    #: configured defaults below. When False they are not evaluated (no decision).
    decision_enabled: bool = False
    decision_min_specialists: int = 2
    decision_min_voters: int = 2
    decision_threshold: float = 2.0 / 3.0
    decision_min_sources_per_key: int = 2
    decision_min_quality: float = 0.2
    decision_require_all_specialists: bool = False
    decision_required_keys: tuple[str, ...] = ()
    decision_research_capability: str | None = None
    decision_research_tool: str | None = None
    decision_max_research_rounds: int = 1
    decision_research_requires_approval: bool = False
    memory_max_tokens: int = 1024
    memory_retrieval_limit: int = 8
    session_ttl_seconds: int = 0
    # ---- Phase 3: tool governance and extensions ----
    extension_allowlist: tuple[str, ...] = ()
    extension_capabilities: tuple[str, ...] = ()
    # ---- Phase 3 Increment 4: environment profile and API hardening ----
    env: str = "development"
    api_rate_limit_per_minute: int = 0  # 0 = rate limiting disabled
    diagnostics_stuck_task_seconds: int = 900
    # ---- Phase 3 Increment 5: multi-agent coordination ----
    agent_max_concurrent_tasks: int = 1
    worker_concurrency: int = 1
    # ---- Deep integration settings ----
    token_signing_secret: str | None = None
    embedding_provider: str = "deterministic_hash"
    hybrid_memory_enabled: bool = True
    hybrid_memory_semantic_weight: float = 0.35
    # ---- Provider budget ledger ----
    budget_max_tokens: int = 100_000
    budget_max_cost_usd: float = 10.0
    budget_fail_on_unknown_pricing: bool = False
    # ---- Advanced multi-step planning ----
    planning_max_concurrent_tasks: int = 4
    planning_max_decomposition_depth: int = 3
    planning_max_replanning_iterations: int = 2
    planning_max_step_attempts: int = 1
    planning_max_plan_tokens: int = 0
    planning_max_plan_cost_usd: float | None = None
    planning_max_plan_seconds: float | None = None
    # ---- Maturity Phase 1: optional runtime wiring (all safe defaults) ----
    rate_limit_enabled: bool = False
    rate_limit_min_interval_seconds: float = 0.0
    gemini_api_keys: tuple[str, ...] = ()
    persona_config_path: Path | None = None
    adaptive_memory_path: Path | None = None
    workspace_root: Path = Path("var/workspace")
    browser_profile_dir: Path | None = None
    enable_workspace_tools: bool = False

    def _validate_mission_scheduling(self) -> None:
        from .errors import ConfigError

        def _bounded(name: str, value: float, low: float, high: float) -> None:
            if not (low <= value <= high):
                raise ConfigError(f"{name} must be in [{low}, {high}]", details={"field": name})

        _bounded(
            "AGENT_CORE_MISSION_SCHEDULER_CONCURRENCY", self.mission_scheduler_concurrency, 1, 64
        )
        _bounded(
            "AGENT_CORE_MISSION_SCHEDULER_POLL_INTERVAL_SECONDS",
            self.mission_scheduler_poll_interval_seconds,
            0.01,
            60,
        )
        _bounded(
            "AGENT_CORE_MISSION_CLAIM_LEASE_SECONDS", self.mission_claim_lease_seconds, 1, 3600
        )
        _bounded("AGENT_CORE_MISSION_MAX_ATTEMPTS", self.mission_max_attempts, 1, 100)
        _bounded("AGENT_CORE_DISTRIBUTED_LEASE_SECONDS", self.distributed_lease_seconds, 1, 3600)
        _bounded("AGENT_CORE_DISTRIBUTED_MAX_ATTEMPTS", self.distributed_max_attempts, 1, 100)
        _bounded(
            "AGENT_CORE_DISTRIBUTED_NODE_TIMEOUT_SECONDS",
            self.distributed_node_timeout_seconds,
            1,
            86400,
        )
        _bounded(
            "AGENT_CORE_MISSION_BACKOFF_BASE_SECONDS", self.mission_backoff_base_seconds, 0, 3600
        )
        _bounded(
            "AGENT_CORE_MISSION_BACKOFF_MAX_SECONDS", self.mission_backoff_max_seconds, 0, 86400
        )
        _bounded(
            "AGENT_CORE_MISSION_PARKED_POLL_MAX_SECONDS",
            self.mission_parked_poll_max_seconds,
            1,
            86400,
        )
        _bounded(
            "AGENT_CORE_MISSION_WORKER_LEASE_SECONDS", self.mission_worker_lease_seconds, 1, 86400
        )
        _bounded("AGENT_CORE_MISSION_MAX_REDISPATCH", self.mission_max_redispatch, 0, 10)
        _bounded("AGENT_CORE_MISSION_MAX_ACTIVE", self.mission_max_active, 1, 1_000_000)
        _bounded("AGENT_CORE_MISSION_PRUNE_BATCH", self.mission_prune_batch, 1, 10_000)
        _bounded(
            "AGENT_CORE_BUDGET_RESERVATION_STALE_SECONDS",
            self.budget_reservation_stale_seconds,
            1,
            86400 * 30,
        )
        if self.mission_retention_seconds is not None:
            _bounded(
                "AGENT_CORE_MISSION_RETENTION_SECONDS", self.mission_retention_seconds, 60, 3e9
            )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Parse and validate configuration from environment variables.

        Invalid or malformed values raise :class:`ConfigError` naming the
        offending variable, so misconfiguration fails fast at startup.
        """
        from .errors import ConfigError

        source = os.environ if env is None else env

        def _int(name: str, default: str) -> int:
            try:
                return int(source.get(name, default))
            except ValueError as exc:
                raise ConfigError(f"{name} must be an integer", details={"field": name}) from exc

        def _float(name: str, default: str) -> float:
            try:
                return float(source.get(name, default))
            except ValueError as exc:
                raise ConfigError(f"{name} must be a number", details={"field": name}) from exc

        def _optional_float(name: str) -> float | None:
            raw = source.get(name)
            if raw is None or not raw.strip():
                return None
            try:
                return float(raw)
            except ValueError as exc:
                raise ConfigError(f"{name} must be a number", details={"field": name}) from exc

        settings = cls(
            db_path=source.get("AGENT_CORE_DB_PATH", "var/agent_core.db"),
            api_host=source.get("AGENT_CORE_API_HOST", "127.0.0.1"),
            api_port=_int("AGENT_CORE_API_PORT", "8430"),
            api_token=(source.get("AGENT_CORE_API_TOKEN") or None),
            operator_key=(source.get("AGENT_CORE_OPERATOR_KEY") or None),
            token_signing_secret=(source.get("AGENT_CORE_TOKEN_SIGNING_SECRET") or None),
            embedding_provider=source.get("AGENT_CORE_EMBEDDING_PROVIDER", "deterministic_hash"),
            hybrid_memory_enabled=_parse_bool(
                source.get("AGENT_CORE_HYBRID_MEMORY_ENABLED"),
                default=True,
                name="AGENT_CORE_HYBRID_MEMORY_ENABLED",
            ),
            hybrid_memory_semantic_weight=_float(
                "AGENT_CORE_HYBRID_MEMORY_SEMANTIC_WEIGHT", "0.35"
            ),
            log_level=source.get("AGENT_CORE_LOG_LEVEL", "INFO").upper(),
            max_body_bytes=_int("AGENT_CORE_MAX_BODY_BYTES", "262144"),
            approval_ttl_seconds=_int("AGENT_CORE_APPROVAL_TTL_SECONDS", "900"),
            model_provider=(source.get("AGENT_CORE_MODEL_PROVIDER") or None),
            model=(source.get("AGENT_CORE_MODEL") or None),
            model_fallbacks=source.get("AGENT_CORE_PROVIDER_FALLBACKS", ""),
            model_timeout_seconds=_float("AGENT_CORE_MODEL_TIMEOUT_SECONDS", "30"),
            model_max_retries=_int("AGENT_CORE_MODEL_MAX_RETRIES", "2"),
            model_retry_base_delay_seconds=_float(
                "AGENT_CORE_MODEL_RETRY_BASE_DELAY_SECONDS", "0.25"
            ),
            model_streaming=_parse_bool(
                source.get("AGENT_CORE_MODEL_STREAMING"),
                default=False,
                name="AGENT_CORE_MODEL_STREAMING",
            ),
            model_max_output_tokens=_int("AGENT_CORE_MODEL_MAX_OUTPUT_TOKENS", "1024"),
            context_max_tokens=_int("AGENT_CORE_CONTEXT_MAX_TOKENS", "8000"),
            context_truncation=source.get("AGENT_CORE_CONTEXT_TRUNCATION", "drop_oldest"),
            task_retry_base_delay_seconds=_float("AGENT_CORE_TASK_RETRY_BASE_DELAY_SECONDS", "1"),
            task_retry_max_delay_seconds=_float("AGENT_CORE_TASK_RETRY_MAX_DELAY_SECONDS", "300"),
            worker_enabled=_parse_bool(
                source.get("AGENT_CORE_WORKER_ENABLED"),
                default=False,
                name="AGENT_CORE_WORKER_ENABLED",
            ),
            worker_poll_interval_seconds=_float("AGENT_CORE_WORKER_POLL_INTERVAL_SECONDS", "1"),
            worker_batch_size=_int("AGENT_CORE_WORKER_BATCH_SIZE", "10"),
            memory_max_records_per_agent=_int("AGENT_CORE_MEMORY_MAX_RECORDS_PER_AGENT", "500"),
            artifact_root=source.get("AGENT_CORE_ARTIFACT_ROOT", "var/artifacts"),
            artifact_max_bytes=_int("AGENT_CORE_ARTIFACT_MAX_BYTES", "262144"),
            mission_request_ttl_seconds=_int("AGENT_CORE_MISSION_REQUEST_TTL_SECONDS", "3600"),
            decision_enabled=_parse_bool(
                source.get("AGENT_CORE_DECISION_ENABLED"),
                default=False,
                name="AGENT_CORE_DECISION_ENABLED",
            ),
            decision_min_specialists=_int("AGENT_CORE_DECISION_MIN_SPECIALISTS", "2"),
            decision_min_voters=_int("AGENT_CORE_DECISION_MIN_VOTERS", "2"),
            decision_threshold=_float("AGENT_CORE_DECISION_THRESHOLD", str(2.0 / 3.0)),
            decision_min_sources_per_key=_int("AGENT_CORE_DECISION_MIN_SOURCES_PER_KEY", "2"),
            decision_min_quality=_float("AGENT_CORE_DECISION_MIN_QUALITY", "0.2"),
            decision_require_all_specialists=_parse_bool(
                source.get("AGENT_CORE_DECISION_REQUIRE_ALL_SPECIALISTS"),
                default=False,
                name="AGENT_CORE_DECISION_REQUIRE_ALL_SPECIALISTS",
            ),
            decision_required_keys=_parse_list(source.get("AGENT_CORE_DECISION_REQUIRED_KEYS")),
            decision_research_capability=(
                source.get("AGENT_CORE_DECISION_RESEARCH_CAPABILITY") or None
            ),
            decision_research_tool=source.get("AGENT_CORE_DECISION_RESEARCH_TOOL") or None,
            decision_max_research_rounds=_int("AGENT_CORE_DECISION_MAX_RESEARCH_ROUNDS", "1"),
            decision_research_requires_approval=_parse_bool(
                source.get("AGENT_CORE_DECISION_RESEARCH_REQUIRES_APPROVAL"),
                default=False,
                name="AGENT_CORE_DECISION_RESEARCH_REQUIRES_APPROVAL",
            ),
            mission_resume_max_age_seconds=_optional_float(
                "AGENT_CORE_MISSION_RESUME_MAX_AGE_SECONDS"
            ),
            mission_scheduler_enabled=_parse_bool(
                source.get("AGENT_CORE_MISSION_SCHEDULER_ENABLED"),
                default=True,
                name="AGENT_CORE_MISSION_SCHEDULER_ENABLED",
            ),
            distributed_dispatch_enabled=_parse_bool(
                source.get("AGENT_CORE_DISTRIBUTED_DISPATCH_ENABLED"),
                default=False,
                name="AGENT_CORE_DISTRIBUTED_DISPATCH_ENABLED",
            ),
            distributed_lease_seconds=_float("AGENT_CORE_DISTRIBUTED_LEASE_SECONDS", "30"),
            distributed_max_attempts=_int("AGENT_CORE_DISTRIBUTED_MAX_ATTEMPTS", "3"),
            distributed_node_timeout_seconds=_float(
                "AGENT_CORE_DISTRIBUTED_NODE_TIMEOUT_SECONDS", "30"
            ),
            mission_scheduler_concurrency=_int("AGENT_CORE_MISSION_SCHEDULER_CONCURRENCY", "4"),
            mission_scheduler_poll_interval_seconds=_float(
                "AGENT_CORE_MISSION_SCHEDULER_POLL_INTERVAL_SECONDS", "1"
            ),
            mission_claim_lease_seconds=_float("AGENT_CORE_MISSION_CLAIM_LEASE_SECONDS", "30"),
            mission_max_attempts=_int("AGENT_CORE_MISSION_MAX_ATTEMPTS", "5"),
            mission_backoff_base_seconds=_float("AGENT_CORE_MISSION_BACKOFF_BASE_SECONDS", "1"),
            mission_backoff_max_seconds=_float("AGENT_CORE_MISSION_BACKOFF_MAX_SECONDS", "300"),
            mission_parked_poll_max_seconds=_float(
                "AGENT_CORE_MISSION_PARKED_POLL_MAX_SECONDS", "30"
            ),
            mission_worker_lease_seconds=_int("AGENT_CORE_MISSION_WORKER_LEASE_SECONDS", "60"),
            mission_max_redispatch=_int("AGENT_CORE_MISSION_MAX_REDISPATCH", "2"),
            mission_max_active=_int("AGENT_CORE_MISSION_MAX_ACTIVE", "1000"),
            mission_retention_seconds=_optional_float("AGENT_CORE_MISSION_RETENTION_SECONDS")
            if "AGENT_CORE_MISSION_RETENTION_SECONDS" in source
            else 2592000.0,
            mission_prune_batch=_int("AGENT_CORE_MISSION_PRUNE_BATCH", "100"),
            budget_reservation_stale_seconds=_float(
                "AGENT_CORE_BUDGET_RESERVATION_STALE_SECONDS", "3600"
            ),
            memory_max_tokens=_int("AGENT_CORE_MEMORY_MAX_TOKENS", "1024"),
            memory_retrieval_limit=_int("AGENT_CORE_MEMORY_RETRIEVAL_LIMIT", "8"),
            session_ttl_seconds=_int("AGENT_CORE_SESSION_TTL_SECONDS", "0"),
            extension_allowlist=_parse_list(source.get("AGENT_CORE_EXTENSION_ALLOWLIST")),
            extension_capabilities=_parse_list(source.get("AGENT_CORE_EXTENSION_CAPABILITIES")),
            env=(source.get("AGENT_CORE_ENV", "development").strip().lower() or "development"),
            api_rate_limit_per_minute=_int("AGENT_CORE_API_RATE_LIMIT_PER_MINUTE", "0"),
            diagnostics_stuck_task_seconds=_int("AGENT_CORE_DIAGNOSTICS_STUCK_TASK_SECONDS", "900"),
            agent_max_concurrent_tasks=_int("AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS", "1"),
            worker_concurrency=_int("AGENT_CORE_WORKER_CONCURRENCY", "1"),
            budget_max_tokens=_int("AGENT_CORE_BUDGET_MAX_TOKENS", "100000"),
            budget_max_cost_usd=_float("AGENT_CORE_BUDGET_MAX_COST_USD", "10"),
            budget_fail_on_unknown_pricing=_parse_bool(
                source.get("AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING"),
                default=False,
                name="AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING",
            ),
            planning_max_concurrent_tasks=_int("AGENT_CORE_PLANNING_MAX_CONCURRENT_TASKS", "4"),
            planning_max_decomposition_depth=_int(
                "AGENT_CORE_PLANNING_MAX_DECOMPOSITION_DEPTH", "3"
            ),
            planning_max_replanning_iterations=_int(
                "AGENT_CORE_PLANNING_MAX_REPLANNING_ITERATIONS", "2"
            ),
            planning_max_step_attempts=_int("AGENT_CORE_PLANNING_MAX_STEP_ATTEMPTS", "1"),
            planning_max_plan_tokens=_int("AGENT_CORE_PLANNING_MAX_PLAN_TOKENS", "0"),
            planning_max_plan_cost_usd=_optional_float("AGENT_CORE_PLANNING_MAX_PLAN_COST_USD"),
            planning_max_plan_seconds=_optional_float("AGENT_CORE_PLANNING_MAX_PLAN_SECONDS"),
            rate_limit_enabled=_parse_bool(
                source.get("AGENT_CORE_RATE_LIMIT_ENABLED"),
                default=False,
                name="AGENT_CORE_RATE_LIMIT_ENABLED",
            ),
            rate_limit_min_interval_seconds=_float(
                "AGENT_CORE_RATE_LIMIT_MIN_INTERVAL_SECONDS", "0"
            ),
            gemini_api_keys=_parse_api_keys(
                source.get("GEMINI_API_KEY"),
                source.get("AGENT_CORE_GEMINI_API_KEY"),
                source.get("GEMINI_API_KEYS"),
            ),
            persona_config_path=(
                Path(source["AGENT_CORE_PERSONA_FILE"].strip())
                if source.get("AGENT_CORE_PERSONA_FILE", "").strip()
                else None
            ),
            adaptive_memory_path=(
                Path(source["AGENT_CORE_ADAPTIVE_MEMORY_PATH"].strip())
                if source.get("AGENT_CORE_ADAPTIVE_MEMORY_PATH", "").strip()
                else None
            ),
            workspace_root=(
                Path(source["AGENT_CORE_WORKSPACE_ROOT"].strip())
                if source.get("AGENT_CORE_WORKSPACE_ROOT", "").strip()
                else Path("var/workspace")
            ),
            browser_profile_dir=(
                Path(source["AGENT_CORE_BROWSER_PROFILE_DIR"].strip())
                if source.get("AGENT_CORE_BROWSER_PROFILE_DIR", "").strip()
                else None
            ),
            enable_workspace_tools=_parse_bool(
                source.get("AGENT_CORE_ENABLE_WORKSPACE_TOOLS"),
                default=False,
                name="AGENT_CORE_ENABLE_WORKSPACE_TOOLS",
            ),
        )
        settings.validate()
        return settings

    def with_overrides(self, **changes: object) -> Settings:
        return replace(self, **changes)  # type: ignore[arg-type]

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @property
    def is_loopback(self) -> bool:
        try:
            return ipaddress.ip_address(self.api_host).is_loopback
        except ValueError:
            return self.api_host in ("localhost",)

    def validate_for_bind(self) -> None:
        """Validate every setting plus the non-loopback bind token rule."""
        from .errors import ConfigError

        self.validate()
        if not self.is_loopback and not self.api_token:
            raise ConfigError(
                "refusing to bind a non-loopback address without AGENT_CORE_API_TOKEN configured"
            )

    def validate_profile(self) -> None:
        """Enforce the rules of the selected environment profile.

        Only ``production`` adds rules: an API token and an operator key must be
        configured (otherwise the API would be unauthenticated or operator
        actions would be silently disabled) and the log level must not be
        ``DEBUG``.  The error names the variables to set and never a value.
        """
        from .errors import ConfigError

        if self.env != "production":
            return
        problems: list[str] = []
        if not self.api_token:
            problems.append("AGENT_CORE_API_TOKEN must be configured")
        if not self.operator_key:
            problems.append("AGENT_CORE_OPERATOR_KEY must be configured")
        if self.log_level == "DEBUG":
            problems.append("AGENT_CORE_LOG_LEVEL must not be DEBUG")
        if problems:
            raise ConfigError(
                "invalid production configuration: " + "; ".join(problems),
                details={"env": "production", "problems": problems},
            )

    def validate(self) -> None:
        """Validate all configuration values (does not check bind locality)."""
        from .errors import ConfigError

        if self.env not in ENVIRONMENTS:
            raise ConfigError(
                "AGENT_CORE_ENV must be one of development, test, production",
                details={"field": "AGENT_CORE_ENV", "allowed": sorted(ENVIRONMENTS)},
            )
        if self.max_body_bytes < 1024:
            raise ConfigError("AGENT_CORE_MAX_BODY_BYTES must be >= 1024")
        if not (0 <= self.api_port < 65536):
            raise ConfigError("AGENT_CORE_API_PORT must be 0..65535 (0 = ephemeral port)")
        if not (1 <= self.approval_ttl_seconds <= 86400):
            raise ConfigError("AGENT_CORE_APPROVAL_TTL_SECONDS must be 1..86400")
        from .context.tokens import TruncationStrategy
        from .providers.config import parse_fallback_pairs

        if self.model_timeout_seconds <= 0 or self.model_timeout_seconds > 600:
            raise ConfigError("AGENT_CORE_MODEL_TIMEOUT_SECONDS must be in (0, 600]")
        if not (0 <= self.model_max_retries <= 10):
            raise ConfigError("AGENT_CORE_MODEL_MAX_RETRIES must be 0..10")
        if self.model_retry_base_delay_seconds < 0 or self.model_retry_base_delay_seconds > 60:
            raise ConfigError("AGENT_CORE_MODEL_RETRY_BASE_DELAY_SECONDS must be 0..60")
        if not (1 <= self.model_max_output_tokens <= 32000):
            raise ConfigError("AGENT_CORE_MODEL_MAX_OUTPUT_TOKENS must be 1..32000")
        if self.context_max_tokens < 64:
            raise ConfigError("AGENT_CORE_CONTEXT_MAX_TOKENS must be >= 64")
        TruncationStrategy.parse(self.context_truncation)
        parse_fallback_pairs(self.model_fallbacks)
        if not (0 <= self.task_retry_base_delay_seconds <= 3600):
            raise ConfigError("AGENT_CORE_TASK_RETRY_BASE_DELAY_SECONDS must be 0..3600")
        if not (self.task_retry_base_delay_seconds <= self.task_retry_max_delay_seconds <= 86400):
            raise ConfigError(
                "AGENT_CORE_TASK_RETRY_MAX_DELAY_SECONDS must be between the base delay and 86400"
            )
        if not (0 < self.worker_poll_interval_seconds <= 60):
            raise ConfigError("AGENT_CORE_WORKER_POLL_INTERVAL_SECONDS must be in (0, 60]")
        if not (1 <= self.worker_batch_size <= 100):
            raise ConfigError("AGENT_CORE_WORKER_BATCH_SIZE must be 1..100")
        if not (1 <= self.artifact_max_bytes <= 64 * 1024 * 1024):
            raise ConfigError("AGENT_CORE_ARTIFACT_MAX_BYTES must be 1..67108864")
        if not self.artifact_root.strip():
            raise ConfigError("AGENT_CORE_ARTIFACT_ROOT must be non-empty")
        from .errors import ConfigError

        if not 1 <= self.mission_request_ttl_seconds <= 30 * 86400:
            raise ConfigError("AGENT_CORE_MISSION_REQUEST_TTL_SECONDS must be 1..2592000")
        from .errors import ValidationError

        try:
            self.decision_policy_defaults()
        except ValidationError as exc:
            raise ConfigError(f"invalid decision setting: {exc}") from exc
        if self.decision_research_capability and not self.decision_research_tool:
            raise ConfigError(
                "AGENT_CORE_DECISION_RESEARCH_TOOL is required when "
                "AGENT_CORE_DECISION_RESEARCH_CAPABILITY is set"
            )
        self._validate_mission_scheduling()
        if self.mission_resume_max_age_seconds is not None and not (
            0 < self.mission_resume_max_age_seconds <= 365 * 86400
        ):
            raise ConfigError("AGENT_CORE_MISSION_RESUME_MAX_AGE_SECONDS must be in (0, 31536000]")
        if not (1 <= self.memory_max_records_per_agent <= 100_000):
            raise ConfigError("AGENT_CORE_MEMORY_MAX_RECORDS_PER_AGENT must be 1..100000")
        if not (0 <= self.memory_max_tokens <= 32000):
            raise ConfigError(
                "AGENT_CORE_MEMORY_MAX_TOKENS must be 0..32000 (0 disables injection)"
            )
        if not (1 <= self.memory_retrieval_limit <= 50):
            raise ConfigError("AGENT_CORE_MEMORY_RETRIEVAL_LIMIT must be 1..50")
        if self.embedding_provider not in {"deterministic_hash", "none"}:
            raise ConfigError(
                "AGENT_CORE_EMBEDDING_PROVIDER must be deterministic_hash or none",
                details={"field": "AGENT_CORE_EMBEDDING_PROVIDER"},
            )
        semantic_weight = self.hybrid_memory_semantic_weight
        if (
            isinstance(semantic_weight, bool)
            or not isinstance(semantic_weight, int | float)
            or not 0 <= semantic_weight <= 1
            or not math.isfinite(semantic_weight)
        ):
            raise ConfigError(
                "AGENT_CORE_HYBRID_MEMORY_SEMANTIC_WEIGHT must be finite and in [0, 1]",
                details={"field": "AGENT_CORE_HYBRID_MEMORY_SEMANTIC_WEIGHT"},
            )
        if not (0 <= self.session_ttl_seconds <= 365 * 86400):
            raise ConfigError("AGENT_CORE_SESSION_TTL_SECONDS must be 0..31536000 (0 = no expiry)")
        from .errors import ValidationError
        from .tools.extensions import ExtensionManifest, parse_capability

        for name in self.extension_allowlist:
            try:
                ExtensionManifest(name=name, version="0")
            except ValidationError as exc:
                raise ConfigError(
                    f"AGENT_CORE_EXTENSION_ALLOWLIST contains an invalid extension name: {name!r}"
                ) from exc
        for capability in self.extension_capabilities:
            try:
                parse_capability(capability)
            except ValidationError as exc:
                raise ConfigError(
                    "AGENT_CORE_EXTENSION_CAPABILITIES contains an unknown capability: "
                    f"{capability!r}"
                ) from exc
        if not (0 <= self.api_rate_limit_per_minute <= 1_000_000):
            raise ConfigError(
                "AGENT_CORE_API_RATE_LIMIT_PER_MINUTE must be 0..1000000 (0 disables the limiter)"
            )
        if not (60 <= self.diagnostics_stuck_task_seconds <= 86400):
            raise ConfigError("AGENT_CORE_DIAGNOSTICS_STUCK_TASK_SECONDS must be 60..86400")
        if not (1 <= self.agent_max_concurrent_tasks <= 100):
            raise ConfigError("AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS must be 1..100")
        if not (1 <= self.worker_concurrency <= 32):
            raise ConfigError("AGENT_CORE_WORKER_CONCURRENCY must be 1..32")
        if (
            isinstance(self.budget_max_tokens, bool)
            or not isinstance(self.budget_max_tokens, int)
            or not (0 <= self.budget_max_tokens <= 1_000_000_000)
        ):
            raise ConfigError("AGENT_CORE_BUDGET_MAX_TOKENS must be 0..1000000000")
        if (
            isinstance(self.budget_max_cost_usd, bool)
            or not isinstance(self.budget_max_cost_usd, int | float)
            or not math.isfinite(self.budget_max_cost_usd)
            or not (0 <= self.budget_max_cost_usd <= 1_000_000)
        ):
            raise ConfigError(
                "AGENT_CORE_BUDGET_MAX_COST_USD must be a finite number in 0..1000000"
            )
        if not isinstance(self.budget_fail_on_unknown_pricing, bool):
            raise ConfigError("AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING must be a boolean")
        if not (1 <= self.planning_max_concurrent_tasks <= 32):
            raise ConfigError("AGENT_CORE_PLANNING_MAX_CONCURRENT_TASKS must be 1..32")
        if not (1 <= self.planning_max_decomposition_depth <= 8):
            raise ConfigError("AGENT_CORE_PLANNING_MAX_DECOMPOSITION_DEPTH must be 1..8")
        if not (0 <= self.planning_max_replanning_iterations <= 10):
            raise ConfigError("AGENT_CORE_PLANNING_MAX_REPLANNING_ITERATIONS must be 0..10")
        if not (1 <= self.planning_max_step_attempts <= 5):
            raise ConfigError("AGENT_CORE_PLANNING_MAX_STEP_ATTEMPTS must be 1..5")
        if (
            isinstance(self.planning_max_plan_tokens, bool)
            or not isinstance(self.planning_max_plan_tokens, int)
            or not (0 <= self.planning_max_plan_tokens <= 1_000_000_000)
        ):
            raise ConfigError("AGENT_CORE_PLANNING_MAX_PLAN_TOKENS must be 0..1000000000")
        if self.planning_max_plan_cost_usd is not None and (
            isinstance(self.planning_max_plan_cost_usd, bool)
            or not isinstance(self.planning_max_plan_cost_usd, int | float)
            or not math.isfinite(self.planning_max_plan_cost_usd)
            or not (0 <= float(self.planning_max_plan_cost_usd) <= 1_000_000)
        ):
            raise ConfigError(
                "AGENT_CORE_PLANNING_MAX_PLAN_COST_USD must be a finite number in 0..1000000"
            )
        if self.planning_max_plan_seconds is not None and (
            isinstance(self.planning_max_plan_seconds, bool)
            or not isinstance(self.planning_max_plan_seconds, int | float)
            or not math.isfinite(self.planning_max_plan_seconds)
            or not (0 < float(self.planning_max_plan_seconds) <= 7 * 24 * 3600)
        ):
            raise ConfigError(
                "AGENT_CORE_PLANNING_MAX_PLAN_SECONDS must be a number in (0, 604800]"
            )
        self.validate_profile()

    def to_public_dict(self, *, include_paths: bool = True) -> dict[str, object]:
        """Config snapshot safe to return over HTTP: secrets reduced to presence flags.

        ``include_paths=False`` also leaves out ``db_path``; the diagnostics
        endpoint uses that form because a server-side file path is not
        something an operator needs to see through the API.
        """
        snapshot: dict[str, object] = {
            "env": self.env,
            "api_host": self.api_host,
            "api_port": self.api_port,
            "api_token_configured": bool(self.api_token),
            "operator_key_configured": bool(self.operator_key),
            "log_level": self.log_level,
            "max_body_bytes": self.max_body_bytes,
            "approval_ttl_seconds": self.approval_ttl_seconds,
            "api": {
                "rate_limit_per_minute": self.api_rate_limit_per_minute,
                "request_id_header": "X-Request-Id",
            },
            "diagnostics": {"stuck_task_seconds": self.diagnostics_stuck_task_seconds},
            "coordination": {"agent_max_concurrent_tasks": self.agent_max_concurrent_tasks},
            "model": {
                "default_provider": self.model_provider,
                "default_model": self.model,
                "fallbacks": self.model_fallbacks,
                "timeout_seconds": self.model_timeout_seconds,
                "max_retries": self.model_max_retries,
                "streaming": self.model_streaming,
                "max_output_tokens": self.model_max_output_tokens,
            },
            "context": {
                "max_tokens": self.context_max_tokens,
                "truncation": self.context_truncation,
            },
            "tasks": {
                "retry_base_delay_seconds": self.task_retry_base_delay_seconds,
                "retry_max_delay_seconds": self.task_retry_max_delay_seconds,
            },
            "worker": {
                "enabled": self.worker_enabled,
                "poll_interval_seconds": self.worker_poll_interval_seconds,
                "batch_size": self.worker_batch_size,
                "concurrency": self.worker_concurrency,
            },
            "memory": {
                "max_records_per_agent": self.memory_max_records_per_agent,
                "max_tokens": self.memory_max_tokens,
                "retrieval_limit": self.memory_retrieval_limit,
            },
            "sessions": {"ttl_seconds": self.session_ttl_seconds},
            "budget": {
                "max_tokens": self.budget_max_tokens,
                "max_cost_usd": self.budget_max_cost_usd,
                "fail_on_unknown_pricing": self.budget_fail_on_unknown_pricing,
            },
            "planning": {
                "max_concurrent_tasks": self.planning_max_concurrent_tasks,
                "max_decomposition_depth": self.planning_max_decomposition_depth,
                "max_replanning_iterations": self.planning_max_replanning_iterations,
                "max_step_attempts": self.planning_max_step_attempts,
                "max_plan_tokens": self.planning_max_plan_tokens,
                "max_plan_cost_usd": self.planning_max_plan_cost_usd,
                "max_plan_seconds": self.planning_max_plan_seconds,
            },
            "extensions": {
                "allowlist": list(self.extension_allowlist),
                "capabilities": list(self.extension_capabilities),
            },
        }
        if include_paths:
            snapshot["db_path"] = self.db_path
        return snapshot

    def decision_policy_defaults(self) -> DecisionPolicy:
        """The configured DecisionPolicy. Raises ValidationError when a value is invalid."""
        from .multi_agent.decision import DecisionPolicy

        return DecisionPolicy(
            min_specialists=self.decision_min_specialists,
            min_voters=self.decision_min_voters,
            threshold=self.decision_threshold,
            min_sources_per_key=self.decision_min_sources_per_key,
            min_quality=self.decision_min_quality,
            require_all_specialists=self.decision_require_all_specialists,
            required_keys=tuple(self.decision_required_keys),
            research_capability=self.decision_research_capability,
            research_tool=self.decision_research_tool,
            max_research_rounds=self.decision_max_research_rounds,
            research_requires_approval=self.decision_research_requires_approval,
        )


def _parse_list(raw: str | None) -> tuple[str, ...]:
    """Split a comma-separated environment value into a tuple of trimmed items."""
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _parse_api_keys(*raw_values: str | None) -> tuple[str, ...]:
    """Extract ordered, deduplicated non-empty API keys from env values."""
    keys: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        if not raw:
            continue
        for piece in re.split(r"[,\n]+", raw):
            cleaned = piece.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                keys.append(cleaned)
    return tuple(keys)


def _parse_bool(raw: str | None, *, default: bool, name: str) -> bool:
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    from .errors import ConfigError

    raise ConfigError(f"{name} must be a boolean (true/false)", details={"field": name})
