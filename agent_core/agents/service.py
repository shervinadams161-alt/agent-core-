"""Agent registry: registration, configuration retrieval and lifecycle.

Security invariants
-------------------
* An agent's ``allowed_tools`` is empty unless the registrar explicitly grants
  tools (default-deny).
* Tool grants must reference tools that exist in the registry.
* Permission changes go through :meth:`AgentService.update_permissions`, which
  is only reachable from the operator surface (never from a task).  No method
  here accepts an amendment coming from an agent's own execution context.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any

from ..clock import Clock, SystemClock
from ..errors import (
    ConflictError,
    NotFoundError,
    ToolDisabledError,
    ToolNotRegisteredError,
    ValidationError,
)
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..lifecycle.machines import agent_machine
from ..models import Agent, AgentStatus
from ..persistence.repositories import UnitOfWork
from ..tools.registry import ToolRegistry
from .events import emit_agent_status_changed

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+-]{0,31}$")
DEFAULT_MAX_TOOL_CALLS = 10


@dataclass(frozen=True, slots=True)
class RegisterAgentRequest:
    name: str
    description: str = ""
    version: str = "0.1.0"
    capabilities: tuple[str, ...] = field(default_factory=tuple)
    allowed_tools: frozenset[str] = field(default_factory=frozenset)
    max_tool_calls_per_task: int = DEFAULT_MAX_TOOL_CALLS
    metadata: dict[str, Any] = field(default_factory=dict)
    activate: bool = True
    system_prompt: str = ""
    preferred_provider: str | None = None
    preferred_model: str | None = None


class AgentService:
    def __init__(
        self,
        uow: UnitOfWork,
        registry: ToolRegistry,
        *,
        events: EventBus,
        clock: Clock | None = None,
    ) -> None:
        self._uow = uow
        self._registry = registry
        self._events = events
        self._clock = clock or SystemClock()

    # -- validation helpers -------------------------------------------------
    def _validate_request(self, request: RegisterAgentRequest) -> None:
        if not _NAME_RE.match(request.name):
            raise ValidationError(
                "agent name must match ^[a-z0-9][a-z0-9_-]{0,63}$",
                details={"field": "name"},
            )
        if not _VERSION_RE.match(request.version):
            raise ValidationError("invalid version string", details={"field": "version"})
        if len(request.description) > 1000:
            raise ValidationError(
                "description too long (max 1000)", details={"field": "description"}
            )
        if request.max_tool_calls_per_task < 0 or request.max_tool_calls_per_task > 1000:
            raise ValidationError(
                "max_tool_calls_per_task must be between 0 and 1000",
                details={"field": "max_tool_calls_per_task"},
            )
        if len(request.system_prompt) > 16_000:
            raise ValidationError(
                "system_prompt too long (max 16000)", details={"field": "system_prompt"}
            )
        for field_name in ("preferred_provider", "preferred_model"):
            value = getattr(request, field_name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValidationError(
                    f"{field_name} must be a non-empty string or null",
                    details={"field": field_name},
                )
        for capability in request.capabilities:
            if not isinstance(capability, str) or not capability.strip():
                raise ValidationError(
                    "capabilities must be non-empty strings", details={"field": "capabilities"}
                )
        self._validate_tool_grants(request.allowed_tools)

    def _validate_tool_grants(self, allowed_tools: frozenset[str]) -> None:
        unknown = sorted(t for t in allowed_tools if not self._registry.has(t))
        if unknown:
            raise ToolNotRegisteredError(
                f"cannot grant unknown tool(s): {', '.join(unknown)}",
                details={"tools": unknown},
            )
        disabled = sorted(t for t in allowed_tools if not self._registry.is_enabled(t))
        if disabled:
            raise ToolDisabledError(
                f"cannot grant disabled tool(s): {', '.join(disabled)}",
                details={"tools": disabled},
            )

    def validate_tool_grants(self, allowed_tools: frozenset[str]) -> None:
        """Public form of :meth:`_validate_tool_grants` (used by initialization)."""
        self._validate_tool_grants(allowed_tools)

    # -- commands -----------------------------------------------------------
    def register(self, request: RegisterAgentRequest, *, trace_id: str | None = None) -> Agent:
        self._validate_request(request)
        now = self._clock.now()
        if self._uow.agents.get_by_name(request.name) is not None:
            raise ConflictError(
                f"agent name already registered: {request.name}", details={"name": request.name}
            )
        from ..ids import agent_id

        agent = Agent(
            id=agent_id(),
            name=request.name,
            description=request.description,
            version=request.version,
            status=AgentStatus.REGISTERED,
            capabilities=tuple(request.capabilities),
            allowed_tools=frozenset(request.allowed_tools),
            max_tool_calls_per_task=request.max_tool_calls_per_task,
            metadata=dict(request.metadata),
            created_at=now,
            updated_at=now,
            system_prompt=request.system_prompt,
            preferred_provider=request.preferred_provider,
            preferred_model=request.preferred_model,
        )
        self._uow.agents.add(agent)
        self._events.emit(
            Event(
                event_type=EventType.AGENT_REGISTERED,
                aggregate_type="agent",
                aggregate_id=agent.id,
                payload={
                    "name": agent.name,
                    "version": agent.version,
                    "allowed_tools": sorted(agent.allowed_tools),
                },
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        if request.activate:
            agent = self._transition(
                agent, AgentStatus.READY, reason="registered", actor="system", trace_id=trace_id
            )
        return agent

    def transition(
        self,
        agent_id: str,
        target: AgentStatus,
        *,
        reason: str | None = None,
        actor: str = "operator",
        trace_id: str | None = None,
    ) -> Agent:
        agent = self.get(agent_id)
        return self._transition(agent, target, reason=reason, actor=actor, trace_id=trace_id)

    def _transition(
        self,
        agent: Agent,
        target: AgentStatus,
        *,
        reason: str | None,
        actor: str,
        trace_id: str | None,
    ) -> Agent:
        agent_machine().require(agent.status, target)
        now = self._clock.now()
        updated = agent.with_status(target, at=now, reason=reason)
        # Compare-and-set on the status that was validated: the runtime may be
        # restoring the agent from ``busy`` at the same moment, and neither
        # write may silently overwrite the other.
        if not self._uow.agents.update_status(updated, expected_status=agent.status):
            current = self.get(agent.id)
            raise ConflictError(
                f"agent {agent.id} changed concurrently "
                f"(expected {agent.status.value}, found {current.status.value})",
                details={
                    "agent_id": agent.id,
                    "expected_status": agent.status.value,
                    "current_status": current.status.value,
                },
            )
        emit_agent_status_changed(
            self._events,
            agent_id=updated.id,
            previous=agent.status,
            target=target,
            reason=reason,
            actor=actor,
            trace_id=trace_id,
            occurred_at=now,
        )
        return updated

    def update_permissions(
        self,
        agent_id: str,
        *,
        allowed_tools: frozenset[str],
        max_tool_calls_per_task: int | None = None,
        actor: str = "operator",
        trace_id: str | None = None,
    ) -> Agent:
        """Operator-only permission change. Agents cannot call this path."""
        agent = self.get(agent_id)
        if agent.status is AgentStatus.ARCHIVED:
            raise ConflictError("cannot change permissions of an archived agent")
        self._validate_tool_grants(allowed_tools)
        if max_tool_calls_per_task is not None and not (0 <= max_tool_calls_per_task <= 1000):
            raise ValidationError(
                "max_tool_calls_per_task must be between 0 and 1000",
                details={"field": "max_tool_calls_per_task"},
            )
        now = self._clock.now()
        updated = agent.with_permissions(frozenset(allowed_tools), at=now)
        if max_tool_calls_per_task is not None:
            updated = replace(updated, max_tool_calls_per_task=max_tool_calls_per_task)
        # Configuration only: the status read above is never written back, so a
        # concurrent lifecycle change (busy, suspended) cannot be clobbered.
        self._uow.agents.update_config(updated)
        self._events.emit(
            Event(
                event_type=EventType.AGENT_PERMISSIONS_CHANGED,
                aggregate_type="agent",
                aggregate_id=updated.id,
                payload={
                    "allowed_tools": sorted(updated.allowed_tools),
                    "max_tool_calls_per_task": updated.max_tool_calls_per_task,
                    "actor": actor,
                },
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return updated

    def update_model_config(
        self,
        agent_id: str,
        *,
        system_prompt: str | None = None,
        preferred_provider: str | None = None,
        preferred_model: str | None = None,
        actor: str = "operator",
        trace_id: str | None = None,
    ) -> Agent:
        """Operator-only: update the agent's system prompt and model preference."""
        agent = self.get(agent_id)
        if agent.status is AgentStatus.ARCHIVED:
            raise ConflictError("cannot change model configuration of an archived agent")
        changes: dict[str, Any] = {}
        if system_prompt is not None:
            if len(system_prompt) > 16_000:
                raise ValidationError(
                    "system_prompt too long (max 16000)", details={"field": "system_prompt"}
                )
            changes["system_prompt"] = system_prompt
        for field_name, value in (
            ("preferred_provider", preferred_provider),
            ("preferred_model", preferred_model),
        ):
            if value is not None:
                if not isinstance(value, str) or not value.strip():
                    raise ValidationError(
                        f"{field_name} must be a non-empty string", details={"field": field_name}
                    )
                changes[field_name] = value.strip()
        if not changes:
            raise ValidationError(
                "at least one of system_prompt, preferred_provider, preferred_model is required",
                details={"fields": ["system_prompt", "preferred_provider", "preferred_model"]},
            )
        now = self._clock.now()
        updated = replace(agent, updated_at=now, **changes)
        self._uow.agents.update_config(updated)
        self._events.emit(
            Event(
                event_type=EventType.AGENT_MODEL_CONFIG_CHANGED,
                aggregate_type="agent",
                aggregate_id=updated.id,
                payload={
                    "system_prompt_changed": "system_prompt" in changes,
                    "preferred_provider": updated.preferred_provider,
                    "preferred_model": updated.preferred_model,
                    "actor": actor,
                },
                trace_id=trace_id,
                occurred_at=now,
            )
        )
        return updated

    # -- queries ------------------------------------------------------------
    def get(self, agent_id: str) -> Agent:
        agent = self._uow.agents.get(agent_id)
        if agent is None:
            raise NotFoundError(f"agent not found: {agent_id}", details={"agent_id": agent_id})
        return agent

    def list(self, *, limit: int | None = None, offset: int = 0) -> list[Agent]:
        """Agents in creation order (oldest first), paged when asked."""
        return self._uow.agents.list(limit=limit, offset=offset)

    def configuration(self, agent_id: str) -> dict[str, Any]:
        """Retrieve an agent's effective configuration including tool schemas."""
        agent = self.get(agent_id)
        tools = [
            {**spec.to_dict(), "enabled": self._registry.is_enabled(spec.name)}
            for spec in self._registry.list_specs()
            if spec.name in agent.allowed_tools
        ]
        disabled_tools = sorted(tool["name"] for tool in tools if not tool["enabled"])
        return {
            "agent": agent.to_dict(),
            "effective_permissions": {
                "allowed_tools": sorted(agent.allowed_tools),
                "disabled_tools": disabled_tools,
                "max_tool_calls_per_task": agent.max_tool_calls_per_task,
                "default_policy": "deny",
            },
            "tool_schemas": tools,
            "model_configuration": {
                "system_prompt_configured": bool(agent.system_prompt),
                "preferred_provider": agent.preferred_provider,
                "preferred_model": agent.preferred_model,
            },
        }
