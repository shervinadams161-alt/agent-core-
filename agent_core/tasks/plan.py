"""Task input plan contract.

A task's ``input`` declares what the agent should execute:

* single step: ``{"tool": "echo", "arguments": {"message": "hi"}}``
* multiple steps: ``{"steps": [{"tool": "echo", "arguments": {...}}, ...]}``
* model task (Phase 2): ``{"prompt": "..."}`` — the runtime loads the session
  context, asks the routed model, and treats any tool call the model proposes
  as a *proposal* gated by the permission/approval system.  Optional keys:
  ``provider``, ``model``, ``max_output_tokens``.

Step dependencies (Phase 3)
---------------------------
A step may declare an ``id`` and ``depends_on`` (ids of **earlier** steps):

``{"id": "fetch", "tool": "echo", "arguments": {"message": "hi"}}``
``{"id": "use", "tool": "echo", "depends_on": ["fetch"],
   "arguments": {"message": {"$from": "fetch", "path": "message"}}}``

A step runs only after every step it depends on has succeeded.  An argument
value of the form ``{"$from": "<step id>", "path": "a.b[0]"}`` is a *reference*
that is resolved against the checkpointed output of that dependency just
before the step executes (the resolved arguments are what the permission and
approval gate sees).  Because dependencies may only point at earlier steps,
the plan is acyclic by construction and plan order is a valid execution order.

Unknown top-level keys are rejected, the steps list is bounded, and every
step requires a non-empty tool name with an object of arguments.  The plan is
validated at task creation so a malformed task is never persisted.

Programmatic gates (``expect``)
-------------------------------
A step may declare ``expect``: one condition object or a list of conditions
evaluated deterministically against the step's own output **after** the tool
succeeded and **before** the step is checkpointed as ``succeeded``::

    {"id": "calc", "tool": "math.evaluate", "arguments": {"expression": "6*7"},
     "expect": {"path": "result", "equals": 42}}

Operators: ``equals``, ``exists``, ``contains``, ``in`` and the numeric bounds
``gte`` / ``lte`` / ``gt`` / ``lt`` (see :mod:`agent_core.tasks.step_gates`).
A violated gate fails the step and the task with
``error.code = "expectation_failed"`` — a deterministic failure that is never
retried automatically.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..errors import AgentCoreError, ValidationError
from .step_gates import parse_expectations

MAX_STEPS = 20
MAX_TITLE_LENGTH = 200
MAX_DEPENDENCIES_PER_STEP = 20
_STEP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
REFERENCE_KEY = "$from"
_REFERENCE_KEYS = frozenset({REFERENCE_KEY, "path"})
_PATH_TOKEN_RE = re.compile(r"[^.\[\]]+")


@dataclass(frozen=True, slots=True)
class StepPlan:
    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)
    id: str | None = None
    depends_on: tuple[str, ...] = ()
    expect: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"tool": self.tool, "arguments": self.arguments}
        if self.id is not None:
            payload["id"] = self.id
        if self.depends_on:
            payload["depends_on"] = list(self.depends_on)
        if self.expect:
            payload["expect"] = [dict(condition) for condition in self.expect]
        return payload


class UnresolvedReferenceError(AgentCoreError):
    """A step argument reference could not be resolved against upstream output."""

    code = "unresolved_reference"
    http_status = 409


# --- references ---------------------------------------------------------------


def is_reference(value: Any) -> bool:
    """True for a ``{"$from": ..., "path"?: ...}`` reference object."""
    return isinstance(value, dict) and REFERENCE_KEY in value and set(value) <= _REFERENCE_KEYS


def collect_references(value: Any) -> set[str]:
    """Return every step id referenced anywhere inside ``value``."""
    found: set[str] = set()
    if is_reference(value):
        source = value.get(REFERENCE_KEY)
        if isinstance(source, str):
            found.add(source)
        return found
    if isinstance(value, dict):
        for item in value.values():
            found |= collect_references(item)
    elif isinstance(value, list):
        for item in value:
            found |= collect_references(item)
    return found


def _validate_reference_shapes(value: Any, *, path: str) -> None:
    if is_reference(value):
        if not isinstance(value.get(REFERENCE_KEY), str) or not value[REFERENCE_KEY]:
            raise ValidationError(
                f"{path}: reference '{REFERENCE_KEY}' must be a non-empty step id",
                details={"path": path},
            )
        spec = value.get("path")
        if spec is not None and not isinstance(spec, str):
            raise ValidationError(
                f"{path}: reference 'path' must be a string", details={"path": path}
            )
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _validate_reference_shapes(item, path=f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _validate_reference_shapes(item, path=f"{path}[{index}]")


def validate_reference_shapes(value: Any, *, path: str) -> None:
    """Public alias used by the planning engine's step parser."""
    _validate_reference_shapes(value, path=path)


def resolve_arguments(
    arguments: Mapping[str, Any],
    outputs: Mapping[str, dict[str, Any] | None],
) -> dict[str, Any]:
    """Return ``arguments`` with every reference resolved against ``outputs``.

    ``outputs`` maps a dependency step id to its checkpointed output.  A
    reference to a step without a checkpointed output, or a path that does not
    exist, raises :class:`UnresolvedReferenceError` — never a silent ``None``.
    """
    resolved = _resolve(dict(arguments), outputs, "$")
    return resolved if isinstance(resolved, dict) else {}


def _resolve(value: Any, outputs: Mapping[str, dict[str, Any] | None], path: str) -> Any:
    if is_reference(value):
        source = value[REFERENCE_KEY]
        if source not in outputs:
            raise UnresolvedReferenceError(
                f"{path}: no checkpointed output for step {source!r}",
                details={"path": path, "step_id": source},
            )
        target = outputs[source]
        spec = value.get("path")
        if spec is None or spec == "":
            return copy.deepcopy(target)
        return copy.deepcopy(_resolve_path(target, spec, f"{path}->{source}"))
    if isinstance(value, dict):
        return {key: _resolve(item, outputs, f"{path}.{key}") for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve(item, outputs, f"{path}[{index}]") for index, item in enumerate(value)]
    return value


def _resolve_path(value: Any, spec: str, where: str) -> Any:
    current = value
    for token in _PATH_TOKEN_RE.findall(spec):
        if isinstance(current, dict):
            if token not in current:
                raise UnresolvedReferenceError(
                    f"{where}: output has no key {token!r}", details={"path": where, "key": token}
                )
            current = current[token]
        elif isinstance(current, list):
            try:
                index = int(token)
            except ValueError as exc:
                raise UnresolvedReferenceError(
                    f"{where}: {token!r} is not a list index", details={"path": where}
                ) from exc
            if not -len(current) <= index < len(current):
                raise UnresolvedReferenceError(
                    f"{where}: list index {index} is out of range", details={"path": where}
                )
            current = current[index]
        else:
            raise UnresolvedReferenceError(
                f"{where}: cannot read {token!r} from a {type(current).__name__}",
                details={"path": where},
            )
    return current


# --- parsing ------------------------------------------------------------------


def _parse_step(raw: Any, *, index: int, seen_ids: set[str]) -> StepPlan:
    if not isinstance(raw, dict):
        raise ValidationError(
            f"steps[{index}] must be an object", details={"path": f"$.steps[{index}]"}
        )
    allowed_keys = {"tool", "arguments", "id", "depends_on", "expect"}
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
    step_id = raw.get("id")
    if step_id is not None:
        if not isinstance(step_id, str) or not _STEP_ID_RE.match(step_id):
            raise ValidationError(
                f"steps[{index}].id must match ^[A-Za-z0-9][A-Za-z0-9_.-]{{0,63}}$",
                details={"path": f"$.steps[{index}].id"},
            )
        if step_id in seen_ids:
            raise ValidationError(
                f"steps[{index}].id duplicates an earlier step id: {step_id}",
                details={"path": f"$.steps[{index}].id", "id": step_id},
            )
    raw_depends = raw.get("depends_on", [])
    if raw_depends is None:
        raw_depends = []
    if not isinstance(raw_depends, list) or not all(isinstance(d, str) for d in raw_depends):
        raise ValidationError(
            f"steps[{index}].depends_on must be an array of step ids",
            details={"path": f"$.steps[{index}].depends_on"},
        )
    if len(set(raw_depends)) != len(raw_depends):
        raise ValidationError(
            f"steps[{index}].depends_on contains duplicate ids",
            details={"path": f"$.steps[{index}].depends_on"},
        )
    if len(raw_depends) > MAX_DEPENDENCIES_PER_STEP:
        raise ValidationError(
            f"steps[{index}].depends_on supports at most {MAX_DEPENDENCIES_PER_STEP} ids",
            details={"path": f"$.steps[{index}].depends_on"},
        )
    if raw_depends and step_id is None:
        raise ValidationError(
            f"steps[{index}] declares depends_on and therefore requires an id",
            details={"path": f"$.steps[{index}].id"},
        )
    if step_id is not None and step_id in raw_depends:
        raise ValidationError(
            f"steps[{index}] cannot depend on itself", details={"path": f"$.steps[{index}].id"}
        )
    forward = [d for d in raw_depends if d not in seen_ids]
    if forward:
        raise ValidationError(
            f"steps[{index}].depends_on references unknown or later step id(s): {sorted(forward)}",
            details={"path": f"$.steps[{index}].depends_on", "unknown": sorted(forward)},
        )
    _validate_reference_shapes(arguments, path=f"$.steps[{index}].arguments")
    undeclared = sorted(collect_references(arguments) - set(raw_depends))
    if undeclared:
        raise ValidationError(
            f"steps[{index}].arguments reference step(s) not declared in depends_on: {undeclared}",
            details={"path": f"$.steps[{index}].arguments", "undeclared": undeclared},
        )
    if step_id is not None:
        seen_ids.add(step_id)
    expect = parse_expectations(raw.get("expect"))
    return StepPlan(
        tool=tool,
        arguments=dict(arguments),
        id=step_id,
        depends_on=tuple(raw_depends),
        expect=expect,
    )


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
        seen_ids: set[str] = set()
        return [_parse_step(step, index=i, seen_ids=seen_ids) for i, step in enumerate(steps)]

    if "tool" in raw:
        unknown = set(raw) - {"tool", "arguments"}
        if unknown:
            raise ValidationError(
                f"task input has unknown keys: {sorted(unknown)}",
                details={"unknown": sorted(unknown)},
            )
        arguments = raw.get("arguments", {})
        if isinstance(arguments, dict):
            _validate_reference_shapes(arguments, path="$.arguments")
            if collect_references(arguments):
                raise ValidationError(
                    "a single-step task cannot use argument references (no dependencies)",
                    details={"path": "$.arguments"},
                )
        return [
            _parse_step({"tool": raw.get("tool"), "arguments": arguments}, index=0, seen_ids=set())
        ]

    raise ValidationError(
        "task input must declare either 'tool' (+ 'arguments') or 'steps'",
        details={"path": "$"},
    )


__all__ = [
    "MAX_STEPS",
    "MAX_TITLE_LENGTH",
    "REFERENCE_KEY",
    "ModelTaskPlan",
    "StepPlan",
    "UnresolvedReferenceError",
    "collect_references",
    "is_model_task_input",
    "is_reference",
    "parse_model_task_input",
    "parse_task_input",
    "resolve_arguments",
    "validate_reference_shapes",
    "validate_task_input",
]
