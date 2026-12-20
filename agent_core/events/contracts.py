"""Event type constants and the payload contract."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..clock import format_iso


class EventType:
    """Stable event type names (dotted, lower snake)."""

    AGENT_REGISTERED = "agent.registered"
    AGENT_STATUS_CHANGED = "agent.status_changed"
    AGENT_PERMISSIONS_CHANGED = "agent.permissions_changed"
    AGENT_MODEL_CONFIG_CHANGED = "agent.model_config_changed"
    AGENT_TOKEN_ISSUED = "agent.token_issued"
    SESSION_CREATED = "session.created"
    SESSION_STATUS_CHANGED = "session.status_changed"
    TASK_CREATED = "task.created"
    TASK_STATUS_CHANGED = "task.status_changed"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_DECIDED = "approval.decided"
    TOOL_EXECUTED = "tool.executed"
    TOOL_DENIED = "tool.denied"
    # ---- Phase 2: model router / providers / proposals ----
    PROVIDER_REGISTERED = "provider.registered"
    MODEL_REQUEST_STARTED = "model.request_started"
    MODEL_ROUTED = "model.routed"
    MODEL_RESPONSE_RECEIVED = "model.response_received"
    MODEL_REQUEST_FAILED = "model.request_failed"
    MESSAGE_APPENDED = "message.appended"
    PROPOSAL_CREATED = "proposal.created"
    PROPOSAL_AWAITING_APPROVAL = "proposal.awaiting_approval"
    PROPOSAL_EXECUTED = "proposal.executed"
    PROPOSAL_REJECTED = "proposal.rejected"
    PROPOSAL_DENIED = "proposal.denied"
    PROPOSAL_CANCELLED = "proposal.cancelled"
    # ---- Phase 3: task orchestration (attempts, retries, step checkpoints) ----
    TASK_ATTEMPT_STARTED = "task.attempt_started"
    TASK_ATTEMPT_FINISHED = "task.attempt_finished"
    TASK_RETRY_SCHEDULED = "task.retry_scheduled"
    TASK_RECOVERED = "task.recovered"
    TASK_STEPS_CREATED = "task.steps_created"
    TASK_STEP_STARTED = "task.step_started"
    TASK_STEP_SUCCEEDED = "task.step_succeeded"
    TASK_STEP_FAILED = "task.step_failed"
    TASK_STEP_AWAITING_APPROVAL = "task.step_awaiting_approval"
    TASK_STEP_CANCELLED = "task.step_cancelled"
    TASK_STEP_RESET = "task.step_reset"
    # ---- Phase 3: memory and session expiry ----
    SESSION_EXPIRED = "session.expired"
    MEMORY_CREATED = "memory.created"
    MEMORY_UPDATED = "memory.updated"
    MEMORY_SUPERSEDED = "memory.superseded"
    MEMORY_DELETED = "memory.deleted"
    MEMORY_EXPIRED = "memory.expired"
    MEMORY_EVICTED = "memory.evicted"
    MEMORY_ACCESS_DENIED = "memory.access_denied"
    SHARED_MEMORY_NAMESPACE_CREATED = "shared_memory.namespace_created"
    SHARED_MEMORY_PUBLISHED = "shared_memory.published"
    SHARED_MEMORY_CONFLICT_RESOLVED = "shared_memory.conflict_resolved"
    SHARED_MEMORY_DELETED = "shared_memory.deleted"
    SHARED_MEMORY_EXPIRED = "shared_memory.expired"
    SHARED_MEMORY_MEMBER_CHANGED = "shared_memory.member_changed"
    SHARED_MEMORY_ACCESS_DENIED = "shared_memory.access_denied"
    ARTIFACT_REGISTERED = "artifact.registered"
    ARTIFACT_GRANTED = "artifact.granted"
    ARTIFACT_REVOKED = "artifact.revoked"
    ARTIFACT_PINNED = "artifact.pinned"
    ARTIFACT_UNPINNED = "artifact.unpinned"
    ARTIFACT_DELETED = "artifact.deleted"
    ARTIFACT_PURGED = "artifact.purged"
    ARTIFACT_ACCESS_DENIED = "artifact.access_denied"
    # ---- Phase 3: tool governance and extensions ----
    TOOL_ENABLED = "tool.enabled"
    TOOL_DISABLED = "tool.disabled"
    EXTENSION_ACTIVATED = "extension.activated"
    EXTENSION_DEACTIVATED = "extension.deactivated"
    # ---- Phase 3 Increment 5: agent lifecycle ----
    AGENT_INITIALIZED = "agent.initialized"
    AGENT_READY = "agent.ready"
    AGENT_DEGRADED = "agent.degraded"
    AGENT_FAILED = "agent.failed"
    AGENT_SHUTDOWN_REQUESTED = "agent.shutdown_requested"
    AGENT_SHUTDOWN_COMPLETED = "agent.shutdown_completed"
    AGENT_SUSPENDED = "agent.suspended"
    AGENT_ARCHIVED = "agent.archived"
    AUTHENTICATION_FAILED = "authentication.failed"
    AUTHORIZATION_DENIED = "authorization.denied"
    # ---- Durable reasoning lifecycle ----
    REASONING_STARTED = "reasoning.started"
    REASONING_RESUMED = "reasoning.resumed"
    REASONING_COMPLETED = "reasoning.completed"
    REASONING_FAILED = "reasoning.failed"
    REASONING_CANCELLED = "reasoning.cancelled"
    REASONING_BUDGET_EXCEEDED = "reasoning.budget_exceeded"
    REASONING_ITERATION_STARTED = "reasoning.iteration_started"
    REASONING_ITERATION_COMPLETED = "reasoning.iteration_completed"
    REASONING_PLAN_CREATED = "reasoning.plan_created"
    REASONING_PLAN_REVISED = "reasoning.plan_revised"
    REASONING_DECISION_CREATED = "reasoning.decision_created"
    REASONING_CLARIFICATION_REQUESTED = "reasoning.clarification_requested"
    REASONING_TOOL_REQUESTED = "reasoning.tool_requested"
    REASONING_TOOL_COMPLETED = "reasoning.tool_completed"
    REASONING_TOOL_REJECTED = "reasoning.tool_rejected"
    REASONING_STEP_STARTED = "reasoning.step_started"
    REASONING_STEP_COMPLETED = "reasoning.step_completed"
    REASONING_STEP_FAILED = "reasoning.step_failed"
    REASONING_RECOVERY_STARTED = "reasoning.recovery_started"
    REASONING_RECOVERY_COMPLETED = "reasoning.recovery_completed"
    # ---- Provider budget ledger ----
    BUDGET_RESET = "budget.reset"
    # ---- Multi-step planning engine ----
    PLAN_CREATED = "plan.created"
    PLAN_REVISED = "plan.revised"
    PLAN_STARTED = "plan.started"
    PLAN_COMPLETED = "plan.completed"
    PLAN_FAILED = "plan.failed"
    PLAN_CANCELLED = "plan.cancelled"
    PLAN_WAITING_APPROVAL = "plan.waiting_approval"
    PLAN_RETRY_SCHEDULED = "plan.retry_scheduled"
    PLAN_STEP_STARTED = "plan.step_started"
    PLAN_STEP_COMPLETED = "plan.step_completed"
    PLAN_STEP_FAILED = "plan.step_failed"
    PLAN_STEP_BLOCKED = "plan.step_blocked"
    PLAN_EVALUATED = "plan.evaluated"
    PLAN_REPLANNED = "plan.replanned"
    # ---- Multi-agent coordination (ids and states only; never payloads) ----
    AGENT_MESSAGE_DELIVERED = "agent.message_delivered"
    AGENT_CONVERSATION_OPENED = "agent.conversation_opened"
    AGENT_CONVERSATION_CLOSED = "agent.conversation_closed"
    AGENT_MESSAGE_ACCESS_DENIED = "agent.message_access_denied"
    AGENT_MESSAGES_PRUNED = "agent.messages_pruned"
    COORDINATION_STARTED = "coordination.started"
    COORDINATION_COMPLETED = "coordination.completed"
    MISSION_REQUEST_CHANGED = "mission.request_changed"
    # Mission lifecycle (ids, statuses, and counts only; never step payloads or outputs).
    MISSION_CREATED = "mission.created"
    MISSION_COMPLETED = "mission.completed"
    MISSION_FAILED = "mission.failed"
    MISSION_CANCELLED = "mission.cancelled"
    MISSION_RECONCILIATION_NEEDED = "mission.reconciliation_needed"
    APPROVAL_STATE_CHANGED = "approval.state_changed"
    DELEGATION_STATE_CHANGED = "delegation.state_changed"
    DELEGATION_REASSIGNED = "delegation.reassigned"
    DELEGATION_VERIFICATION_FAILED = "delegation.verification_failed"
    # ---- Scoped knowledge ingestion and evidence-backed research ----
    # Payloads contain identifiers and metadata only, never source text or quotes.
    KNOWLEDGE_DOCUMENT_INGESTED = "knowledge.document_ingested"
    KNOWLEDGE_RESEARCH_PLAN_CREATED = "knowledge.research_plan_created"
    KNOWLEDGE_EVIDENCE_ADDED = "knowledge.evidence_added"
    KNOWLEDGE_QUESTION_STATUS_CHANGED = "knowledge.question_status_changed"
    KNOWLEDGE_CLAIM_ADDED = "knowledge.claim_added"


#: The agent lifecycle, as a stream of named phases.  ``created`` is the
#: registration event: an agent comes into existence as ``registered``.
AGENT_LIFECYCLE_EVENT_TYPES: dict[str, str] = {
    "created": EventType.AGENT_REGISTERED,
    "initialized": EventType.AGENT_INITIALIZED,
    "ready": EventType.AGENT_READY,
    "degraded": EventType.AGENT_DEGRADED,
    "failed": EventType.AGENT_FAILED,
    "shutdown_requested": EventType.AGENT_SHUTDOWN_REQUESTED,
    "shutdown_completed": EventType.AGENT_SHUTDOWN_COMPLETED,
    "suspended": EventType.AGENT_SUSPENDED,
    "archived": EventType.AGENT_ARCHIVED,
}

#: Status a lifecycle event is emitted for when an agent enters that status
#: (``busy`` and ``registered`` have no lifecycle event of their own).
AGENT_STATUS_LIFECYCLE_EVENT_TYPES: dict[str, str] = {
    "ready": EventType.AGENT_READY,
    "failed": EventType.AGENT_FAILED,
    "suspended": EventType.AGENT_SUSPENDED,
    "archived": EventType.AGENT_ARCHIVED,
}


def agent_status_lifecycle_event_type(status: Any) -> str | None:
    """The lifecycle event for entering ``status``, or ``None``."""
    return AGENT_STATUS_LIFECYCLE_EVENT_TYPES.get(str(getattr(status, "value", status)))


def agent_lifecycle_phase(event_type: str) -> str | None:
    """The lifecycle phase name an event type stands for, or ``None``."""
    for phase, name in AGENT_LIFECYCLE_EVENT_TYPES.items():
        if name == event_type:
            return phase
    return None


#: Audit views over the append-only event log: category -> event type names.
#: A category is a named slice of the log, never a new store; ``GET /v1/audit``
#: filters the same events the runtime already emits.
AUDIT_CATEGORIES: dict[str, tuple[str, ...]] = {
    "permissions": (
        EventType.AGENT_REGISTERED,
        EventType.AGENT_PERMISSIONS_CHANGED,
        EventType.AGENT_MODEL_CONFIG_CHANGED,
        EventType.AGENT_TOKEN_ISSUED,
        EventType.TOOL_ENABLED,
        EventType.TOOL_DISABLED,
        EventType.EXTENSION_ACTIVATED,
        EventType.EXTENSION_DEACTIVATED,
    ),
    "missions": (
        EventType.MISSION_CREATED,
        EventType.MISSION_COMPLETED,
        EventType.MISSION_FAILED,
        EventType.MISSION_CANCELLED,
        EventType.MISSION_RECONCILIATION_NEEDED,
    ),
    "approvals": (
        EventType.APPROVAL_REQUESTED,
        EventType.APPROVAL_DECIDED,
        EventType.APPROVAL_STATE_CHANGED,
        EventType.TASK_STEP_AWAITING_APPROVAL,
        EventType.PROPOSAL_AWAITING_APPROVAL,
        EventType.PROPOSAL_REJECTED,
    ),
    "tools": (
        EventType.TOOL_EXECUTED,
        EventType.TOOL_DENIED,
    ),
    "memory": (
        EventType.MEMORY_CREATED,
        EventType.MEMORY_UPDATED,
        EventType.MEMORY_SUPERSEDED,
        EventType.MEMORY_DELETED,
        EventType.MEMORY_EXPIRED,
        EventType.MEMORY_EVICTED,
        EventType.MEMORY_ACCESS_DENIED,
        EventType.SHARED_MEMORY_NAMESPACE_CREATED,
        EventType.SHARED_MEMORY_PUBLISHED,
        EventType.SHARED_MEMORY_CONFLICT_RESOLVED,
        EventType.SHARED_MEMORY_DELETED,
        EventType.SHARED_MEMORY_EXPIRED,
        EventType.SHARED_MEMORY_MEMBER_CHANGED,
        EventType.SHARED_MEMORY_ACCESS_DENIED,
    ),
    "artifacts": (
        EventType.ARTIFACT_REGISTERED,
        EventType.ARTIFACT_GRANTED,
        EventType.ARTIFACT_REVOKED,
        EventType.ARTIFACT_PINNED,
        EventType.ARTIFACT_UNPINNED,
        EventType.ARTIFACT_DELETED,
        EventType.ARTIFACT_PURGED,
        EventType.ARTIFACT_ACCESS_DENIED,
    ),
    "sessions": (
        EventType.SESSION_CREATED,
        EventType.SESSION_STATUS_CHANGED,
        EventType.SESSION_EXPIRED,
    ),
    "agent_lifecycle": (
        EventType.AGENT_STATUS_CHANGED,
        EventType.AGENT_INITIALIZED,
        EventType.AGENT_READY,
        EventType.AGENT_DEGRADED,
        EventType.AGENT_FAILED,
        EventType.AGENT_SHUTDOWN_REQUESTED,
        EventType.AGENT_SHUTDOWN_COMPLETED,
        EventType.AGENT_SUSPENDED,
        EventType.AGENT_ARCHIVED,
    ),
    "tasks": (
        EventType.TASK_CREATED,
        EventType.TASK_STATUS_CHANGED,
        EventType.TASK_ATTEMPT_STARTED,
        EventType.TASK_ATTEMPT_FINISHED,
        EventType.TASK_RETRY_SCHEDULED,
        EventType.TASK_RECOVERED,
        EventType.TASK_STEPS_CREATED,
        EventType.TASK_STEP_STARTED,
        EventType.TASK_STEP_SUCCEEDED,
        EventType.TASK_STEP_FAILED,
        EventType.TASK_STEP_CANCELLED,
        EventType.TASK_STEP_RESET,
    ),
    "budget": (EventType.BUDGET_RESET,),
    "knowledge": (
        EventType.KNOWLEDGE_DOCUMENT_INGESTED,
        EventType.KNOWLEDGE_RESEARCH_PLAN_CREATED,
        EventType.KNOWLEDGE_EVIDENCE_ADDED,
        EventType.KNOWLEDGE_QUESTION_STATUS_CHANGED,
        EventType.KNOWLEDGE_CLAIM_ADDED,
    ),
    "planning": (
        EventType.PLAN_CREATED,
        EventType.PLAN_REVISED,
        EventType.PLAN_STARTED,
        EventType.PLAN_COMPLETED,
        EventType.PLAN_FAILED,
        EventType.PLAN_CANCELLED,
        EventType.PLAN_WAITING_APPROVAL,
        EventType.PLAN_RETRY_SCHEDULED,
        EventType.PLAN_STEP_STARTED,
        EventType.PLAN_STEP_COMPLETED,
        EventType.PLAN_STEP_FAILED,
        EventType.PLAN_STEP_BLOCKED,
        EventType.PLAN_EVALUATED,
        EventType.PLAN_REPLANNED,
    ),
}


def proposal_event(status: Any) -> str:
    """Map a terminal/awaiting proposal status to its event type name."""
    table = {
        "awaiting_approval": EventType.PROPOSAL_AWAITING_APPROVAL,
        "executed": EventType.PROPOSAL_EXECUTED,
        "rejected": EventType.PROPOSAL_REJECTED,
        "denied": EventType.PROPOSAL_DENIED,
        "cancelled": EventType.PROPOSAL_CANCELLED,
    }
    value = getattr(status, "value", status)
    return table.get(str(value), EventType.PROPOSAL_CREATED)


@dataclass(frozen=True, slots=True)
class Event:
    """An immutable event about a domain aggregate.

    ``payload`` must be JSON-serialisable.  ``trace_id`` optionally links the
    event to the request trace that caused it.
    """

    event_type: str
    aggregate_type: str
    aggregate_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    trace_id: str | None = None
    occurred_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.event_type,
            "aggregate_type": self.aggregate_type,
            "aggregate_id": self.aggregate_id,
            "payload": self.payload,
            "trace_id": self.trace_id,
            "occurred_at": format_iso(self.occurred_at),
        }
