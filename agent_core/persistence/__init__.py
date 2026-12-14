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
    MessageRepository,
    ModelInvocationRepository,
    Repository,
    SessionRepository,
    SqliteAgentRepository,
    SqliteApprovalRepository,
    SqliteEventRepository,
    SqliteMessageRepository,
    SqliteModelInvocationRepository,
    SqliteSessionRepository,
    SqliteTaskRepository,
    SqliteToolExecutionRepository,
    SqliteToolProposalRepository,
    SqliteUnitOfWork,
    TaskRepository,
    ToolExecutionRepository,
    ToolProposalRepository,
    UnitOfWork,
)

__all__ = [
    "MIGRATIONS",
    "AgentRepository",
    "ApprovalRepository",
    "Database",
    "EventRepository",
    "MessageRepository",
    "Migration",
    "ModelInvocationRepository",
    "Repository",
    "SessionRepository",
    "SqliteAgentRepository",
    "SqliteApprovalRepository",
    "SqliteDatabase",
    "SqliteEventRepository",
    "SqliteMessageRepository",
    "SqliteModelInvocationRepository",
    "SqliteSessionRepository",
    "SqliteTaskRepository",
    "SqliteToolExecutionRepository",
    "SqliteToolProposalRepository",
    "SqliteUnitOfWork",
    "TaskRepository",
    "ToolExecutionRepository",
    "ToolProposalRepository",
    "UnitOfWork",
    "apply_migrations",
    "current_schema_version",
]
