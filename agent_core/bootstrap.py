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
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .agents.service import AgentService
from .clock import Clock, SystemClock
from .config import Settings
from .context.model_context import ModelContextBuilder, SecretRedactor
from .context.tokens import ContextBudget, TruncationStrategy
from .events.bus import EventBus
from .observability.logging import JsonLogger, LogLevel, configure_logging, new_logger
from .observability.tracing import Tracer
from .persistence.database import SqliteDatabase
from .persistence.migrations import apply_migrations
from .persistence.repositories import SqliteUnitOfWork
from .providers.anthropic import DEFAULT_ANTHROPIC_MODELS, AnthropicProvider
from .providers.base import ModelProvider
from .providers.config import (
    ProviderConfig,
    parse_fallback_pairs,
    provider_configs_from_env,
)
from .providers.mock import MockProvider
from .providers.registry import ProviderRegistry
from .providers.router import FallbackPolicy, ModelRouter
from .runtime.executor import SequentialRuntime
from .runtime.model_executor import ModelTaskOptions, ModelTaskRunner
from .sessions.conversation import ConversationService
from .sessions.service import SessionService
from .tasks.approvals import ApprovalService
from .tasks.proposals import ProposalService
from .tasks.service import TaskService
from .tools.builtin import make_default_registry
from .tools.registry import ToolRegistry


@dataclass
class Container:
    """Holds the wired services for one runtime instance."""

    settings: Settings
    db: SqliteDatabase
    uow: SqliteUnitOfWork
    registry: ToolRegistry
    events: EventBus
    tracer: Tracer
    logger: JsonLogger
    agents: AgentService
    sessions: SessionService
    approvals: ApprovalService
    tasks: TaskService
    runtime: SequentialRuntime
    clock: Clock
    providers: ProviderRegistry | None = None
    router: ModelRouter | None = None
    conversation: ConversationService | None = None
    proposals: ProposalService | None = None
    model_context_builder: ModelContextBuilder | None = None
    model_runner: ModelTaskRunner | None = None

    def close(self) -> None:
        self.uow.close()


def build_provider_from_config(
    config: ProviderConfig,
    *,
    clock: Clock | None = None,
    logger: JsonLogger | None = None,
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
        models = DEFAULT_ANTHROPIC_MODELS
        requested = config.extra.get("models")
        if isinstance(requested, list) and requested:
            wanted = [str(name) for name in requested]
            by_name = {spec.name: spec for spec in DEFAULT_ANTHROPIC_MODELS}
            from .providers.base import ModelCapabilities, ModelSpec

            selected: list[ModelSpec] = []
            for name in wanted:
                if name in by_name:
                    selected.append(by_name[name])
                else:
                    selected.append(
                        ModelSpec(
                            name=name,
                            description="configured model",
                            capabilities=ModelCapabilities(
                                max_context_tokens=200_000,
                                max_output_tokens=64_000,
                                streaming=True,
                                structured_output=True,
                                tool_calls=True,
                            ),
                        )
                    )
            models = tuple(selected)
        return AnthropicProvider(
            name=config.name,
            api_key=config.api_key,
            base_url=config.base_url or "https://api.anthropic.com",
            models=models,
            timeout_seconds=config.timeout_seconds,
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
    configuration snapshot.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    registry = ProviderRegistry(clock=clock)
    try:
        configs = provider_configs_from_env(source)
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
    )


def default_model_context_builder(
    settings: Settings,
    *,
    env: Mapping[str, str] | None = None,
) -> ModelContextBuilder:
    budget = ContextBudget(
        max_context_tokens=settings.context_max_tokens,
        reserve_output_tokens=max(
            1, min(settings.model_max_output_tokens, settings.context_max_tokens - 1)
        ),
        strategy=TruncationStrategy.parse(settings.context_truncation),
    )
    redactor = SecretRedactor.from_env(
        env,
        extra_secrets=(settings.api_token, settings.operator_key),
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

    agents = AgentService(uow, tool_registry, events=events, clock=clock)
    sessions = SessionService(uow, events=events, clock=clock)
    conversation = ConversationService(uow, events=events, clock=clock)
    approvals = ApprovalService(
        uow,
        events=events,
        clock=clock,
        default_ttl_seconds=settings.approval_ttl_seconds,
    )
    proposals = ProposalService(uow, events=events, clock=clock)
    tasks = TaskService(uow, events=events, approvals=approvals, proposals=proposals, clock=clock)

    providers = provider_registry or default_provider_registry(
        settings, env=env, clock=clock, logger=log
    )
    model_router = router or default_model_router(settings, providers, logger=log)
    model_context_builder = context_builder or default_model_context_builder(settings, env=env)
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
    )
    return Container(
        settings=settings,
        db=db,
        uow=uow,
        registry=tool_registry,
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
        model_context_builder=model_context_builder,
        model_runner=model_runner,
    )
