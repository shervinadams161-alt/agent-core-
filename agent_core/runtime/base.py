"""Runtime contract (provider-independent)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from ..models import Task


@dataclass(frozen=True, slots=True)
class ExecutionReport:
    """Outcome of one execution call.

    ``tool_executions`` lists the executions performed by *this* call.
    ``attempt`` is the task's current attempt number, ``steps`` the persisted
    step checkpoints (tool-plan tasks) and ``next_attempt_at`` the ISO time a
    scheduled retry becomes due (``None`` unless the task was parked for retry).
    """

    task: Task
    completed: bool
    tool_executions: list[dict[str, Any]] = field(default_factory=list)
    pending_approval_id: str | None = None
    attempt: int = 0
    steps: list[dict[str, Any]] = field(default_factory=list)
    next_attempt_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task.to_dict(),
            "completed": self.completed,
            "tool_executions": self.tool_executions,
            "pending_approval_id": self.pending_approval_id,
            "attempt": self.attempt,
            "steps": self.steps,
            "next_attempt_at": self.next_attempt_at,
        }


class AgentRuntime(Protocol):
    def execute(self, task_id: str, *, trace_id: str | None = None) -> ExecutionReport: ...
