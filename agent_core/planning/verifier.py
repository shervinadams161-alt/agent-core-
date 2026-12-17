"""Deterministic plan verification.

A plan is verified *before* it is persisted as executable and again when an
execution is launched, against the live world (tool registry state and the
agent's grants), so a model-generated plan can never bypass the tool
governance that individual tool steps already go through.

The verifier is pure and deterministic: it takes the parsed step list and an
optional agent (for grant checks), looks the tool specs and enable state up
through :class:`~agent_core.tools.registry.ToolRegistry`, and returns a
:class:`~agent_core.planning.spec.VerificationReport` listing every issue with
a stable machine code.  No I/O, no clock, no randomness.

Checks, in order:

1. **Shape** — non-empty step list, at most ``MAX_PLAN_STEPS`` steps, valid
   unique ids (the parser in :mod:`agent_core.planning.spec` already rejects
   malformed shapes and duplicate ids; the verifier re-checks bounds).
2. **Graph** — dependencies must name existing steps (``unknown_dependency``)
   and the dependency graph must be acyclic (``cycle``).  Cycles are reported
   with the step ids that remain blocked by them.
3. **Ordering** — the canonical runtime executes steps in *declaration
   order*, so every dependency must be declared before the step that uses it
   (``dependency_order``).  The planner's repair loop reorders the steps.
4. **Tools** — every step names a registered tool (``unknown_tool``) that is
   enabled (``tool_disabled``), granted to the agent when an agent is
   supplied (``tool_not_granted``), and whose arguments match the declared
   input schema (``invalid_arguments``).  A ``$from`` reference leaf is
   replaced by a schema-conformant placeholder during this check: the runtime
   resolves it just before the permission/approval gate and the canonical
   tool gate validates the resolved arguments against the same schema.
5. **Budget** — at most ``MAX_PLAN_STEPS`` steps, at most
   ``MAX_DEPENDENCIES_PER_STEP`` dependencies per step and
   ``MAX_CONDITIONS`` expectations per step are enforced at parse time.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..errors import ValidationError
from ..models import Agent
from ..tasks.plan import is_reference
from ..tools.base import ToolSpec
from ..tools.validation import validate_arguments
from .spec import MAX_PLAN_STEPS, PlanStep, VerificationIssue, VerificationReport


def _topological_order(steps: Sequence[PlanStep]) -> tuple[list[str], bool]:
    """Kahn's algorithm over step ids; returns ``(order, acyclic)``."""
    ids = [step.id for step in steps]
    position = {step_id: index for index, step_id in enumerate(ids)}
    indegree = {step.id: 0 for step in steps}
    children: dict[str, list[str]] = {step.id: [] for step in steps}
    for step in steps:
        for dep in step.depends_on:
            if dep in indegree:
                children[dep].append(step.id)
                indegree[step.id] += 1
    ready = sorted((sid for sid, deg in indegree.items() if deg == 0), key=position.__getitem__)
    order: list[str] = []
    while ready:
        current = ready.pop(0)
        order.append(current)
        for child in children[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
        ready.sort(key=position.__getitem__)
    return order, len(order) == len(steps)


def _cycle_members(steps: Sequence[PlanStep]) -> list[str]:
    """Step ids that participate in (or are blocked by) a dependency cycle."""
    order, acyclic = _topological_order(steps)
    if acyclic:
        return []
    placed = set(order)
    return [step.id for step in steps if step.id not in placed]


def _conform_references(schema: Any, value: Any) -> Any:
    """Replace each ``$from`` reference leaf with a schema-conformant placeholder.

    A reference object may stand for any value: the runtime resolves it just
    before the permission/approval gate, and the canonical tool gate validates
    the resolved arguments against the same schema.  During verification the
    reference is therefore replaced by a placeholder of the type the schema
    declares at that position, so structural checks (required keys, unknown
    properties, sibling value types) still run on the surrounding arguments.
    """
    if is_reference(value):
        if not isinstance(schema, dict):
            return "reference"
        if schema.get("enum"):
            return schema["enum"][0]
        expected = schema.get("type")
        if isinstance(expected, list):
            expected = next((item for item in expected if item != "null"), "null")
        placeholders: dict[str, Any] = {
            "string": "reference",
            "integer": 1,
            "number": 1,
            "boolean": True,
            "array": [],
            "object": {},
            "null": None,
        }
        return placeholders.get(str(expected), "reference")
    if isinstance(value, dict):
        properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
        additional = schema.get("additionalProperties") if isinstance(schema, dict) else None
        return {
            key: _conform_references(
                properties.get(key, additional if isinstance(additional, dict) else None), item
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        item_schema = schema.get("items") if isinstance(schema, dict) else None
        return [_conform_references(item_schema, item) for item in value]
    return value


def _validate_arguments_for_spec(
    spec: ToolSpec,
    arguments: Mapping[str, Any],
    *,
    step_id: str,
) -> VerificationIssue | None:
    """Validate step arguments against the tool's declared input schema."""
    prepared = _conform_references(spec.input_schema, dict(arguments))
    try:
        validate_arguments(spec.input_schema, prepared)
    except ValidationError as exc:
        return VerificationIssue(
            code="invalid_arguments",
            message=f"step {step_id}: {exc.message}",
            step_id=step_id,
            path=_details_path(exc) or "$",
            tool=spec.name,
        )
    return None


def _details_path(exc: ValidationError) -> str | None:
    details = exc.details or {}
    path = details.get("path")
    return path if isinstance(path, str) else None


class PlanVerifier:
    """Deterministic verifier for a parsed plan."""

    def __init__(
        self,
        *,
        tool_specs: Mapping[str, ToolSpec],
        enabled_tools: frozenset[str],
    ) -> None:
        self._specs = dict(tool_specs)
        self._enabled = enabled_tools

    @classmethod
    def from_registry(cls, registry: Any) -> PlanVerifier:
        specs = {spec.name: spec for spec in registry.list_specs()}
        enabled = frozenset(name for name in specs if registry.is_enabled(name))
        return cls(tool_specs=specs, enabled_tools=enabled)

    # -- public -------------------------------------------------------------

    def verify(
        self,
        steps: Sequence[PlanStep],
        *,
        agent: Agent | None = None,
        agent_by_step: Mapping[str, Agent] | None = None,
        skip_agent_check: frozenset[str] = frozenset(),
        allow_forward_dependencies: bool = False,
    ) -> VerificationReport:
        issues: list[VerificationIssue] = []
        if not steps:
            return VerificationReport(
                ok=False,
                issues=(
                    VerificationIssue(code="empty_plan", message="a plan needs at least one step"),
                ),
            )
        if len(steps) > MAX_PLAN_STEPS:
            issues.append(
                VerificationIssue(
                    code="too_many_steps",
                    message=f"a plan supports at most {MAX_PLAN_STEPS} steps (got {len(steps)})",
                )
            )

        # 1. ids / graph / ordering
        ids = [step.id for step in steps]
        seen: set[str] = set()
        for step in steps:
            if step.id in seen:
                issues.append(
                    VerificationIssue(
                        code="duplicate_step_id",
                        message=f"step id {step.id!r} is declared more than once",
                        step_id=step.id,
                    )
                )
            seen.add(step.id)

        referenced_ids = {step.id for step in steps}
        for index, step in enumerate(steps):
            for dep in step.depends_on:
                if dep not in referenced_ids:
                    issues.append(
                        VerificationIssue(
                            code="unknown_dependency",
                            message=(
                                f"step {step.id}: depends_on names an unknown step id {dep!r}"
                            ),
                            step_id=step.id,
                            path=f"$.steps[{index}].depends_on",
                        )
                    )
                elif dep == step.id:
                    issues.append(
                        VerificationIssue(
                            code="self_dependency",
                            message=f"step {step.id} cannot depend on itself",
                            step_id=step.id,
                            path=f"$.steps[{index}].depends_on",
                        )
                    )
                else:
                    dep_index = ids.index(dep)
                    if not allow_forward_dependencies and dep_index > index:
                        issues.append(
                            VerificationIssue(
                                code="dependency_order",
                                message=(
                                    f"step {step.id} depends on {dep!r}, which is declared "
                                    f"later; move the dependency before its dependents"
                                ),
                                step_id=step.id,
                                path=f"$.steps[{index}].depends_on",
                            )
                        )

        order, acyclic = _topological_order(steps)
        if not acyclic:
            cyclic = _cycle_members(steps)
            issues.append(
                VerificationIssue(
                    code="cycle",
                    message=(
                        "the dependency graph contains a cycle involving: " + ", ".join(cyclic)
                        if cyclic
                        else "the dependency graph contains a cycle"
                    ),
                )
            )

        # 2. tools
        for step in steps:
            spec = self._specs.get(step.tool)
            if spec is None:
                issues.append(
                    VerificationIssue(
                        code="unknown_tool",
                        message=f"step {step.id}: tool {step.tool!r} is not registered",
                        step_id=step.id,
                        tool=step.tool,
                    )
                )
                continue
            if step.tool not in self._enabled:
                issues.append(
                    VerificationIssue(
                        code="tool_disabled",
                        message=f"step {step.id}: tool {step.tool!r} is disabled",
                        step_id=step.id,
                        tool=step.tool,
                    )
                )
            target_agent = (agent_by_step or {}).get(step.id, agent)
            if (
                target_agent is not None
                and step.id not in skip_agent_check
                and step.tool not in target_agent.allowed_tools
            ):
                issues.append(
                    VerificationIssue(
                        code="tool_not_granted",
                        message=(
                            f"step {step.id}: agent {target_agent.id} is not granted tool "
                            f"{step.tool!r}; ask an operator to grant it"
                        ),
                        step_id=step.id,
                        tool=step.tool,
                    )
                )
            argument_issue = _validate_arguments_for_spec(spec, step.arguments, step_id=step.id)
            if argument_issue is not None:
                issues.append(argument_issue)

        return VerificationReport(ok=not issues, issues=tuple(issues))

    def __call__(
        self,
        steps: Sequence[PlanStep],
        *,
        agent: Agent | None = None,
        agent_by_step: Mapping[str, Agent] | None = None,
        skip_agent_check: frozenset[str] = frozenset(),
        allow_forward_dependencies: bool = False,
    ) -> VerificationReport:
        return self.verify(
            steps,
            agent=agent,
            agent_by_step=agent_by_step,
            skip_agent_check=skip_agent_check,
            allow_forward_dependencies=allow_forward_dependencies,
        )


__all__ = ["PlanVerifier"]
