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
    RETRY_SCHEDULED = "retry_scheduled"


class TaskPriority(StrEnum):
    """Scheduling priority.  ``URGENT`` is dequeued first, ``LOW`` last."""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"


#: Sort rank for queue ordering (lower value = dequeued earlier).
PRIORITY_RANK: dict[TaskPriority, int] = {
    TaskPriority.URGENT: 0,
    TaskPriority.HIGH: 1,
    TaskPriority.NORMAL: 2,
    TaskPriority.LOW: 3,
}


class StepStatus(StrEnum):
    """Lifecycle of one persisted plan step (an orchestration checkpoint)."""

    PENDING = "pending"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STEP_STATUSES: frozenset[StepStatus] = frozenset(
    {StepStatus.SUCCEEDED, StepStatus.FAILED, StepStatus.CANCELLED}
)


class MemoryScope(StrEnum):
    """Who may read a memory record.

    ``AGENT``  — the owning agent, in any session.
    ``SESSION``— the owning agent, only inside the record's session.
    ``SHARED`` — every agent may read it; only an operator may write it.
    """

    AGENT = "agent"
    SESSION = "session"
    SHARED = "shared"


class MemoryStatus(StrEnum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    EXPIRED = "expired"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    REVOKED = "revoked"
    CONSUMED = "consumed"


class ProposalStatus(StrEnum):
    """Lifecycle of a model-generated tool-call proposal.

    A proposal is never executed automatically: ``pending`` -> ``awaiting_approval``
    (parked for an operator) -> ``executed`` | ``rejected`` | ``denied``.
    ``cancelled`` means the proposal was never evaluated (task failed/cancelled).
    """

    PENDING = "pending"
    AWAITING_APPROVAL = "awaiting_approval"
    EXECUTED = "executed"
    REJECTED = "rejected"
    DENIED = "denied"
    CANCELLED = "cancelled"


TERMINAL_PROPOSAL_STATUSES: frozenset[ProposalStatus] = frozenset(
    {
        ProposalStatus.EXECUTED,
        ProposalStatus.REJECTED,
        ProposalStatus.DENIED,
        ProposalStatus.CANCELLED,
    }
)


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
    system_prompt: str = ""
    preferred_provider: str | None = None
    preferred_model: str | None = None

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
            "system_prompt": self.system_prompt,
            "preferred_provider": self.preferred_provider,
            "preferred_model": self.preferred_model,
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
    # ---- Phase 3: session expiry ----
    expires_at: datetime | None = None
    last_activity_at: datetime | None = None

    def with_status(
        self, status: SessionStatus, *, at: datetime, reason: str | None = None
    ) -> Session:
        ended_at = at if status in (SessionStatus.CLOSED, SessionStatus.FAILED) else self.ended_at
        return replace(
            self,
            status=status,
            updated_at=at,
            ended_at=ended_at,
            status_reason=reason,
            last_activity_at=at,
        )

    def is_expired(self, *, now: datetime) -> bool:
        """True when the session passed its expiry and is still open."""
        return (
            self.expires_at is not None
            and self.expires_at <= now
            and self.status not in (SessionStatus.CLOSED, SessionStatus.FAILED)
        )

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
            "expires_at": format_iso(self.expires_at),
            "last_activity_at": format_iso(self.last_activity_at),
        }


@dataclass(frozen=True, slots=True)
class MemoryRecord:
    """One durable memory record owned by an agent.

    ``key`` makes a record addressable: at most one ``active`` record exists per
    ``(agent_id, scope/session, key)``, and a write that collides is resolved by
    an explicit conflict policy (see :mod:`agent_core.memory.service`).
    ``version`` is the optimistic-concurrency token of the record.
    """

    id: str
    agent_id: str
    scope: MemoryScope
    kind: str
    content: str
    data: dict[str, Any]
    tags: tuple[str, ...]
    importance: float
    confidence: float
    source: str
    status: MemoryStatus
    version: int
    created_at: datetime
    updated_at: datetime
    session_id: str | None = None
    key: str | None = None
    supersedes_id: str | None = None
    expires_at: datetime | None = None

    def key_namespace(self) -> str:
        """Identity of the key space this record's ``key`` lives in."""
        return memory_key_namespace(self.scope, self.session_id)

    def to_dict(self) -> dict[str, Any]:
        from .clock import format_iso

        return {
            "id": self.id,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "scope": self.scope.value,
            "kind": self.kind,
            "key": self.key,
            "content": self.content,
            "data": self.data,
            "tags": list(self.tags),
            "importance": self.importance,
            "confidence": self.confidence,
            "source": self.source,
            "status": self.status.value,
            "version": self.version,
            "supersedes_id": self.supersedes_id,
            "created_at": format_iso(self.created_at),
            "updated_at": format_iso(self.updated_at),
            "expires_at": format_iso(self.expires_at),
        }


def memory_key_namespace(scope: MemoryScope, session_id: str | None) -> str:
    """Key space of a record: agent/shared keys are global, session keys per session."""
    return f"{scope.value}:{session_id or ''}"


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
    # ---- Phase 3: scheduling, dependencies, timeouts, retries ----
    priority: TaskPriority = TaskPriority.NORMAL
    depends_on: tuple[str, ...] = ()
    timeout_seconds: float | None = None
    max_attempts: int = 1
    attempt: int = 0
    next_attempt_at: datetime | None = None
    not_before: datetime | None = None

    def with_status(
        self,
        status: TaskStatus,
        *,
        at: datetime,
        reason: str | None = None,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        clear_error: bool = False,
        next_attempt_at: datetime | None = None,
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
        new_error = None if clear_error else (error if error is not None else self.error)
        return replace(
            self,
            status=status,
            updated_at=at,
            started_at=started_at,
            ended_at=ended_at,
            status_reason=reason,
            result=result if result is not None else self.result,
            error=new_error,
            next_attempt_at=next_attempt_at,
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
            "priority": self.priority.value,
            "depends_on": list(self.depends_on),
            "timeout_seconds": self.timeout_seconds,
            "max_attempts": self.max_attempts,
            "attempt": self.attempt,
            "next_attempt_at": format_iso(self.next_attempt_at),
            "not_before": format_iso(self.not_before),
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
class TaskAttempt:
    """One execution attempt of a task (``attempt`` is 1-based)."""

    task_id: str
    attempt: int
    status: str  # running | succeeded | failed | timed_out | cancelled | interrupted
    started_at: datetime
    ended_at: datetime | None = None
    reason: str | None = None
    error: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        from .clock import format_iso

        return {
            "id": self.id,
            "task_id": self.task_id,
            "attempt": self.attempt,
            "status": self.status,
            "reason": self.reason,
            "error": self.error,
            "result": self.result,
            "started_at": format_iso(self.started_at),
            "ended_at": format_iso(self.ended_at),
        }


@dataclass(frozen=True, slots=True)
class TaskStep:
    """Persisted state of one plan step — the orchestration checkpoint.

    A step is the unit of recovery: a resumed or retried task continues from
    the first non-terminal step and never re-runs a ``succeeded`` one.
    """

    id: str
    task_id: str
    position: int
    tool: str
    arguments: dict[str, Any]
    depends_on: tuple[str, ...]
    status: StepStatus
    updated_at: datetime
    attempt: int = 0
    step_id: str | None = None
    approval_id: str | None = None
    execution_id: str | None = None
    output: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        from .clock import format_iso

        return {
            "id": self.id,
            "task_id": self.task_id,
            "position": self.position,
            "step_id": self.step_id,
            "tool": self.tool,
            "arguments": self.arguments,
            "depends_on": list(self.depends_on),
            "status": self.status.value,
            "attempt": self.attempt,
            "approval_id": self.approval_id,
            "execution_id": self.execution_id,
            "output": self.output,
            "error": self.error,
            "started_at": format_iso(self.started_at),
            "ended_at": format_iso(self.ended_at),
            "updated_at": format_iso(self.updated_at),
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
    #: Risk level of the tool at the time the approval was requested
    #: (``low`` / ``medium`` / ``high`` / ``critical``).
    risk: str = "high"
    #: Canonical invocation identity.  This is intentionally separate from the legacy
    #: ``arguments`` field: delegated approvals need mission/step/agent/tool binding in
    #: addition to the exact tool arguments, while older rows and callers remain readable.
    binding: dict[str, Any] | None = None
    #: One-time capability used only by the durable dispatch commit.  Never expose this
    #: through ``to_dict``; it is cleared when the assignment is committed.
    consumption_token: str | None = None

    def to_dict(self) -> dict[str, Any]:
        from .clock import format_iso

        payload = {
            "id": self.id,
            "agent_id": self.agent_id,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "tool_name": self.tool_name,
            "arguments": self.arguments,
            "status": self.status.value,
            "risk": self.risk,
            "reason": self.reason,
            "requested_at": format_iso(self.requested_at),
            "expires_at": format_iso(self.expires_at),
            "decided_at": format_iso(self.decided_at),
            "decided_by": self.decided_by,
            "decision_reason": self.decision_reason,
        }
        if self.binding is not None:
            payload["binding"] = dict(self.binding)
        return payload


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


@dataclass(frozen=True, slots=True)
class Message:
    """One conversation message persisted for a session transcript.

    System instructions are **not** stored here: they live on the agent
    (``Agent.system_prompt``) and are attached separately when a model request
    is built, so system text is never mixed into user/assistant message lists.
    """

    id: str
    session_id: str
    task_id: str | None
    role: str
    content: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now().astimezone())
    dedupe_key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        from .clock import format_iso

        return {
            "id": self.id,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "role": self.role,
            "content": self.content,
            "tool_calls": self.tool_calls,
            "metadata": self.metadata,
            "dedupe_key": self.dedupe_key,
            "created_at": format_iso(self.created_at),
        }


@dataclass(frozen=True, slots=True)
class ModelInvocation:
    """Persisted metadata for a single model request/response exchange.

    Deliberately excludes prompt/response text and any credential material:
    only identifiers, routing decision, statuses, usage, latency and the
    normalized error classification are stored.
    """

    id: str
    request_id: str
    task_id: str
    session_id: str
    agent_id: str
    provider: str
    model: str
    status: str  # "succeeded" | "failed"
    request_status: str  # "sent" | "not_sent"
    response_status: str  # "ok" | "error" | "timeout" | "invalid" | "not_received"
    finish_reason: str | None
    provider_request_id: str | None
    usage: dict[str, Any] | None
    latency_ms: float
    attempts: int
    retry_count: int
    error_code: str | None
    error_classification: str | None
    error_message: str | None
    routing: dict[str, Any]
    streamed: bool
    created_at: datetime

    def to_dict(self) -> dict[str, Any]:
        from .clock import format_iso

        return {
            "id": self.id,
            "request_id": self.request_id,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "provider": self.provider,
            "model": self.model,
            "status": self.status,
            "request_status": self.request_status,
            "response_status": self.response_status,
            "finish_reason": self.finish_reason,
            "provider_request_id": self.provider_request_id,
            "usage": self.usage,
            "latency_ms": round(self.latency_ms, 3),
            "attempts": self.attempts,
            "retry_count": self.retry_count,
            "error_code": self.error_code,
            "error_classification": self.error_classification,
            "error_message": self.error_message,
            "routing": self.routing,
            "streamed": self.streamed,
            "created_at": format_iso(self.created_at),
        }


@dataclass(frozen=True, slots=True)
class ToolProposal:
    """A model-generated tool-call proposal awaiting the permission/approval gate."""

    id: str
    task_id: str
    session_id: str
    agent_id: str
    model_invocation_id: str | None
    position: int
    tool_name: str
    arguments: dict[str, Any]
    status: ProposalStatus
    approval_id: str | None
    execution_id: str | None
    created_at: datetime
    updated_at: datetime

    def to_dict(self) -> dict[str, Any]:
        from .clock import format_iso

        return {
            "id": self.id,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "model_invocation_id": self.model_invocation_id,
            "position": self.position,
            "tool_name": self.tool_name,
            "arguments": self.arguments,
            "status": self.status.value,
            "approval_id": self.approval_id,
            "execution_id": self.execution_id,
            "created_at": format_iso(self.created_at),
            "updated_at": format_iso(self.updated_at),
        }
