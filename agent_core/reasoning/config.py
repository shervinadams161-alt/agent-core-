"""Bounded configuration for the goal-oriented reasoning subsystem."""

from __future__ import annotations

import os
from dataclasses import dataclass

from agent_core.errors import ConfigurationError
from agent_core.reasoning._validators import validate_timeout


@dataclass(frozen=True)
class ReasoningConfig:
    """Limits that bound reasoning, replanning, and execution.

    ``max_task_attempts`` includes the first attempt. A value of one means
    retries are disabled. The existing AgentConfig remains unchanged and
    continues to configure the shared Orchestrator/Agent primitives.
    """

    max_goals: int = 10_000
    max_tasks_per_plan: int = 1_000
    max_parallel_tasks: int = 4
    max_plan_revisions: int = 2
    max_evaluation_rounds: int = 2
    max_task_attempts: int = 1
    max_decisions: int = 10_000
    task_timeout: float | None = None

    def __post_init__(self) -> None:
        limits = (
            ("max_goals", self.max_goals, 100_000),
            ("max_tasks_per_plan", self.max_tasks_per_plan, 10_000),
            ("max_parallel_tasks", self.max_parallel_tasks, 32),
            ("max_plan_revisions", self.max_plan_revisions, 10),
            ("max_evaluation_rounds", self.max_evaluation_rounds, 10),
            ("max_task_attempts", self.max_task_attempts, 5),
            ("max_decisions", self.max_decisions, 100_000),
        )
        for name, value, maximum in limits:
            minimum = 0 if name in ("max_plan_revisions", "max_evaluation_rounds") else 1
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not (minimum <= value <= maximum)
            ):
                raise ConfigurationError(f"{name} must be an integer in [{minimum}, {maximum}]")
        if self.task_timeout is not None:
            try:
                object.__setattr__(
                    self, "task_timeout", validate_timeout(self.task_timeout, field="task_timeout")
                )
            except Exception as exc:
                raise ConfigurationError(str(exc)) from exc

    @classmethod
    def from_env(cls, prefix: str = "AGENT_CORE_REASONING_") -> ReasoningConfig:
        """Read only documented environment keys; malformed values fail closed."""

        def integer(name: str, default: int) -> int:
            raw = os.environ.get(prefix + name)
            if raw is None or raw == "":
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise ConfigurationError(f"{prefix}{name} must be an integer") from exc

        raw_timeout = os.environ.get(prefix + "TASK_TIMEOUT")
        if raw_timeout is None or raw_timeout == "":
            timeout = None
        else:
            try:
                timeout = float(raw_timeout)
            except ValueError as exc:
                raise ConfigurationError(f"{prefix}TASK_TIMEOUT must be a number") from exc

        return cls(
            max_goals=integer("MAX_GOALS", 10_000),
            max_tasks_per_plan=integer("MAX_TASKS_PER_PLAN", 1_000),
            max_parallel_tasks=integer("MAX_PARALLEL_TASKS", 4),
            max_plan_revisions=integer("MAX_PLAN_REVISIONS", 2),
            max_evaluation_rounds=integer("MAX_EVALUATION_ROUNDS", 2),
            max_task_attempts=integer("MAX_TASK_ATTEMPTS", 1),
            max_decisions=integer("MAX_DECISIONS", 10_000),
            task_timeout=timeout,
        )
