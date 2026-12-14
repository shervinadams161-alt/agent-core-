"""Runtime contract (provider-independent)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from ..models import Task


@dataclass(frozen=True, slots=True)
class ExecutionReport:
    task: Task
    completed: bool
    tool_executions: list[dict[str, Any]] = field(default_factory=list)
    pending_approval_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task.to_dict(),
            "completed": self.completed,
            "tool_executions": self.tool_executions,
            "pending_approval_id": self.pending_approval_id,
        }


class AgentRuntime(Protocol):
    def execute(self, task_id: str, *, trace_id: str | None = None) -> ExecutionReport: ...
