"""Persistence boundaries: database access, migrations and repository interfaces.

Persistence is isolated behind :class:`Repository` (a Protocol).  The default
implementation is SQLite (:class:`SqliteDatabase`), chosen because it is
stdlib-only, survives restarts, and needs no external service.
"""

from .database import Database, SqliteDatabase
from .migrations import MIGRATIONS, Migration, apply_migrations, current_schema_version
from .repositories import (
    AgentRepository,
    ApprovalRepository,
    EventRepository,
    Repository,
    SessionRepository,
    SqliteAgentRepository,
    SqliteApprovalRepository,
    SqliteEventRepository,
    SqliteSessionRepository,
    SqliteTaskRepository,
    SqliteToolExecutionRepository,
    SqliteUnitOfWork,
    TaskRepository,
    ToolExecutionRepository,
    UnitOfWork,
)

__all__ = [
    "MIGRATIONS",
    "AgentRepository",
    "ApprovalRepository",
    "Database",
    "EventRepository",
    "Migration",
    "Repository",
    "SessionRepository",
    "SqliteAgentRepository",
    "SqliteApprovalRepository",
    "SqliteDatabase",
    "SqliteEventRepository",
    "SqliteSessionRepository",
    "SqliteTaskRepository",
    "SqliteToolExecutionRepository",
    "SqliteUnitOfWork",
    "TaskRepository",
    "ToolExecutionRepository",
    "UnitOfWork",
    "apply_migrations",
    "current_schema_version",
]
