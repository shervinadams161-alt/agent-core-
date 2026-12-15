"""Typed contracts and delegation policies for Multi-Agent Coordination."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from ..errors import DelegationError, ValidationError


class AgentRole(StrEnum):
    SUPERVISOR = "supervisor"
    PLANNER = "planner"
    RESEARCHER = "researcher"
    EXECUTOR = "executor"
    VERIFIER = "verifier"
    SPECIALIST = "specialist"


class MessageType(StrEnum):
    TASK_REQUEST = "task_request"
    TASK_RESULT = "task_result"
    DELEGATION = "delegation"
    STATUS_UPDATE = "status_update"
    VERIFICATION = "verification"
    ERROR = "error"


class AgentHealth(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


@dataclass(frozen=True, slots=True)
class AgentProfile:
    agent_id: str
    role: AgentRole
    capabilities: frozenset[str]
    max_concurrent: int = 2
    health: AgentHealth = AgentHealth.HEALTHY
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.agent_id or not self.agent_id.strip():
            raise ValidationError("agent_id must be non-empty")
        object.__setattr__(self, "capabilities", frozenset(self.capabilities))
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True, slots=True)
class AgentMessage:
    sender_id: str
    recipient_id: str
    message_type: MessageType
    payload: Mapping[str, Any]
    correlation_id: str = field(default_factory=lambda: f"msg_{uuid.uuid4().hex[:12]}")
    shared_memory_scope: str | None = None

    def __post_init__(self) -> None:
        if not self.sender_id or not self.recipient_id:
            raise ValidationError("sender_id and recipient_id are required")
        if self.sender_id == self.recipient_id:
            raise ValidationError("sender_id and recipient_id must be distinct")
        if not isinstance(self.payload, Mapping):
            raise ValidationError("payload must be a mapping")
        # Prevent accidental credential or private memory leakage across agent boundaries
        forbidden_keys = {"api_key", "secret", "password", "private_token", "bearer_token"}
        for k in self.payload:
            if str(k).lower() in forbidden_keys:
                raise DelegationError(f"Cross-agent message cannot carry sensitive key {k!r}")
        object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))


@dataclass(frozen=True, slots=True)
class DelegationPolicy:
    """Explicit permission boundary for supervisor-to-worker delegation."""

    allow_cross_agent_private_memory: bool = False
    allowed_roles: frozenset[AgentRole] = frozenset(AgentRole)
    max_delegation_depth: int = 3
    require_result_verification: bool = True

    def validate_delegation(self, target: AgentProfile, *, depth: int = 1) -> None:
        if depth > self.max_delegation_depth:
            raise DelegationError(
                f"Delegation depth {depth} exceeds max_delegation_depth={self.max_delegation_depth}"
            )
        if target.role not in self.allowed_roles:
            raise DelegationError(
                f"Agent {target.agent_id} role {target.role.value} is not permitted"
            )
        if target.health == AgentHealth.UNHEALTHY:
            raise DelegationError(
                f"Agent {target.agent_id} is unhealthy and cannot accept delegations"
            )


@dataclass(frozen=True, slots=True)
class DelegationResult:
    step_id: str
    agent_id: str
    succeeded: bool
    output: str = ""
    verified: bool = False
    error: str | None = None
    attempts: int = 1
