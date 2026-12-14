"""Composition root: builds the object graph from configuration.

Nothing else in the codebase constructs services.  Wire dependencies here so
every module can receive fakes in tests and alternative implementations later.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .agents.service import AgentService
from .clock import Clock, SystemClock
from .config import Settings
from .events.bus import EventBus
from .observability.logging import JsonLogger, LogLevel, configure_logging, new_logger
from .observability.tracing import Tracer
from .persistence.database import SqliteDatabase
from .persistence.migrations import apply_migrations
from .persistence.repositories import SqliteUnitOfWork
from .runtime.executor import SequentialRuntime
from .sessions.service import SessionService
from .tasks.approvals import ApprovalService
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

    def close(self) -> None:
        self.uow.close()


def build_container(
    settings: Settings | None = None,
    *,
    registry: ToolRegistry | None = None,
    clock: Clock | None = None,
    logger: JsonLogger | None = None,
) -> Container:
    settings = settings or Settings.from_env()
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
    approvals = ApprovalService(
        uow,
        events=events,
        clock=clock,
        default_ttl_seconds=settings.approval_ttl_seconds,
    )
    tasks = TaskService(uow, events=events, approvals=approvals, clock=clock)
    runtime = SequentialRuntime(
        uow,
        tool_registry,
        tasks=tasks,
        approvals=approvals,
        events=events,
        tracer=tracer,
        logger=log,
        clock=clock,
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
    )
