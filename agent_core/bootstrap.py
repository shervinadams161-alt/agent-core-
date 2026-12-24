"""Composition root: builds the object graph from configuration.

Nothing else in the codebase constructs services.  Wire dependencies here so
every module can receive fakes in tests and alternative implementations later.

Phase 2 adds the provider registry, the model router, the model context
builder, the conversation transcript, the proposal service and the model task
runner.  Provider configurations come from the environment
(:func:`agent_core.providers.config.provider_configs_from_env`); tests can
inject a fully custom :class:`ProviderRegistry` / :class:`ModelRouter`.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .agents.lifecycle import AgentLifecycleService
from .agents.service import AgentService
from .clock import Clock, SystemClock, format_iso
from .config import Settings
from .context.model_context import ModelContextBuilder, SecretRedactor
from .context.tokens import ContextBudget, TruncationStrategy
from .events.bus import EventBus
from .knowledge import (
    HybridKnowledgeRetriever,
    KnowledgeService,
    ResearchOrchestrator,
    SqliteKnowledgeIndex,
    SqliteResearchStore,
)
from .memory.embeddings import DeterministicHashEmbedding
from .memory.hybrid import ContextOptimizer, HybridMemoryRetriever, MemoryConsolidator
from .memory.service import MemoryService
from .memory.store import MemoryStore
from .multi_agent import AgentMessageBus, CapabilityRegistry, MissionStore, SupervisorAgent
from .multi_agent.artifacts import ArtifactStore
from .multi_agent.conversations import ConversationStore
from .multi_agent.missions import MissionService
from .multi_agent.reasoning_bridge import MissionReasoningCoordinator
from .multi_agent.requests import MissionRequestStore
from .multi_agent.scheduler import MissionScheduler, SchedulerConfig
from .multi_agent.shared_memory import SharedMemoryHub, namespace_read_gate
from .observability.diagnostics import Diagnostics
from .observability.evaluation import SystemEvaluator
from .observability.export import (
    ObservabilityExportPipeline,
    TelemetryExporter,
    format_audit_export,
    format_otlp_span,
)
from .observability.logging import JsonLogger, LogLevel, configure_logging, new_logger
from .observability.metrics import MetricsRegistry
from .observability.ratelimit import FixedWindowRateLimiter
from .observability.redaction import register_secrets
from .observability.statistics import PersistedStatistics
from .observability.tracing import Tracer
from .permissions.identity import TokenAuthority
from .permissions.revocation import SqliteRevocationStore
from .persistence.database import SqliteDatabase
from .persistence.memory_store import SqliteMemoryStore
from .persistence.migrations import apply_migrations
from .persistence.repositories import SqliteUnitOfWork
from .planning import (
    DagPlanExecutor,
    PlanExecutor,
    PlanningLimits,
    PlanningService,
    PlanVerifier,
    SqlitePlanStore,
)
from .planning.mission_bridge import MissionPlanBridge
from .providers.anthropic import DEFAULT_ANTHROPIC_MODELS, AnthropicProvider
from .providers.base import ModelCapabilities, ModelProvider, ModelSpec
from .providers.config import (
    ProviderConfig,
    parse_fallback_pairs,
    provider_configs_from_env,
)
from .providers.gemini import DEFAULT_GEMINI_MODELS, GeminiProvider
from .providers.intelligence import (
    BudgetLedger,
    BudgetLimits,
    CircuitBreaker,
    PricingCatalog,
    ProviderPerformanceTracker,
)
from .providers.mock import MockProvider
from .providers.rate_limiter import KeyCooldownPool
from .providers.registry import ProviderRegistry
from .providers.router import FallbackPolicy, ModelRouter
from .reasoning import (
    GoalManager,
    GoalRunner,
    ModelRouterDecisionModel,
    PlanningEngine,
    ReasoningConfig,
    ReasoningLifecycleEngine,
    ReasoningLifecycleService,
    SqliteReasoningSessionStore,
    ToolFeedbackExecutor,
)
from .reasoning.bridge import ReasoningOrchestrationBridge, ThreadPoolPlanOrchestrator
from .runtime.executor import SequentialRuntime
from .runtime.model_executor import ModelTaskOptions, ModelTaskRunner
from .runtime.worker import TaskWorker
from .sessions.conversation import ConversationService
from .sessions.service import SessionService
from .tasks.approvals import ApprovalService
from .tasks.proposals import ProposalService
from .tasks.queue import TaskQueue
from .tasks.service import TaskService
from .tasks.steps import StepService
from .tools.builtin import make_default_registry
from .tools.extensions import ExtensionHost
from .tools.governance import ToolGovernanceService
from .tools.intelligence import SqliteToolIdempotencyStore, ToolHealthMonitor, ToolIdempotencyStore
from .tools.memory import MemoryRecallTool, MemoryRememberTool
from .tools.registry import ToolRegistry
from .workflow import SqliteWorkflowStore, WorkflowEngine


@dataclass
class Container:
    """Holds the wired services for one runtime instance."""

    settings: Settings
    db: SqliteDatabase
    uow: SqliteUnitOfWork
    registry: ToolRegistry
    tool_governance: ToolGovernanceService
    extensions: ExtensionHost
    events: EventBus
    tracer: Tracer
    logger: JsonLogger
    agents: AgentService
    sessions: SessionService
    approvals: ApprovalService
    tasks: TaskService
    runtime: SequentialRuntime
    clock: Clock
    memories: MemoryService
    memory_store: MemoryStore
    providers: ProviderRegistry | None = None
    router: ModelRouter | None = None
    conversation: ConversationService | None = None
    proposals: ProposalService | None = None
    steps: StepService | None = None
    queue: TaskQueue | None = None
    worker: TaskWorker | None = None
    model_context_builder: ModelContextBuilder | None = None
    model_runner: ModelTaskRunner | None = None
    # ---- Phase 3 Increments 4-5: observability and agent lifecycle ----
    agent_lifecycle: AgentLifecycleService | None = None
    metrics: MetricsRegistry | None = None
    observability_pipeline: ObservabilityExportPipeline | None = None
    statistics: PersistedStatistics | None = None
    rate_limiter: FixedWindowRateLimiter | None = None
    diagnostics: Diagnostics | None = None
    # ---- Phase 4+ Unified Platform Subsystems ----
    goal_manager: GoalManager | None = None
    planning_engine: PlanningEngine | None = None
    goal_runner: GoalRunner | None = None
    reasoning_bridge: ReasoningOrchestrationBridge | None = None
    reasoning_session_store: SqliteReasoningSessionStore | None = None
    reasoning_tool_executor: ToolFeedbackExecutor | None = None
    reasoning_lifecycle: ReasoningLifecycleEngine | None = None
    reasoning_model: ModelRouterDecisionModel | None = None
    reasoning_service: ReasoningLifecycleService | None = None
    plan_orchestrator: ThreadPoolPlanOrchestrator | None = None
    hybrid_memory: HybridMemoryRetriever | None = None
    memory_consolidator: MemoryConsolidator | None = None
    # ---- Scoped knowledge ingestion, retrieval and research ----
    knowledge_index: SqliteKnowledgeIndex | None = None
    knowledge_retriever: HybridKnowledgeRetriever | None = None
    knowledge_research: SqliteResearchStore | None = None
    knowledge: KnowledgeService | None = None
    capability_registry: CapabilityRegistry | None = None
    agent_bus: AgentMessageBus | None = None
    supervisor: SupervisorAgent | None = None
    # ---- Mission 5: external-worker missions, durable requests, and approvals ----
    mission_requests: MissionRequestStore | None = None
    missions: MissionService | None = None
    mission_reasoning: MissionReasoningCoordinator | None = None
    #: Background advancement of missions (None when the scheduler is not constructed).
    mission_scheduler: MissionScheduler | None = None
    #: The one durable mission store; the scheduler and the service share it.
    mission_store: MissionStore | None = None
    # ---- Mission 3: shared memory and artifact store ----
    artifacts: ArtifactStore | None = None
    shared_memory: SharedMemoryHub | None = None
    workflow_store: SqliteWorkflowStore | None = None
    workflow_engine: WorkflowEngine | None = None
    plan_store: SqlitePlanStore | None = None
    plan_executor: PlanExecutor | None = None
    mission_plan_bridge: MissionPlanBridge | None = None
    planning: PlanningService | None = None
    circuit_breaker: CircuitBreaker | None = None
    budget_ledger: BudgetLedger | None = None
    provider_performance: ProviderPerformanceTracker | None = None
    tool_idempotency: ToolIdempotencyStore | SqliteToolIdempotencyStore | None = None
    tool_health: ToolHealthMonitor | None = None
    token_authority: TokenAuthority | None = None
    system_evaluator: SystemEvaluator | None = None
    # ---- Maturity Phase 1: optional runtime subsystems ----
    model_rate_limiter: Any = None
    gemini_key_pool: Any = None
    persona: Any = None
    adaptive_behavior: Any = None
    persona_ui: Any = None
    task_model_policy: Any = None
    execution_router: Any = None
    browser_manager: Any = None

    def close(self) -> None:
        # The scheduler owns a database-backed background loop too.  Stop it before
        # closing the connection; stop() is idempotent for the serve shutdown path.
        if self.mission_scheduler is not None and self.mission_scheduler.running:
            self.mission_scheduler.stop()
        if self.worker is not None and self.worker.running:
            self.worker.stop()  # never close the database under a running loop
        if self.plan_orchestrator is not None:
            self.plan_orchestrator.close()
        if self.observability_pipeline is not None:
            self.observability_pipeline.shutdown()
        if self.browser_manager is not None and self.browser_manager.is_open:
            try:
                self.browser_manager.close()
            except Exception as exc:  # a browser failure must not keep the database open
                self.logger.warning("browser_close_failed", error_type=type(exc).__name__)
        self.uow.close()


def _configured_models(
    defaults: tuple[ModelSpec, ...],
    requested: object,
    *,
    fallback_capabilities: ModelCapabilities,
) -> tuple[ModelSpec, ...]:
    """Resolve ``extra["models"]`` against a built-in catalogue.

    Known names keep their declared capabilities; unknown names are exposed
    with conservative ``fallback_capabilities`` so the operator's explicit
    choice is never silently substituted.
    """
    if not isinstance(requested, list) or not requested:
        return defaults
    by_name = {spec.name: spec for spec in defaults}
    selected: list[ModelSpec] = []
    for name in (str(entry) for entry in requested):
        if name in by_name:
            selected.append(by_name[name])
        else:
            selected.append(
                ModelSpec(
                    name=name,
                    description="configured model",
                    capabilities=fallback_capabilities,
                )
            )
    return tuple(selected)


def _env_has_gemini_key(source: Mapping[str, str]) -> bool:
    return bool(
        source.get("GEMINI_API_KEY", "").strip()
        or source.get("AGENT_CORE_GEMINI_API_KEY", "").strip()
        or source.get("GEMINI_API_KEYS", "").strip()
    )


def _env_secret_values(source: Mapping[str, str], key: str) -> tuple[str, ...]:
    raw = source.get(key)
    if not raw or len(raw.strip()) < 6:
        return ()
    if key.upper().endswith("KEYS"):
        return tuple(piece.strip() for piece in re.split(r"[,\n]+", raw) if len(piece.strip()) >= 6)
    return (raw.strip(),)


def build_provider_from_config(
    config: ProviderConfig,
    *,
    clock: Clock | None = None,
    logger: JsonLogger | None = None,
    key_pool: KeyCooldownPool | None = None,
) -> ModelProvider:
    """Construct a concrete provider for a validated :class:`ProviderConfig`."""
    config.validate()
    if config.kind == "mock":
        return MockProvider(
            name=config.name,
            api_key=config.api_key,
            clock=clock,
        )
    if config.kind == "anthropic":
        models = _configured_models(
            DEFAULT_ANTHROPIC_MODELS,
            config.extra.get("models"),
            fallback_capabilities=ModelCapabilities(
                max_context_tokens=200_000,
                max_output_tokens=64_000,
                streaming=True,
                structured_output=True,
                tool_calls=True,
            ),
        )
        return AnthropicProvider(
            name=config.name,
            api_key=config.api_key,
            base_url=config.base_url or "https://api.anthropic.com",
            models=models,
            timeout_seconds=config.timeout_seconds,
            logger=logger,
        )
    if config.kind == "gemini":
        models = _configured_models(
            DEFAULT_GEMINI_MODELS,
            config.extra.get("models"),
            fallback_capabilities=ModelCapabilities(
                max_context_tokens=1_048_576,
                max_output_tokens=65_536,
                streaming=True,
                structured_output=True,
                tool_calls=True,
            ),
        )
        thinking_level = config.extra.get("thinking_level")
        effective_keys = config.effective_api_keys
        resolved_pool: KeyCooldownPool | None = key_pool
        if resolved_pool is None and len(effective_keys) >= 2:
            resolved_pool = KeyCooldownPool(
                effective_keys,
                default_cooldown_seconds=config.cooldown_seconds,
            )
        return GeminiProvider(
            name=config.name,
            api_key=config.api_key,
            api_keys=config.api_keys if len(effective_keys) >= 2 else None,
            key_pool=resolved_pool,
            base_url=config.base_url or "https://generativelanguage.googleapis.com",
            models=models,
            timeout_seconds=config.timeout_seconds,
            thinking_level=str(thinking_level) if thinking_level else None,
            key_cooldown_seconds=config.cooldown_seconds,
            logger=logger,
        )
    raise ValueError(f"unsupported provider kind: {config.kind}")  # pragma: no cover


def default_provider_registry(
    settings: Settings,
    *,
    env: Mapping[str, str] | None = None,
    clock: Clock | None = None,
    logger: JsonLogger | None = None,
) -> ProviderRegistry:
    """Build the provider registry from environment configuration.

    Environment variables are read only for provider configuration; credentials
    stay inside the provider instance and never enter the container's public
    configuration snapshot.  The implicit ``mock`` provider that makes a fresh
    checkout work offline is **not** registered under the ``production``
    profile: there, a mock provider exists only if ``AGENT_CORE_MOCK_PROVIDERS``
    names one explicitly.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    effective_env: dict[str, str] = dict(source)
    gemini_disabled = effective_env.get("AGENT_CORE_GEMINI_ENABLED", "").strip().lower() in (
        "0",
        "false",
        "no",
        "off",
    )
    if (
        settings.gemini_api_keys
        and settings.model_provider == "gemini"
        and not _env_has_gemini_key(effective_env)
        and not gemini_disabled
    ):
        effective_env["GEMINI_API_KEYS"] = ",".join(settings.gemini_api_keys)
    registry = ProviderRegistry(clock=clock)
    try:
        configs = provider_configs_from_env(
            effective_env, include_mock_default=not settings.is_production
        )
    except Exception:
        # Provider configuration errors are surfaced when the container is built.
        raise
    for config in configs:
        registry.register(build_provider_from_config(config, clock=clock, logger=logger), config)
    return registry


def default_model_router(
    settings: Settings,
    registry: ProviderRegistry,
    *,
    logger: JsonLogger | None = None,
    circuit_breaker: CircuitBreaker | None = None,
    budget_ledger: BudgetLedger | None = None,
    performance_tracker: ProviderPerformanceTracker | None = None,
    rate_limiter: Any = None,
    pricing_catalog: PricingCatalog | None = None,
) -> ModelRouter:
    fallback = FallbackPolicy.from_pairs(parse_fallback_pairs(settings.model_fallbacks))
    retry_policy = None
    from .providers.config import RetryPolicy

    retry_policy = RetryPolicy(
        max_attempts=settings.model_max_retries + 1,
        base_delay_seconds=settings.model_retry_base_delay_seconds,
    )
    return ModelRouter(
        registry,
        default_provider=settings.model_provider,
        default_model=settings.model,
        fallback=fallback,
        retry_policy=retry_policy,
        logger=logger,
        circuit_breaker=circuit_breaker,
        budget_ledger=budget_ledger,
        performance_tracker=performance_tracker,
        rate_limiter=rate_limiter,
        pricing_catalog=pricing_catalog,
    )


def default_model_context_builder(
    settings: Settings,
    *,
    env: Mapping[str, str] | None = None,
    extra_secrets: Iterable[str | None] = (),
) -> ModelContextBuilder:
    budget = ContextBudget(
        max_context_tokens=settings.context_max_tokens,
        reserve_output_tokens=max(
            1, min(settings.model_max_output_tokens, settings.context_max_tokens - 1)
        ),
        strategy=TruncationStrategy.parse(settings.context_truncation),
    )
    source: Mapping[str, str] = os.environ if env is None else env
    redactor = SecretRedactor.from_env(
        env,
        extra_secrets=(
            settings.api_token,
            settings.operator_key,
            *_env_secret_values(source, "GEMINI_API_KEY"),
            *_env_secret_values(source, "AGENT_CORE_GEMINI_API_KEY"),
            *_env_secret_values(source, "GEMINI_API_KEYS"),
            *settings.gemini_api_keys,
            *extra_secrets,
        ),
    )
    return ModelContextBuilder(budget=budget, redactor=redactor)


def build_container(
    settings: Settings | None = None,
    *,
    registry: ToolRegistry | None = None,
    clock: Clock | None = None,
    logger: JsonLogger | None = None,
    env: Mapping[str, str] | None = None,
    provider_registry: ProviderRegistry | None = None,
    router: ModelRouter | None = None,
    context_builder: ModelContextBuilder | None = None,
    memory_store: MemoryStore | None = None,
    telemetry_exporter: TelemetryExporter | None = None,
) -> Container:
    settings = settings or Settings.from_env(env)
    settings.validate()
    configure_logging(LogLevel.from_name(settings.log_level))
    clock = clock or SystemClock()
    log = logger or new_logger("agent_core")

    db = SqliteDatabase(Path(settings.db_path))
    apply_migrations(db)
    uow = SqliteUnitOfWork(db)

    tool_registry = registry or make_default_registry()
    events = EventBus(uow.events, clock=clock)
    tracer = Tracer()
    tool_governance = ToolGovernanceService(tool_registry, events=events, clock=clock)
    # No extension is activated here: the host only knows how to enforce the
    # allowlist for extensions an embedder chooses to activate.
    extensions = ExtensionHost(
        tool_registry,
        events=events,
        allowlist=settings.extension_allowlist,
        allowed_capabilities=settings.extension_capabilities,
        clock=clock,
    )

    agents = AgentService(uow, tool_registry, events=events, clock=clock)
    sessions = SessionService(
        uow, events=events, clock=clock, default_ttl_seconds=settings.session_ttl_seconds
    )
    conversation = ConversationService(uow, events=events, clock=clock)
    resolved_memory_store = memory_store or SqliteMemoryStore(db)
    memories = MemoryService(
        resolved_memory_store,
        events=events,
        clock=clock,
        max_records_per_agent=settings.memory_max_records_per_agent,
        shared_read_gate=namespace_read_gate(db),
    )
    shared_memory = SharedMemoryHub(db, memories, events=events)
    # Memory tools need the service, so they are registered here rather than
    # in the default registry; a caller-supplied registry gets them too.
    for tool in (MemoryRememberTool(memories), MemoryRecallTool(memories)):
        if not tool_registry.has(tool.spec.name):
            tool_registry.register(tool)
    approvals = ApprovalService(
        uow,
        events=events,
        clock=clock,
        default_ttl_seconds=settings.approval_ttl_seconds,
    )
    proposals = ProposalService(uow, events=events, clock=clock)
    steps = StepService(uow, events=events, clock=clock)
    tasks = TaskService(
        uow,
        events=events,
        approvals=approvals,
        proposals=proposals,
        steps=steps,
        sessions=sessions,
        clock=clock,
        retry_base_delay_seconds=settings.task_retry_base_delay_seconds,
        retry_max_delay_seconds=settings.task_retry_max_delay_seconds,
        agent_max_concurrent_tasks=settings.agent_max_concurrent_tasks,
    )

    providers = provider_registry or default_provider_registry(
        settings, env=env, clock=clock, logger=log
    )
    source_env: Mapping[str, str] = os.environ if env is None else env
    provider_secrets = tuple(key for c in providers.configs() for key in c.effective_api_keys)
    # Every credential this process holds becomes a known secret for the shared
    # redactor, so it is scrubbed from logs, diagnostics and model context even
    # when it does not look like a credential.
    register_secrets(
        (
            settings.api_token,
            settings.operator_key,
            *settings.gemini_api_keys,
            *_env_secret_values(source_env, "GEMINI_API_KEY"),
            *_env_secret_values(source_env, "AGENT_CORE_GEMINI_API_KEY"),
            *_env_secret_values(source_env, "GEMINI_API_KEYS"),
            *provider_secrets,
        )
    )
    circuit_breaker = CircuitBreaker()
    budget_ledger = BudgetLedger(
        BudgetLimits(
            max_tokens=settings.budget_max_tokens,
            max_cost_usd=settings.budget_max_cost_usd,
            fail_on_unknown_pricing=settings.budget_fail_on_unknown_pricing,
        ),
        database=db,
    )
    provider_performance = ProviderPerformanceTracker()
    tool_idempotency = SqliteToolIdempotencyStore(db)
    tool_health = ToolHealthMonitor()
    workflow_store = SqliteWorkflowStore(db)
    plan_store = SqlitePlanStore(db)
    emb_provider = (
        DeterministicHashEmbedding()
        if settings.embedding_provider == "deterministic_hash"
        else None
    )
    hybrid_memory = (
        HybridMemoryRetriever(
            memories,
            embedding_provider=emb_provider,
            semantic_weight=settings.hybrid_memory_semantic_weight,
            use_embeddings=settings.embedding_provider != "none",
        )
        if settings.hybrid_memory_enabled
        else None
    )
    memory_consolidator = MemoryConsolidator(
        memories,
        embedding_provider=emb_provider,
        use_embeddings=settings.embedding_provider != "none",
    )
    knowledge_index = SqliteKnowledgeIndex(db, clock=clock)
    knowledge_retriever = HybridKnowledgeRetriever(
        knowledge_index,
        provider=emb_provider,
        use_embeddings=settings.embedding_provider != "none",
    )
    knowledge_research = SqliteResearchStore(knowledge_index)
    knowledge_orchestrator = ResearchOrchestrator(knowledge_research, knowledge_retriever)
    knowledge = KnowledgeService(
        knowledge_index,
        knowledge_retriever,
        knowledge_research,
        knowledge_orchestrator,
        events=events,
        clock=clock,
    )
    from .execution.tool_adapters import register_workspace_tools
    from .runtime_wiring import (
        build_browser_manager,
        build_execution_router,
        build_gemini_key_pool,
        build_model_rate_limiter,
        build_persona_bundle,
    )

    model_rate_limiter = build_model_rate_limiter(settings)
    gemini_key_pool = build_gemini_key_pool(settings, env=env)
    if providers.has("gemini"):
        provider_pool = getattr(providers.get("gemini"), "key_pool", None)
        if provider_pool is not None:
            gemini_key_pool = provider_pool
    persona, adaptive_behavior, persona_ui, task_model_policy = build_persona_bundle(settings)
    execution_router = build_execution_router(settings)
    browser_manager = build_browser_manager(settings)
    if settings.enable_workspace_tools:
        register_workspace_tools(
            tool_registry,
            execution_router=execution_router,
            workspace_root=Path(settings.workspace_root),
            browser_manager=browser_manager,
        )

    model_router = router or default_model_router(
        settings,
        providers,
        logger=log,
        circuit_breaker=circuit_breaker,
        rate_limiter=model_rate_limiter,
        budget_ledger=budget_ledger,
        performance_tracker=provider_performance,
    )
    model_context_builder = context_builder or default_model_context_builder(
        settings,
        env=env,
        extra_secrets=provider_secrets,
    )
    model_options = ModelTaskOptions(
        streaming=settings.model_streaming,
        default_max_output_tokens=settings.model_max_output_tokens,
        timeout_seconds=settings.model_timeout_seconds,
    )
    model_runner = ModelTaskRunner(
        uow,
        tool_registry,
        tasks=tasks,
        approvals=approvals,
        proposals=proposals,
        conversation=conversation,
        context_builder=model_context_builder,
        router=model_router,
        events=events,
        tracer=tracer,
        options=model_options,
        memories=memories,
        hybrid_memory=hybrid_memory,
        context_optimizer=ContextOptimizer(),
        memory_max_tokens=settings.memory_max_tokens,
        memory_limit=settings.memory_retrieval_limit,
        logger=log,
        clock=clock,
    )
    runtime = SequentialRuntime(
        uow,
        tool_registry,
        tasks=tasks,
        approvals=approvals,
        events=events,
        tracer=tracer,
        logger=log,
        clock=clock,
        model_runner=model_runner,
        steps=steps,
        tool_idempotency=tool_idempotency,
        tool_health=tool_health,
    )
    queue = TaskQueue(tasks, clock=clock)
    metrics = MetricsRegistry(clock=clock)
    observability_pipeline = None
    if telemetry_exporter is not None:
        observability_pipeline = ObservabilityExportPipeline(
            telemetry_exporter,
            service_name="agent-core",
        )

        def _export_event(record: Any) -> None:
            try:
                observability_pipeline.enqueue_event(
                    format_audit_export(
                        category=record.aggregate_type,
                        action=record.event_type,
                        timestamp_unix=record.occurred_at.timestamp(),
                        trace_id=record.trace_id,
                        attributes=record.payload,
                    )
                )
            except Exception:
                # Persistence and core event subscribers are independent from exporter health.
                return

        events.subscribe(_export_event)

        def _export_span(span: Any) -> None:
            observability_pipeline.enqueue_span(
                format_otlp_span(
                    trace_id=span.trace_id,
                    span_id=span.span_id,
                    name=span.name,
                    started_at_unix=span.started_at,
                    duration_ms=span.duration_ms,
                    attributes=span.attributes,
                )
            )

        tracer.set_export_callback(_export_span)
        observability_pipeline.start(metrics_provider=metrics.snapshot)
    statistics = PersistedStatistics(db)
    rate_limiter = (
        FixedWindowRateLimiter(settings.api_rate_limit_per_minute)
        if settings.api_rate_limit_per_minute > 0
        else None
    )
    worker = TaskWorker(
        queue=queue,
        tasks=tasks,
        runtime=runtime,
        sessions=sessions,
        clock=clock,
        logger=log,
        poll_interval_seconds=settings.worker_poll_interval_seconds,
        batch_size=settings.worker_batch_size,
        concurrency=settings.worker_concurrency,
        metrics=metrics,
        # Embedded next to an API that can execute tasks directly, so a
        # running task is not necessarily an orphan.
        recover_on_start=False,
    )
    capability_registry = CapabilityRegistry()
    # Default-deny: a sender may reach only the workers the supervisor registers.
    # Conversations persist in the same database, so peer history survives a restart.
    conversation_store = ConversationStore(db, now=lambda: format_iso(clock.now()))
    agent_bus = AgentMessageBus(
        events=events,
        default_deny=True,
        store=conversation_store,
        clock=lambda: format_iso(clock.now()),
    )
    artifact_store = ArtifactStore(
        db,
        settings.artifact_root,
        max_bytes=settings.artifact_max_bytes,
        events=events,
        # Grant expiry must follow the same clock as the rest of the runtime.
        clock=lambda: clock.now(),
    )
    mission_store = MissionStore(db, resume_max_age_seconds=settings.mission_resume_max_age_seconds)
    supervisor = SupervisorAgent(
        "supervisor",
        capability_registry,
        agent_bus,
        events=events,
        mission_store=mission_store,
        metrics=metrics,
        artifacts=artifact_store,
        model_router=model_router,
    )
    mission_requests = MissionRequestStore(
        db,
        ttl_seconds=settings.mission_request_ttl_seconds,
        events=events,
        clock=lambda: format_iso(clock.now()),
        lease_seconds=settings.mission_worker_lease_seconds,
        metrics=metrics,
        approvals=approvals,
    )
    distributed = None
    if settings.distributed_dispatch_enabled:
        from .distributed.mission_dispatch import DistributedMissionDispatch
        from .distributed.transport import SqlTransport

        distributed = DistributedMissionDispatch(
            db=db,
            transport=SqlTransport(
                db,
                clock=clock,
                lease_seconds=settings.distributed_lease_seconds,
                max_attempts=settings.distributed_max_attempts,
            ),
            requests=mission_requests,
            node_timeout_seconds=settings.distributed_node_timeout_seconds,
        )
    missions = MissionService(
        db=db,
        supervisor=supervisor,
        requests=mission_requests,
        approvals=approvals,
        agents=agents,
        sessions=sessions,
        tasks=tasks,
        mission_store=mission_store,
        clock=lambda: format_iso(clock.now()),
        distributed=distributed,
        metrics=metrics,
        max_active_missions=settings.mission_max_active,
        max_redispatch=settings.mission_max_redispatch,
    )
    mission_scheduler = MissionScheduler(
        db=db,
        missions=missions,
        requests=mission_requests,
        store=mission_store,
        distributed=distributed,
        metrics=metrics,
        registry=supervisor.registry,
        budget_ledger=budget_ledger,
        artifact_store=artifact_store,
        config=SchedulerConfig(
            concurrency=settings.mission_scheduler_concurrency,
            poll_interval_seconds=settings.mission_scheduler_poll_interval_seconds,
            claim_lease_seconds=settings.mission_claim_lease_seconds,
            max_attempts=settings.mission_max_attempts,
            backoff_base_seconds=settings.mission_backoff_base_seconds,
            backoff_max_seconds=settings.mission_backoff_max_seconds,
            parked_poll_max_seconds=settings.mission_parked_poll_max_seconds,
            retention_seconds=settings.mission_retention_seconds,
            prune_batch=settings.mission_prune_batch,
            budget_stale_seconds=settings.budget_reservation_stale_seconds,
        ),
        clock=lambda: format_iso(clock.now()),
        logger=logger,
    )
    planning_limits = PlanningLimits(
        max_steps=20,
        max_decomposition_depth=settings.planning_max_decomposition_depth,
        max_concurrent_tasks=settings.planning_max_concurrent_tasks,
        max_replanning_iterations=settings.planning_max_replanning_iterations,
        max_step_attempts=settings.planning_max_step_attempts,
        max_plan_tokens=settings.planning_max_plan_tokens,
        max_plan_cost_usd=settings.planning_max_plan_cost_usd,
        max_plan_seconds=settings.planning_max_plan_seconds,
    )
    plan_executor = PlanExecutor(
        store=plan_store,
        tasks=tasks,
        runtime=runtime,
        agents=agents,
        sessions=sessions,
        approvals=approvals,
        events=events,
        verifier=PlanVerifier.from_registry(tool_registry),
        clock=clock,
        logger=log,
        registry=tool_registry,
    )
    dag_executor = DagPlanExecutor(
        store=plan_store,
        tasks=tasks,
        runtime=runtime,
        agents=agents,
        sessions=sessions,
        approvals=approvals,
        events=events,
        verifier=PlanVerifier.from_registry(tool_registry),
        resolver=plan_executor._resolve_agent,
        limits=planning_limits,
        supervisor=supervisor,
        model_invocations=uow.model_invocations,
        budget_ledger=budget_ledger,
        clock=clock,
        logger=log,
        registry=tool_registry,
        mission_service=missions,
    )
    # Scheduler ticks reconstruct the same generated-step executor after a restart.
    from .planning.dag_review import DagReviewCoordinator

    missions.set_dag_executor_factory(
        lambda mission: DagReviewCoordinator(dag_executor).executor_for_mission(mission)
    )
    missions.set_dag_mirror(
        lambda mission_id: DagReviewCoordinator(dag_executor).mirror_mission(mission_id)
    )
    mission_plan_bridge = MissionPlanBridge(
        db=db,
        store=plan_store,
        missions=missions,
        tools=tool_registry,
        clock=clock,
    )
    plan_executor.set_dag_executor(dag_executor)
    plan_executor.set_mission_bridge(mission_plan_bridge)
    # The mirror is a read model: a mission change re-derives the plan it belongs to.
    missions.add_observer(mission_plan_bridge.on_mission_changed)
    planning = PlanningService(
        store=plan_store,
        registry=tool_registry,
        events=events,
        router=model_router,
        agents=agents,
        executor=plan_executor,
        clock=clock,
        logger=log,
        model_max_output_tokens=min(2048, max(1024, settings.model_max_output_tokens)),
        model_timeout_seconds=settings.model_timeout_seconds,
        limits=planning_limits,
        budget_ledger=budget_ledger,
        model_invocations=uow.model_invocations,
    )
    goal_manager = GoalManager()
    planning_engine = PlanningEngine(ReasoningConfig())
    plan_orchestrator = ThreadPoolPlanOrchestrator()
    reasoning_session_store = SqliteReasoningSessionStore(db)
    reasoning_tool_executor = ToolFeedbackExecutor(
        tool_registry,
        agent_service=agents,
        idempotency_store=tool_idempotency,
        approval_service=approvals,
        events=events,
    )
    reasoning_lifecycle = ReasoningLifecycleEngine(
        reasoning_session_store,
        reasoning_tool_executor,
        events=events,
        budget_ledger=budget_ledger,
        memory_service=memories,
    )
    reasoning_model = (
        ModelRouterDecisionModel(
            model_router,
            budget_ledger=budget_ledger,
            default_timeout_seconds=settings.model_timeout_seconds,
        )
        if model_router is not None
        else None
    )
    reasoning_service = ReasoningLifecycleService(
        reasoning_session_store,
        reasoning_lifecycle,
        default_model=reasoning_model,
        approvals=approvals,
        budget_ledger=budget_ledger,
        uow=uow,
    )
    mission_reasoning = (
        MissionReasoningCoordinator(
            missions,
            reasoning_service,
            budget_ledger=budget_ledger,
            events=events,
        )
        if missions is not None
        else None
    )
    return Container(
        settings=settings,
        db=db,
        uow=uow,
        artifacts=artifact_store,
        shared_memory=shared_memory,
        registry=tool_registry,
        tool_governance=tool_governance,
        extensions=extensions,
        events=events,
        tracer=tracer,
        logger=log,
        agents=agents,
        sessions=sessions,
        approvals=approvals,
        tasks=tasks,
        runtime=runtime,
        clock=clock,
        providers=providers,
        router=model_router,
        conversation=conversation,
        proposals=proposals,
        steps=steps,
        queue=queue,
        worker=worker,
        model_context_builder=model_context_builder,
        model_runner=model_runner,
        memories=memories,
        memory_store=resolved_memory_store,
        agent_lifecycle=AgentLifecycleService(
            uow,
            agents=agents,
            tasks=tasks,
            registry=tool_registry,
            memory_store=resolved_memory_store,
            providers=providers,
            events=events,
            clock=clock,
            stuck_after_seconds=settings.diagnostics_stuck_task_seconds,
        ),
        metrics=metrics,
        observability_pipeline=observability_pipeline,
        statistics=statistics,
        rate_limiter=rate_limiter,
        diagnostics=Diagnostics(
            db,
            statistics=statistics,
            metrics=metrics,
            settings=settings,
            clock=clock,
            providers=providers,
            registry=tool_registry,
            worker=worker,
            budget_ledger=budget_ledger,
        ),
        goal_manager=goal_manager,
        planning_engine=planning_engine,
        plan_orchestrator=plan_orchestrator,
        goal_runner=GoalRunner(goal_manager, plan_orchestrator, planning_engine=planning_engine),
        reasoning_bridge=ReasoningOrchestrationBridge(
            tasks, events=events, tool_registry=tool_registry, agent_service=agents
        ),
        reasoning_session_store=reasoning_session_store,
        reasoning_tool_executor=reasoning_tool_executor,
        reasoning_lifecycle=reasoning_lifecycle,
        reasoning_model=reasoning_model,
        reasoning_service=reasoning_service,
        hybrid_memory=hybrid_memory,
        memory_consolidator=memory_consolidator,
        knowledge_index=knowledge_index,
        knowledge_retriever=knowledge_retriever,
        knowledge_research=knowledge_research,
        knowledge=knowledge,
        capability_registry=capability_registry,
        agent_bus=agent_bus,
        supervisor=supervisor,
        mission_requests=mission_requests,
        missions=missions,
        mission_reasoning=mission_reasoning,
        mission_scheduler=mission_scheduler,
        mission_store=mission_store,
        workflow_store=workflow_store,
        workflow_engine=WorkflowEngine(store=workflow_store, idempotency_store=tool_idempotency),
        plan_store=plan_store,
        plan_executor=plan_executor,
        mission_plan_bridge=mission_plan_bridge,
        planning=planning,
        circuit_breaker=circuit_breaker,
        budget_ledger=budget_ledger,
        provider_performance=provider_performance,
        tool_idempotency=tool_idempotency,
        tool_health=tool_health,
        token_authority=(
            TokenAuthority(
                settings.token_signing_secret,
                revocation_store=SqliteRevocationStore(db, clock=lambda: clock.now().timestamp()),
            )
            if settings.token_signing_secret
            else (
                None
                if settings.env == "production"
                else TokenAuthority(__import__("secrets").token_urlsafe(32))
            )
        ),
        system_evaluator=SystemEvaluator(),
        model_rate_limiter=model_rate_limiter,
        gemini_key_pool=gemini_key_pool,
        persona=persona,
        adaptive_behavior=adaptive_behavior,
        persona_ui=persona_ui,
        task_model_policy=task_model_policy,
        execution_router=execution_router,
        browser_manager=browser_manager,
    )
