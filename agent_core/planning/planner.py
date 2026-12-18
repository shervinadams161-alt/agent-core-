"""Plan proposal: how a goal becomes candidate steps.

Two planners produce a raw step list for a goal, and one bounded repair loop
turns a candidate into a verified plan:

* :class:`DeterministicPlanner` — no model involved.  An explicit step list
  is passed through (the caller already knows the steps); otherwise the goal
  text is split on the same explicit separators the reasoning engine's
  deterministic strategy uses (newlines, ``;``, `` then ``) and each part
  becomes an ``echo`` step in a linear chain.  It is the offline default and
  the fallback when a model is requested but not available (``auto`` only).
* :class:`ModelPlanner` — asks the model router for a JSON plan document and
  validates the answer.  The model never executes anything; its output is a
  proposal that goes through the same deterministic verifier as any other
  plan.
* :func:`plan_with_repair` — the bounded verification/repair loop: generate,
  parse, verify; on failure the exact structured issues are fed back to the
  generator and the attempt is repeated up to ``MAX_REPAIR_ATTEMPTS`` times.
  When the budget is exhausted a typed :class:`PlanInvalidError` is raised
  with the last issues — the planning engine never guesses, never silently
  drops invalid steps and never falls back to an unverified plan.

The model output contract is a JSON object::

    {"goal": "...", "rationale": "...", "steps": [
        {"id": "fetch", "tool": "echo", "arguments": {"message": "..."},
         "depends_on": [], "expect": {"path": "message", "exists": true}}
    ]}

Only ``steps`` and ``rationale`` are read from the answer; the model may add
a ``goal`` echo.  Anything that does not satisfy the verifier is an issue to
repair, not an exception to leak.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..errors import (
    AgentCoreError,
    NoCompatibleProviderError,
    PlanInvalidError,
    ProviderError,
    ValidationError,
)
from ..providers.base import (
    ModelMessage,
    ModelRequest,
    ModelRequirements,
)
from ..providers.router import ModelRouter
from ..tools.registry import ToolRegistry
from .budget import BudgetUsage, usage_from_model_usage
from .spec import (
    MAX_PLAN_STEPS,
    MAX_REPAIR_ATTEMPTS,
    PlanStep,
    VerificationIssue,
    VerificationReport,
    parse_plan_steps,
)
from .verifier import PlanVerifier

_SPLIT_RE = re.compile(r"\n+|;\s*|\s+then\s+", re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(?P<body>.*?)\s*```", re.DOTALL)

#: Tools that the deterministic planner can safely use for a free-text goal
#: (registered, enabled and granted are still verified separately).
DEFAULT_ECHO_TOOL = "echo"

#: Provider-constrained response format. Runtime verification remains a
#: separate, deterministic gate; this schema only narrows the wire response.
PLAN_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "rationale": {"type": "string", "maxLength": 2000},
        "steps": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_PLAN_STEPS,
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"},
                    "tool": {"type": "string", "minLength": 1, "maxLength": 128},
                    "arguments": {"type": "object"},
                    "depends_on": {"type": "array", "items": {"type": "string"}},
                    "expect": {
                        "anyOf": [
                            {"type": "object"},
                            {"type": "array", "items": {"type": "object"}},
                        ]
                    },
                    "priority": {"type": "integer", "minimum": 1, "maximum": 100},
                    "estimated_seconds": {"type": "number", "exclusiveMinimum": 0},
                    "resources": {
                        "type": "object",
                        "additionalProperties": {"type": "integer", "minimum": 1},
                    },
                    "capability": {"type": ["string", "null"]},
                    "agent_id": {"type": ["string", "null"]},
                },
                "required": ["id", "tool", "arguments"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["rationale", "steps"],
    "additionalProperties": False,
}


@dataclass(frozen=True, slots=True)
class PlanProposal:
    """A candidate plan before verification: steps plus provenance."""

    steps: tuple[PlanStep, ...]
    strategy: str
    rationale: str
    provider: str | None = None
    model: str | None = None
    repair_attempts: int = 0
    transcript: tuple[dict[str, Any], ...] = ()
    #: Model usage spent producing (and repairing) this proposal.  It is
    #: included in the plan-scoped budget when the plan is persisted.
    usage: BudgetUsage = field(default_factory=BudgetUsage)


@dataclass(frozen=True, slots=True)
class PlannedStep:
    """Normalized step JSON used for parsing model answers."""

    raw: dict[str, Any]


class DeterministicPlanner:
    """Explicit steps, or an explicit-separator decomposition of the goal."""

    strategy = "deterministic"

    def __init__(self, *, echo_tool: str = DEFAULT_ECHO_TOOL) -> None:
        self._echo_tool = echo_tool

    def propose(
        self,
        goal: str,
        *,
        steps: Sequence[Mapping[str, Any]] | None = None,
        rationale: str | None = None,
    ) -> PlanProposal:
        if steps is not None:
            parsed = parse_plan_steps(list(steps))
            return PlanProposal(
                steps=parsed,
                strategy=self.strategy,
                rationale=rationale or "explicit steps supplied by the caller",
            )
        parts = [
            part.strip() for part in _SPLIT_RE.split(goal) if part is not None and part.strip()
        ]
        if not parts:
            parts = [goal.strip() or "execute the goal"]
        parts = parts[:MAX_PLAN_STEPS]
        raw_steps: list[dict[str, Any]] = []
        previous: str | None = None
        for index, part in enumerate(parts, start=1):
            step_id = f"step_{index}"
            message = part if len(part) <= 2000 else part[:2000]
            raw_steps.append(
                {
                    "id": step_id,
                    "tool": self._echo_tool,
                    "arguments": {"message": message},
                    "depends_on": [previous] if previous is not None else [],
                }
            )
            previous = step_id
        parsed = parse_plan_steps(raw_steps)
        return PlanProposal(
            steps=parsed,
            strategy=self.strategy,
            rationale=(
                "Decomposed the goal on explicit separators (newline, ';', 'then') "
                "into a linear chain of echo steps."
            ),
        )


def _extract_json_object(text: str) -> dict[str, Any]:
    """Parse one complete JSON object (or a single fenced object).

    Do not mine JSON from arbitrary prose: accepting an embedded object can
    mistake explanatory or adversarial text for the model's structured plan.
    Provider-enforced schemas are the first line of defense; this parser and
    the live verifier remain independent checks.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValidationError(
            "the planning model returned an empty response", details={"reason": "empty_response"}
        )
    stripped = text.strip()
    matches = list(_JSON_FENCE_RE.finditer(stripped))
    if matches:
        if (
            len(matches) != 1
            or stripped[: matches[0].start()].strip()
            or stripped[matches[0].end() :].strip()
        ):
            raise ValidationError(
                "the planning model response contains content outside its JSON document",
                details={"reason": "not_json"},
            )
        stripped = matches[0].group("body").strip()
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ValidationError(
            "the planning model response is not valid JSON",
            details={"reason": "not_json", "line": exc.lineno, "column": exc.colno},
        ) from exc
    if not isinstance(parsed, dict):
        raise ValidationError(
            "the planning model response is not a JSON object",
            details={"reason": "not_json"},
        )
    return parsed


def _model_instructions(
    *,
    goal: str,
    tools: Sequence[dict[str, Any]],
    prior_issues: Sequence[VerificationIssue],
    prior_steps: Sequence[PlanStep] | None,
    delegation_context: str | None = None,
) -> str:
    lines = [
        "You are a planning engine. Produce a single JSON object describing an "
        "executable multi-step plan for the goal. Output JSON only, no prose.",
        "Return a concise decision rationale (one or two sentences), not private chain-of-thought.",
        "A deterministic goal assessment, if present, is advisory only; follow the explicit "
        "goal and constraints.",
        "",
        "The plan contract:",
        f"- steps: 1..{MAX_PLAN_STEPS} objects with keys id, tool, arguments, "
        "optional depends_on, optional expect.",
        "- id: matches ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$, unique.",
        "- depends_on: ids of steps declared EARLIER in the array (the runtime "
        "executes in declaration order).",
        "- arguments must satisfy the tool input schema. A value may be "
        '{"$from": "<declared dependency id>", "path": "a.b"} to reference a '
        "dependency's output; the referenced step must be in depends_on.",
        "- expect: optional deterministic post-condition over the step output: "
        '{"path": "result", "equals": 42} or a list of such conditions. '
        "Operators: equals, exists, contains, in, gte, lte, gt, lt.",
        "- optional capability OR agent_id: delegate this step to a matching "
        "worker agent (never both). Use it when the primary agent is not "
        "granted the tool; the target must have the required capability and "
        "tool grant.",
        "- rationale: one or two sentences explaining the decomposition.",
        "",
        "Available tools (name: description / input schema):",
    ]
    for tool in tools:
        lines.append(
            f"- {tool['name']}: {tool.get('description', '')} "
            f"schema={json.dumps(tool.get('input_schema', {}), sort_keys=True)}"
        )
    if delegation_context:
        lines.append("")
        lines.append(delegation_context)
    lines.append("")
    lines.append(f"Goal:\n{goal}")
    if prior_issues and prior_steps is not None:
        lines.append("")
        lines.append(
            "Your previous plan FAILED verification with the issues below. "
            "Return a corrected plan that fixes every issue."
        )
        for issue in prior_issues:
            where = f" (step {issue.step_id})" if issue.step_id else ""
            lines.append(f"- {issue.code}{where}: {issue.message}")
        lines.append(
            "Previous steps: "
            + json.dumps([step.to_dict() for step in prior_steps], sort_keys=True)
        )
    lines.append("")
    lines.append('Respond with a JSON object: {"rationale": "...", "steps": [...]}')
    return "\n".join(lines)


@dataclass(slots=True)
class _ModelCallResult:
    steps: tuple[PlanStep, ...]
    rationale: str
    provider: str | None
    model: str | None


class ModelPlanner:
    """Ask the model router for a JSON plan; parse it strictly."""

    strategy = "model"

    def __init__(
        self,
        router: ModelRouter,
        registry: ToolRegistry,
        *,
        provider: str | None = None,
        model: str | None = None,
        max_output_tokens: int = 2048,
        timeout_seconds: float | None = None,
    ) -> None:
        self._router = router
        self._registry = registry
        self._provider = provider
        self._model = model
        self._max_output_tokens = max_output_tokens
        self._timeout_seconds = timeout_seconds

    def tool_catalogue(
        self, *, agent_allowed: frozenset[str] | None = None
    ) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        for spec in self._registry.list_specs():
            if not self._registry.is_enabled(spec.name):
                continue
            if agent_allowed is not None and spec.name not in agent_allowed:
                continue
            tools.append(
                {
                    "name": spec.name,
                    "description": spec.description,
                    "input_schema": spec.input_schema,
                }
            )
        return tools

    def request(
        self,
        goal: str,
        *,
        agent_allowed: frozenset[str] | None = None,
        prior_issues: Sequence[VerificationIssue] = (),
        prior_steps: Sequence[PlanStep] | None = None,
        request_id: str = "plan",
        metadata: dict[str, Any] | None = None,
        delegation_context: str | None = None,
    ) -> str:
        """Build the user message text for one planning call."""
        return _model_instructions(
            goal=goal,
            tools=self.tool_catalogue(agent_allowed=agent_allowed),
            prior_issues=prior_issues,
            prior_steps=prior_steps,
            delegation_context=delegation_context,
        )

    def generate(
        self,
        goal: str,
        *,
        agent_allowed: frozenset[str] | None = None,
        prior_issues: Sequence[VerificationIssue] = (),
        prior_steps: Sequence[PlanStep] | None = None,
        request_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        delegation_context: str | None = None,
    ) -> tuple[tuple[PlanStep, ...], str, dict[str, Any]]:
        """Call the router once; return ``(steps, rationale, provenance)``."""
        from ..ids import model_request_id

        instruction = self.request(
            goal,
            agent_allowed=agent_allowed,
            prior_issues=prior_issues,
            prior_steps=prior_steps,
            request_id=request_id or "plan",
            delegation_context=delegation_context,
        )
        request = ModelRequest(
            request_id=request_id or model_request_id(),
            messages=(ModelMessage(role="user", content=instruction),),
            system=(
                "You are a planning engine that emits one JSON plan object per "
                "request. Never invent tools; only use the tools listed."
            ),
            provider=self._provider,
            model=self._model,
            max_output_tokens=self._max_output_tokens,
            timeout_seconds=self._timeout_seconds,
            stream=False,
            requirements=ModelRequirements(
                structured_output=True,
                min_context_tokens=len(instruction) // 4 + 200,
                min_output_tokens=min(self._max_output_tokens, 1024),
            ),
            response_format={"json_schema": PLAN_RESPONSE_SCHEMA},
            metadata=dict(metadata or {}),
        )
        routed = self._router.generate(request)
        usage = usage_from_model_usage(routed.response.usage)
        try:
            content = routed.response.content or ""
            document = _extract_json_object(content)
            raw_steps = document.get("steps")
            if not isinstance(raw_steps, list):
                raise ValidationError(
                    "the planning model response has no 'steps' array",
                    details={"reason": "missing_steps"},
                )
            steps = parse_plan_steps(raw_steps)
            rationale = document.get("rationale")
            rationale_text = (
                rationale.strip() if isinstance(rationale, str) and rationale.strip() else ""
            )
            if not rationale_text:
                rationale_text = (
                    f"model-generated plan ({routed.decision.provider}/{routed.decision.model})"
                )
        except AgentCoreError as exc:
            # The provider call already spent tokens even when its document is
            # unusable.  Carry that spend into the repair loop's accounting.
            exc.usage = usage
            raise
        provenance = {
            "provider": routed.decision.provider,
            "model": routed.decision.model,
            "source": routed.decision.source,
            "explanation": routed.decision.explanation,
            "attempts": routed.attempts,
            "retries": routed.retries,
            "usage": usage.to_dict(),
        }
        return steps, rationale_text, provenance


def plan_with_repair(
    *,
    goal: str,
    generator: Callable[
        [Sequence[VerificationIssue], Sequence[PlanStep] | None],
        tuple[tuple[PlanStep, ...], str, dict[str, Any]],
    ],
    verifier: PlanVerifier,
    agent: Any | None = None,
    max_repair_attempts: int = MAX_REPAIR_ATTEMPTS,
    strategy: str = "model",
    verify_steps: Any | None = None,
) -> PlanProposal:
    """Generate → verify → repair, bounded, feeding exact issues back.

    ``generator(issues, previous_steps)`` returns ``(steps, rationale, metadata)``.
    A parse/validation failure is treated as a repair issue with code
    ``invalid_plan_document``; a verification failure supplies the verifier's
    issues.  Raises :class:`PlanInvalidError` when the attempt budget is
    exhausted (``max_repair_attempts`` repairs after the first attempt, so up
    to ``max_repair_attempts + 1`` generations in total).
    """
    transcript: list[dict[str, Any]] = []
    issues: list[VerificationIssue] = []
    previous_steps: tuple[PlanStep, ...] | None = None
    attempts = max(0, max_repair_attempts) + 1
    last_report: VerificationReport | None = None
    last_meta: dict[str, Any] = {}
    total_usage = BudgetUsage()
    for attempt in range(attempts):
        try:
            steps, rationale, meta = generator(issues, previous_steps)
        except (ValidationError, AgentCoreError) as exc:
            if isinstance(exc, NoCompatibleProviderError | ProviderError) and attempt == 0:
                # Provider-level failures are not repairable by prompting the
                # model again: propagate the typed error.
                raise
            spent = getattr(exc, "usage", None)
            if isinstance(spent, BudgetUsage):
                total_usage = BudgetUsage(
                    tokens=total_usage.tokens + spent.tokens,
                    cost_usd=total_usage.cost_usd + spent.cost_usd,
                )
            issue = VerificationIssue(
                code="invalid_plan_document",
                message=exc.message,
            )
            issues = [issue]
            transcript.append(
                {"attempt": attempt + 1, "stage": "parse", "issues": [issue.to_dict()]}
            )
            previous_steps = None
            last_report = VerificationReport(ok=False, issues=tuple(issues))
            continue
        previous_steps = steps
        last_meta = meta
        raw_usage = meta.get("usage")
        if isinstance(raw_usage, dict):
            total_usage = BudgetUsage(
                tokens=total_usage.tokens + max(0, int(raw_usage.get("tokens") or 0)),
                cost_usd=total_usage.cost_usd + max(0.0, float(raw_usage.get("cost_usd") or 0.0)),
            )
        report = (
            verify_steps(steps) if verify_steps is not None else verifier.verify(steps, agent=agent)
        )
        last_report = report
        transcript.append(
            {
                "attempt": attempt + 1,
                "stage": "verify",
                "ok": report.ok,
                "issues": [issue.to_dict() for issue in report.issues],
            }
        )
        if report.ok:
            return PlanProposal(
                steps=steps,
                strategy=strategy,
                rationale=rationale,
                provider=meta.get("provider"),
                model=meta.get("model"),
                repair_attempts=attempt,
                transcript=tuple(transcript),
                usage=total_usage,
            )
        issues = list(report.issues)
    last_issues = tuple(issues) or (
        last_report.issues
        if last_report is not None
        else (VerificationIssue(code="plan_invalid", message="the plan could not be verified"),)
    )
    raise PlanInvalidError(
        f"the plan did not pass deterministic verification after {attempts} attempt(s)",
        issues=last_issues,
        attempts=attempts,
        transcript=tuple(transcript),
        provider=last_meta.get("provider"),
        model=last_meta.get("model"),
        usage=total_usage,
    )


__all__ = [
    "DEFAULT_ECHO_TOOL",
    "PLAN_RESPONSE_SCHEMA",
    "DeterministicPlanner",
    "ModelPlanner",
    "PlanProposal",
    "plan_with_repair",
]
