"""Typed domain models shared across modules.

All entities are immutable dataclasses.  Mutable state lives only in the
repository; services return new copies after each transition.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import Any


class AgentStatus(StrEnum):
    REGISTERED = "registered"
    READY = "ready"
    BUSY = "busy"
    SUSPENDED = "suspended"
    FAILED = "failed"
    ARCHIVED = "archived"


class SessionStatus(StrEnum):
    CREATED = "created"
    ACTIVE = "active"
    IDLE = "idle"
    CLOSED = "closed"
    FAILED = "failed"


class TaskStatus(StrEnum):
    CREATED = "created"
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    CONSUMED = "consumed"


@dataclass(frozen=True, slots=True)
class Agent:
    id: str
    name: str
    description: str
    version: str
    status: AgentStatus
    capabilities: tuple[str, ...]
    allowed_tools: frozenset[str]
    max_tool_calls_per_task: int
    created_at: datetime
    updated_at: datetime
    status_reason: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def with_status(self, status: AgentStatus, *, at: datetime, reason: str | None = None) -> Agent:
        return replace(self, status=status, updated_at=at, status_reason=reason)

    def with_permissions(self, allowed_tools: frozenset[str], *, at: datetime) -> Agent:
        return replace(self, allowed_tools=allowed_tools, updated_at=at)

    def to_dict(self) -> dict[str, Any]:
        from .clock import format_iso

        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "status": self.status.value,
            "status_reason": self.status_reason,
            "capabilities": list(self.capabilities),
            "allowed_tools": sorted(self.allowed_tools),
            "max_tool_calls_per_task": self.max_tool_calls_per_task,
            "created_at": format_iso(self.created_at),
            "updated_at": format_iso(self.updated_at),
            "metadata": self.metadata,
        }


@dataclass(frozen=True, slots=True)
class Session:
    id: str
    agent_id: str
    status: SessionStatus
    title: str
    created_at: datetime
    updated_at: datetime
    ended_at: datetime | None = None
    status_reason: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def with_status(
        self, status: SessionStatus, *, at: datetime, reason: str | None = None
    ) -> Session:
        ended_at = at if status in (SessionStatus.CLOSED, SessionStatus.FAILED) else self.ended_at
        return replace(self, status=status, updated_at=at, ended_at=ended_at, status_reason=reason)

    def to_dict(self) -> dict[str, Any]:
        from .clock import format_iso

        return {
            "id": self.id,
            "agent_id": self.agent_id,
            "status": self.status.value,
            "status_reason": self.status_reason,
            "title": self.title,
            "created_at": format_iso(self.created_at),
            "updated_at": format_iso(self.updated_at),
            "ended_at": format_iso(self.ended_at),
            "metadata": self.metadata,
        }


@dataclass(frozen=True, slots=True)
class Task:
    id: str
    agent_id: str
    session_id: str
    title: str
    input: dict[str, Any]
    status: TaskStatus
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    ended_at: datetime | None = None
    status_reason: str | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    tool_calls: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def with_status(
        self,
        status: TaskStatus,
        *,
        at: datetime,
        reason: str | None = None,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
    ) -> Task:
        started_at = self.started_at
        if status is TaskStatus.RUNNING and started_at is None:
            started_at = at
        terminal = status in (
            TaskStatus.SUCCEEDED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
            TaskStatus.TIMED_OUT,
        )
        ended_at = at if terminal else self.ended_at
        return replace(
            self,
            status=status,
            updated_at=at,
            started_at=started_at,
            ended_at=ended_at,
            status_reason=reason,
            result=result if result is not None else self.result,
            error=error if error is not None else self.error,
        )

    def to_dict(self) -> dict[str, Any]:
        from .clock import format_iso

        return {
            "id": self.id,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "title": self.title,
            "input": self.input,
            "status": self.status.value,
            "status_reason": self.status_reason,
            "created_at": format_iso(self.created_at),
            "updated_at": format_iso(self.updated_at),
            "started_at": format_iso(self.started_at),
            "ended_at": format_iso(self.ended_at),
            "result": self.result,
            "error": self.error,
            "tool_calls": self.tool_calls,
            "metadata": self.metadata,
        }


@dataclass(frozen=True, slots=True)
class TaskTransition:
    id: int | None
    task_id: str
    from_status: TaskStatus | None
    to_status: TaskStatus
    reason: str | None
    actor: str
    trace_id: str | None
    occurred_at: datetime

    def to_dict(self) -> dict[str, Any]:
        from .clock import format_iso

        return {
            "id": self.id,
            "task_id": self.task_id,
            "from": self.from_status.value if self.from_status else None,
            "to": self.to_status.value,
            "reason": self.reason,
            "actor": self.actor,
            "trace_id": self.trace_id,
            "occurred_at": format_iso(self.occurred_at),
        }


@dataclass(frozen=True, slots=True)
class Approval:
    id: str
    agent_id: str
    task_id: str
    session_id: str
    tool_name: str
    arguments: dict[str, Any]
    status: ApprovalStatus
    requested_at: datetime
    expires_at: datetime
    reason: str
    decided_at: datetime | None = None
    decided_by: str | None = None
    decision_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        from .clock import format_iso

        return {
            "id": self.id,
            "agent_id": self.agent_id,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "tool_name": self.tool_name,
            "arguments": self.arguments,
            "status": self.status.value,
            "reason": self.reason,
            "requested_at": format_iso(self.requested_at),
            "expires_at": format_iso(self.expires_at),
            "decided_at": format_iso(self.decided_at),
            "decided_by": self.decided_by,
            "decision_reason": self.decision_reason,
        }


@dataclass(frozen=True, slots=True)
class ToolExecution:
    id: str
    task_id: str
    agent_id: str
    tool_name: str
    arguments: dict[str, Any]
    ok: bool
    output: dict[str, Any] | None
    error: dict[str, Any] | None
    duration_ms: float
    approval_id: str | None
    trace_id: str | None
    created_at: datetime

    def to_dict(self) -> dict[str, Any]:
        from .clock import format_iso

        return {
            "id": self.id,
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "tool_name": self.tool_name,
            "arguments": self.arguments,
            "ok": self.ok,
            "output": self.output,
            "error": self.error,
            "duration_ms": round(self.duration_ms, 3),
            "approval_id": self.approval_id,
            "trace_id": self.trace_id,
            "created_at": format_iso(self.created_at),
        }


@dataclass(frozen=True, slots=True)
class EventRecord:
    id: int | None
    event_type: str
    aggregate_type: str
    aggregate_id: str
    payload: dict[str, Any]
    trace_id: str | None
    occurred_at: datetime

    def to_dict(self) -> dict[str, Any]:
        from .clock import format_iso

        return {
            "id": self.id,
            "type": self.event_type,
            "aggregate_type": self.aggregate_type,
            "aggregate_id": self.aggregate_id,
            "payload": self.payload,
            "trace_id": self.trace_id,
            "occurred_at": format_iso(self.occurred_at),
        }
