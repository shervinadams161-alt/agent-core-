"""Task input plan contract.

A task's ``input`` declares what the agent should execute:

* single step: ``{"tool": "echo", "arguments": {"message": "hi"}}``
* multiple steps: ``{"steps": [{"tool": "echo", "arguments": {...}}, ...]}``

Unknown top-level keys are rejected, the steps list is bounded, and every
step requires a non-empty tool name with an object of arguments.  The plan is
validated at task creation so a malformed task is never persisted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..errors import ValidationError

MAX_STEPS = 20
MAX_TITLE_LENGTH = 200


@dataclass(frozen=True, slots=True)
class StepPlan:
    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"tool": self.tool, "arguments": self.arguments}


def _parse_step(raw: Any, *, index: int) -> StepPlan:
    if not isinstance(raw, dict):
        raise ValidationError(
            f"steps[{index}] must be an object", details={"path": f"$.steps[{index}]"}
        )
    allowed_keys = {"tool", "arguments"}
    unknown = set(raw) - allowed_keys
    if unknown:
        raise ValidationError(
            f"steps[{index}] has unknown keys: {sorted(unknown)}",
            details={"path": f"$.steps[{index}]", "unknown": sorted(unknown)},
        )
    tool = raw.get("tool")
    if not isinstance(tool, str) or not tool.strip():
        raise ValidationError(
            f"steps[{index}].tool must be a non-empty string",
            details={"path": f"$.steps[{index}].tool"},
        )
    arguments = raw.get("arguments", {})
    if not isinstance(arguments, dict):
        raise ValidationError(
            f"steps[{index}].arguments must be an object",
            details={"path": f"$.steps[{index}].arguments"},
        )
    return StepPlan(tool=tool, arguments=dict(arguments))


def parse_task_input(raw: dict[str, Any] | None) -> list[StepPlan]:
    """Parse and validate task input into an ordered plan of tool steps."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValidationError("task input must be an object", details={"path": "$"})

    if "steps" in raw:
        unknown = set(raw) - {"steps"}
        if unknown:
            raise ValidationError(
                f"task input has unknown keys: {sorted(unknown)}",
                details={"unknown": sorted(unknown)},
            )
        steps = raw["steps"]
        if not isinstance(steps, list) or not steps:
            raise ValidationError(
                "input.steps must be a non-empty array", details={"path": "$.steps"}
            )
        if len(steps) > MAX_STEPS:
            raise ValidationError(
                f"input.steps supports at most {MAX_STEPS} steps",
                details={"path": "$.steps", "max_steps": MAX_STEPS},
            )
        return [_parse_step(step, index=i) for i, step in enumerate(steps)]

    if "tool" in raw:
        unknown = set(raw) - {"tool", "arguments"}
        if unknown:
            raise ValidationError(
                f"task input has unknown keys: {sorted(unknown)}",
                details={"unknown": sorted(unknown)},
            )
        return [
            _parse_step({"tool": raw.get("tool"), "arguments": raw.get("arguments", {})}, index=0)
        ]

    raise ValidationError(
        "task input must declare either 'tool' (+ 'arguments') or 'steps'",
        details={"path": "$"},
    )
