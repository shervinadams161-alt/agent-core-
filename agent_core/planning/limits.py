"""Planning limits and safety budgets.

All limits are explicit, bounded and validated at construction.  They bound
the *whole plan*, not just one model call: task count, decomposition depth,
concurrency, replanning iterations and per-plan token/time budgets.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..errors import ConfigurationError


@dataclass(frozen=True, slots=True)
class PlanningLimits:
    """Bounded knobs for planning, scheduling and replanning."""

    max_steps: int = 20
    max_decomposition_depth: int = 3
    max_concurrent_tasks: int = 1
    max_replanning_iterations: int = 2
    max_step_attempts: int = 1
    max_plan_tokens: int = 0  # 0 means "no plan-specific ceiling"
    max_plan_cost_usd: float | None = None
    max_plan_seconds: float | None = None

    def __post_init__(self) -> None:
        bounds = {
            "max_steps": (1, 20),
            "max_decomposition_depth": (1, 8),
            "max_concurrent_tasks": (1, 32),
            "max_replanning_iterations": (0, 10),
            "max_step_attempts": (1, 5),
            "max_plan_tokens": (0, 1_000_000_000),
        }
        for name, (low, high) in bounds.items():
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not (low <= value <= high):
                raise ConfigurationError(f"planning.{name} must be an integer in [{low}, {high}]")
        if self.max_plan_cost_usd is not None:
            if (
                isinstance(self.max_plan_cost_usd, bool)
                or not isinstance(self.max_plan_cost_usd, int | float)
                or not (0 <= float(self.max_plan_cost_usd) <= 1_000_000)
            ):
                raise ConfigurationError("planning.max_plan_cost_usd must be in [0, 1000000]")
            object.__setattr__(self, "max_plan_cost_usd", float(self.max_plan_cost_usd))
        if self.max_plan_seconds is not None:
            if (
                isinstance(self.max_plan_seconds, bool)
                or not isinstance(self.max_plan_seconds, int | float)
                or not (0 < float(self.max_plan_seconds) <= 7 * 24 * 3600)
            ):
                raise ConfigurationError("planning.max_plan_seconds must be in (0, 604800]")
            object.__setattr__(self, "max_plan_seconds", float(self.max_plan_seconds))

    def to_dict(self) -> dict[str, int | float | None]:
        return {
            "max_steps": self.max_steps,
            "max_decomposition_depth": self.max_decomposition_depth,
            "max_concurrent_tasks": self.max_concurrent_tasks,
            "max_replanning_iterations": self.max_replanning_iterations,
            "max_step_attempts": self.max_step_attempts,
            "max_plan_tokens": self.max_plan_tokens,
            "max_plan_cost_usd": self.max_plan_cost_usd,
            "max_plan_seconds": self.max_plan_seconds,
        }


__all__ = ["PlanningLimits"]
