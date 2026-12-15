"""Execution context construction from persisted entities."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..models import Agent, Session, Task
from ..tools.base import ToolSpec
from ..tools.registry import ToolRegistry


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Everything a runtime needs to execute one task, without provider specifics."""

    task_id: str
    agent_id: str
    session_id: str
    agent_name: str
    agent_version: str
    capabilities: tuple[str, ...]
    granted_tools: tuple[str, ...]
    available_tools: tuple[ToolSpec, ...]
    remaining_tool_calls: int
    task_input: dict[str, Any] = field(default_factory=dict)
    trace_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "agent_name": self.agent_name,
            "agent_version": self.agent_version,
            "capabilities": list(self.capabilities),
            "granted_tools": list(self.granted_tools),
            "available_tools": [s.to_dict() for s in self.available_tools],
            "remaining_tool_calls": self.remaining_tool_calls,
            "task_input": self.task_input,
            "trace_id": self.trace_id,
        }


class ContextBuilder:
    """Builds :class:`ExecutionContext` objects from agent/session/task state."""

    def __init__(self, registry: ToolRegistry) -> None:
        self._registry = registry

    def build(
        self,
        *,
        agent: Agent,
        session: Session,
        task: Task,
        trace_id: str | None = None,
    ) -> ExecutionContext:
        granted = tuple(sorted(agent.allowed_tools))
        available_specs = tuple(
            spec for spec in self._registry.list_specs() if spec.name in agent.allowed_tools
        )
        remaining = max(0, agent.max_tool_calls_per_task - task.tool_calls)
        return ExecutionContext(
            task_id=task.id,
            agent_id=agent.id,
            session_id=session.id,
            agent_name=agent.name,
            agent_version=agent.version,
            capabilities=agent.capabilities,
            granted_tools=granted,
            available_tools=available_specs,
            remaining_tool_calls=remaining,
            task_input=dict(task.input),
            trace_id=trace_id,
        )

    def describe(self, ctx: ExecutionContext) -> dict[str, Any]:
        return ctx.to_dict()
