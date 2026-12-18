"""Structured goal understanding.

A goal is parsed into an explicit, inspectable contract before planning:
objective, constraints, success criteria, assumptions and clarification
questions.  The parser is deterministic; a caller may also supply the
structured fields directly.  Ambiguity is surfaced as a clarification
request instead of being silently "resolved" by a model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..errors import ValidationError

MAX_CRITERIA = 20
MAX_CONSTRAINTS = 20
MAX_TEXT = 2000

_ACTION_VERBS = (
    "build",
    "check",
    "compare",
    "compute",
    "create",
    "delete",
    "deploy",
    "echo",
    "evaluate",
    "fetch",
    "find",
    "generate",
    "inspect",
    "list",
    "migrate",
    "read",
    "remove",
    "run",
    "search",
    "send",
    "test",
    "update",
    "validate",
    "verify",
    "write",
)
_ACTION_VERB_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(verb) for verb in _ACTION_VERBS) + r")\b",
    re.IGNORECASE,
)
_CONSTRAINT_RE = re.compile(
    r"(?:^|\n)\s*(?:constraint|must|do not|never|only|avoid)\s*[:\-]?\s*(.+)",
    re.IGNORECASE,
)
_CRITERION_RE = re.compile(
    r"(?:^|\n)\s*(?:success|done|accept|verify|ensure)\s*[:\-]?\s*(.+)",
    re.IGNORECASE,
)


_ASSESSMENT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("coordination", re.compile(r"\b(delegate|specialist|multiple agents|multi-agent)\b", re.I)),
    ("coding", re.compile(r"\b(code|implement|refactor|debug|fix|bug|software)\b", re.I)),
    ("research", re.compile(r"\b(research|search|look up|find sources|investigate)\b", re.I)),
    ("analysis", re.compile(r"\b(analy[sz]e|compare|evaluate|assess|diagnos)\w*\b", re.I)),
    ("planning", re.compile(r"\b(plan|roadmap|decompose|organize|schedule)\w*\b", re.I)),
    (
        "execution",
        re.compile(
            r"\b(create|delete|deploy|fetch|migrate|read|run|send|test|update|write)\b", re.I
        ),
    ),
    ("information", re.compile(r"\b(explain|summari[sz]e|describe|what|why|how)\b", re.I)),
)
_TOOL_SIGNAL_RE = re.compile(
    r"\b(search|look up|fetch|find|research|read|run|execute|test|deploy|migrate|"
    r"send|update|delete)\b",
    re.I,
)
_ACTION_SIGNAL_RE = re.compile(
    r"\b(build|check|compare|compute|create|delete|deploy|evaluate|fetch|find|generate|"
    r"implement|inspect|migrate|read|remove|research|run|search|send|test|update|validate|"
    r"verify|write)\b",
    re.I,
)
_COMPLEXITY_MARKER_RE = re.compile(
    r"\b(end[- ]to[- ]end|comprehensive|architecture|multiple agents|multi-agent|"
    r"cross[- ]functional|full system|several components)\b",
    re.I,
)


@dataclass(frozen=True, slots=True)
class GoalAssessment:
    """Transparent lexical assessment; labels are heuristics, not probabilities."""

    intent: str
    complexity: str
    likely_requires_tools: bool
    likely_requires_delegation: bool
    signals: tuple[str, ...] = ()
    basis: str = "deterministic_heuristic"

    def __post_init__(self) -> None:
        if self.intent not in {
            "coordination",
            "coding",
            "research",
            "analysis",
            "planning",
            "execution",
            "information",
            "unknown",
        }:
            raise ValidationError("goal assessment intent is invalid")
        if self.complexity not in {"simple", "multi_step", "complex"}:
            raise ValidationError("goal assessment complexity is invalid")
        if not isinstance(self.likely_requires_tools, bool) or not isinstance(
            self.likely_requires_delegation, bool
        ):
            raise ValidationError("goal assessment flags must be booleans")
        if self.basis != "deterministic_heuristic":
            raise ValidationError("goal assessment basis must identify the heuristic source")
        if not isinstance(self.signals, tuple) or len(self.signals) > 12:
            raise ValidationError("goal assessment signals must be a bounded tuple")

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "complexity": self.complexity,
            "likely_requires_tools": self.likely_requires_tools,
            "likely_requires_delegation": self.likely_requires_delegation,
            "signals": list(self.signals),
            "basis": self.basis,
        }


def assess_goal(goal: str) -> GoalAssessment:
    """Classify lexical signals without a model call or confidence claim."""
    if not isinstance(goal, str) or not goal.strip():
        raise ValidationError("goal must be a non-empty string")
    text = goal.strip()
    intent = next(
        (name for name, pattern in _ASSESSMENT_RULES if pattern.search(text)),
        "unknown",
    )
    actions = tuple(
        dict.fromkeys(match.group(0).casefold() for match in _ACTION_SIGNAL_RE.finditer(text))
    )
    explicit_parts = [
        part for part in re.split(r"\n+|;|\bthen\b", text, flags=re.I) if part.strip()
    ]
    complex_marker = _COMPLEXITY_MARKER_RE.search(text) is not None
    if complex_marker or len(actions) >= 3 or len(explicit_parts) >= 4:
        complexity = "complex"
    elif len(actions) >= 2 or len(explicit_parts) >= 2:
        complexity = "multi_step"
    else:
        complexity = "simple"
    delegation = intent == "coordination"
    signals = [f"intent_rule:{intent}" if intent != "unknown" else "intent_rule:no_match"]
    if len(actions) >= 2:
        signals.append(f"distinct_actions:{len(actions)}")
    if len(explicit_parts) >= 2:
        signals.append(f"explicit_parts:{len(explicit_parts)}")
    if complex_marker:
        signals.append("complexity_marker:matched")
    if _TOOL_SIGNAL_RE.search(text):
        signals.append("tool_verb:matched")
    if delegation:
        signals.append("delegation_language:matched")
    return GoalAssessment(
        intent=intent,
        complexity=complexity,
        likely_requires_tools=_TOOL_SIGNAL_RE.search(text) is not None,
        likely_requires_delegation=delegation,
        signals=tuple(signals[:12]),
    )


@dataclass(frozen=True, slots=True)
class GoalSpec:
    """Normalized understanding of what the caller wants."""

    objective: str
    constraints: tuple[str, ...] = ()
    success_criteria: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()
    clarifications: tuple[str, ...] = ()
    context: dict[str, Any] = field(default_factory=dict)
    decomposition_depth: int = 0
    assessment: GoalAssessment | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.objective, str) or not self.objective.strip():
            raise ValidationError("goal objective must be a non-empty string")
        if len(self.objective) > MAX_TEXT:
            raise ValidationError(f"goal objective exceeds {MAX_TEXT} characters")
        for name in ("constraints", "success_criteria", "assumptions", "clarifications"):
            values = getattr(self, name)
            if not isinstance(values, tuple) or len(values) > MAX_CRITERIA:
                raise ValidationError(f"goal {name} must be a tuple of at most {MAX_CRITERIA}")
            for value in values:
                if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT:
                    raise ValidationError(f"goal {name} entries must be non-empty bounded strings")
        if (
            isinstance(self.decomposition_depth, bool)
            or not isinstance(self.decomposition_depth, int)
            or not (0 <= self.decomposition_depth <= 8)
        ):
            raise ValidationError("goal decomposition_depth must be in [0, 8]")
        object.__setattr__(self, "context", dict(self.context))
        if self.assessment is None:
            object.__setattr__(self, "assessment", assess_goal(self.objective))
        elif not isinstance(self.assessment, GoalAssessment):
            raise ValidationError("goal assessment must be a GoalAssessment")

    @property
    def needs_clarification(self) -> bool:
        return bool(self.clarifications)

    def to_dict(self) -> dict[str, Any]:
        return {
            "objective": self.objective,
            "constraints": list(self.constraints),
            "success_criteria": list(self.success_criteria),
            "assumptions": list(self.assumptions),
            "clarifications": list(self.clarifications),
            "context": dict(self.context),
            "decomposition_depth": self.decomposition_depth,
            "assessment": self.assessment.to_dict() if self.assessment is not None else None,
            "needs_clarification": self.needs_clarification,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> GoalSpec:
        if not isinstance(raw, dict):
            raise ValidationError("goal_spec must be an object", details={"field": "goal_spec"})
        objective = raw.get("objective") or raw.get("goal") or ""
        if not isinstance(objective, str):
            raise ValidationError("goal_spec.objective must be a string")
        context = raw.get("context")
        if context is None:
            context = {}
        if not isinstance(context, dict):
            raise ValidationError("goal_spec.context must be an object")
        depth = raw.get("decomposition_depth") or 0
        if isinstance(depth, bool) or not isinstance(depth, int):
            raise ValidationError("goal_spec.decomposition_depth must be an integer")
        return cls(
            objective=objective,
            constraints=_string_tuple(raw.get("constraints"), field="constraints"),
            success_criteria=_string_tuple(raw.get("success_criteria"), field="success_criteria"),
            assumptions=_string_tuple(raw.get("assumptions"), field="assumptions"),
            clarifications=_string_tuple(raw.get("clarifications"), field="clarifications"),
            context=dict(context),
            decomposition_depth=depth,
        )


def _string_tuple(raw: Any, *, field: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list | tuple) or len(raw) > MAX_CRITERIA:
        raise ValidationError(f"goal_spec.{field} must be an array of at most {MAX_CRITERIA}")
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip() or len(item) > MAX_TEXT:
            raise ValidationError(f"goal_spec.{field} entries must be non-empty bounded strings")
        result.append(item.strip())
    return tuple(result)


def understand_goal(
    goal: str,
    *,
    goal_spec: dict[str, Any] | None = None,
    explicit_steps: bool = False,
) -> GoalSpec:
    """Build a GoalSpec, asking for clarification only when it is useful.

    Explicit steps are an authoritative decomposition, so a short goal is not
    rejected.  Free-text goals need an actionable objective; placeholders such
    as ``"?"`` or ``"do something"`` produce a clarification question instead
    of an executable plan.
    """
    if not isinstance(goal, str) or not goal.strip():
        raise ValidationError("goal must be a non-empty string", details={"field": "goal"})
    text = goal.strip()
    if goal_spec is not None:
        supplied = GoalSpec.from_dict({"objective": text, **goal_spec})
        return supplied
    constraints = tuple(
        match.group(1).strip() for match in _CONSTRAINT_RE.finditer(text) if match.group(1).strip()
    )
    criteria = tuple(
        match.group(1).strip() for match in _CRITERION_RE.finditer(text) if match.group(1).strip()
    )
    clarifications: list[str] = []
    if not explicit_steps:
        lowered = text.lower()
        if len(text) < 3 or lowered in {"?", "help", "do something", "do it", "something"}:
            clarifications.append("What concrete outcome should the plan produce?")
        if _ACTION_VERB_RE.search(text) is None and len(text.split()) < 4:
            clarifications.append("Which action should the plan perform, and on what input?")
    return GoalSpec(
        objective=text,
        constraints=constraints[:MAX_CONSTRAINTS],
        success_criteria=criteria[:MAX_CRITERIA],
        clarifications=tuple(clarifications),
        assumptions=("steps are executed through the canonical governed runtime",),
    )


__all__ = [
    "MAX_CONSTRAINTS",
    "MAX_CRITERIA",
    "GoalAssessment",
    "GoalSpec",
    "assess_goal",
    "understand_goal",
]
