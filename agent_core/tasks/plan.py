"""Task input plan contract.

A task's ``input`` declares what the agent should execute:

* single step: ``{"tool": "echo", "arguments": {"message": "hi"}}``
* multiple steps: ``{"steps": [{"tool": "echo", "arguments": {...}}, ...]}``
* model task (Phase 2): ``{"prompt": "..."}`` — the runtime loads the session
  context, asks the routed model, and treats any tool call the model proposes
  as a *proposal* gated by the permission/approval system.  Optional keys:
  ``provider``, ``model``, ``system`` (must not override the agent's system
  prompt), ``max_output_tokens``.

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


MAX_PROMPT_LENGTH = 32_000
_MODEL_INPUT_KEYS = frozenset({"prompt", "provider", "model", "max_output_tokens"})


@dataclass(frozen=True, slots=True)
class ModelTaskPlan:
    """Validated input for a model-backed task."""

    prompt: str
    provider: str | None = None
    model: str | None = None
    max_output_tokens: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt": self.prompt,
            "provider": self.provider,
            "model": self.model,
            "max_output_tokens": self.max_output_tokens,
        }


def is_model_task_input(raw: dict[str, Any] | None) -> bool:
    """True when the input declares a model task (``prompt`` key)."""
    return isinstance(raw, dict) and "prompt" in raw


def parse_model_task_input(raw: dict[str, Any] | None) -> ModelTaskPlan:
    """Parse and validate a model-task input (``{"prompt": "..."}``)."""
    if not isinstance(raw, dict):
        raise ValidationError("task input must be an object", details={"path": "$"})
    unknown = set(raw) - _MODEL_INPUT_KEYS
    if unknown:
        raise ValidationError(
            f"task input has unknown keys: {sorted(unknown)}",
            details={"unknown": sorted(unknown)},
        )
    prompt = raw.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValidationError(
            "input.prompt must be a non-empty string", details={"path": "$.prompt"}
        )
    if len(prompt) > MAX_PROMPT_LENGTH:
        raise ValidationError(
            f"input.prompt supports at most {MAX_PROMPT_LENGTH} characters",
            details={"path": "$.prompt", "max_length": MAX_PROMPT_LENGTH},
        )
    provider = raw.get("provider")
    if provider is not None and (not isinstance(provider, str) or not provider.strip()):
        raise ValidationError(
            "input.provider must be a non-empty string", details={"path": "$.provider"}
        )
    model = raw.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ValidationError("input.model must be a non-empty string", details={"path": "$.model"})
    max_out = raw.get("max_output_tokens")
    if max_out is not None and (
        isinstance(max_out, bool) or not isinstance(max_out, int) or not (1 <= max_out <= 32000)
    ):
        raise ValidationError(
            "input.max_output_tokens must be an integer between 1 and 32000",
            details={"path": "$.max_output_tokens"},
        )
    return ModelTaskPlan(
        prompt=prompt,
        provider=provider.strip() if isinstance(provider, str) else None,
        model=model.strip() if isinstance(model, str) else None,
        max_output_tokens=max_out,
    )


def validate_task_input(raw: dict[str, Any] | None) -> None:
    """Validate task input of either kind (tool plan or model task)."""
    if is_model_task_input(raw):
        parse_model_task_input(raw)
    else:
        parse_task_input(raw)


def parse_task_input(raw: dict[str, Any] | None) -> list[StepPlan]:
    """Parse and validate task input into an ordered plan of tool steps."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValidationError("task input must be an object", details={"path": "$"})

    if "prompt" in raw:
        raise ValidationError(
            "this is a model task (input.prompt); use parse_model_task_input",
            details={"path": "$", "kind": "model_task"},
        )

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
