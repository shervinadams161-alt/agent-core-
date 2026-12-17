"""Contracts of the multi-step planning engine.

A *plan* is a bounded, persisted, dependency-ordered list of tool steps that
has been checked by the deterministic verifier (:mod:`agent_core.planning.verifier`)
before it may run.  Plans are revisions of one plan identity: the initial
plan is revision 1 and a bounded number of revisions
(``MAX_PLAN_REVISIONS``) may replace the step list entirely — for example
after a failed execution or with operator feedback.

The step contract mirrors the canonical task step contract
(:mod:`agent_core.tasks.plan`) so a verified plan compiles to a task input
without translation: ``id``, ``tool``, ``arguments``, optional
``depends_on`` (other step ids) and optional ``expect`` (deterministic
post-condition gates, :mod:`agent_core.tasks.step_gates`).  ``$from``
argument references follow the same rules: a reference may only target a
step declared in ``depends_on``.

Everything here is plain data with ``to_dict`` / ``from_dict`` round-trips so
a plan record can be stored as a JSON document (migration v8, ``plans``) and
returned over the API unchanged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import Any

from ..clock import format_iso, parse_iso
from ..errors import ValidationError
from ..tasks.plan import (
    MAX_DEPENDENCIES_PER_STEP,
    collect_references,
    validate_reference_shapes,
)
from ..tasks.step_gates import parse_expectations

#: Hard cap on the steps of one plan (the canonical task step contract is 20).
MAX_PLAN_STEPS = 20

#: How many times a plan may be revised after its initial revision.
MAX_PLAN_REVISIONS = 2

#: How many times a model-generated plan is repaired after a verification failure.
MAX_REPAIR_ATTEMPTS = 2

MAX_GOAL_LENGTH = 10_000
MAX_FEEDBACK_LENGTH = 10_000
MAX_TOOL_NAME_LENGTH = 128

STEP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_STEP_KEYS = frozenset({"id", "tool", "arguments", "depends_on", "expect"})
_STRATEGIES = frozenset({"auto", "deterministic", "model"})


class PlanStatus(StrEnum):
    """Lifecycle of a persisted plan."""

    READY = "ready"
    EXECUTING = "executing"
    WAITING_APPROVAL = "waiting_approval"
    RETRY_SCHEDULED = "retry_scheduled"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_PLAN_STATUSES: frozenset[PlanStatus] = frozenset(
    {PlanStatus.COMPLETED, PlanStatus.FAILED, PlanStatus.CANCELLED}
)
ACTIVE_PLAN_STATUSES: frozenset[PlanStatus] = frozenset(
    {PlanStatus.EXECUTING, PlanStatus.WAITING_APPROVAL, PlanStatus.RETRY_SCHEDULED}
)
VALID_STRATEGIES = _STRATEGIES


@dataclass(frozen=True, slots=True)
class PlanStep:
    """One verified step of a plan; compiles 1:1 to a canonical task step."""

    id: str
    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    expect: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "tool": self.tool,
            "arguments": self.arguments,
            "depends_on": list(self.depends_on),
            "expect": [dict(condition) for condition in self.expect],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PlanStep:
        return cls(
            id=str(raw["id"]),
            tool=str(raw["tool"]),
            arguments=dict(raw.get("arguments") or {}),
            depends_on=tuple(str(item) for item in raw.get("depends_on") or ()),
            expect=tuple(dict(item) for item in raw.get("expect") or ()),
        )


@dataclass(frozen=True, slots=True)
class VerificationIssue:
    """One deterministic verification failure with a stable machine code."""

    code: str
    message: str
    step_id: str | None = None
    path: str | None = None
    tool: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.step_id is not None:
            payload["step_id"] = self.step_id
        if self.path is not None:
            payload["path"] = self.path
        if self.tool is not None:
            payload["tool"] = self.tool
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> VerificationIssue:
        return cls(
            code=str(raw.get("code") or "verification_failed"),
            message=str(raw.get("message") or ""),
            step_id=raw.get("step_id"),
            path=raw.get("path"),
            tool=raw.get("tool"),
        )


@dataclass(frozen=True, slots=True)
class VerificationReport:
    """Outcome of the deterministic plan verifier."""

    ok: bool
    issues: tuple[VerificationIssue, ...] = ()
    normalized_order: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "issues": [issue.to_dict() for issue in self.issues],
            "normalized_order": self.normalized_order,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> VerificationReport:
        issues = tuple(
            VerificationIssue.from_dict(item)
            for item in raw.get("issues") or ()
            if isinstance(item, dict)
        )
        return cls(
            ok=bool(raw.get("ok")),
            issues=issues,
            normalized_order=bool(raw.get("normalized_order", False)),
        )


@dataclass(frozen=True, slots=True)
class PlanRevisionSummary:
    """History entry: how one revision was produced and how it ended."""

    revision: int
    strategy: str
    rationale: str
    step_count: int
    verified: bool
    created_at: datetime
    feedback: str | None = None
    provider: str | None = None
    model: str | None = None
    repair_attempts: int = 0
    task_id: str | None = None
    outcome: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "strategy": self.strategy,
            "rationale": self.rationale,
            "step_count": self.step_count,
            "verified": self.verified,
            "feedback": self.feedback,
            "provider": self.provider,
            "model": self.model,
            "repair_attempts": self.repair_attempts,
            "task_id": self.task_id,
            "outcome": self.outcome,
            "created_at": format_iso(self.created_at),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PlanRevisionSummary:
        return cls(
            revision=int(raw["revision"]),
            strategy=str(raw["strategy"]),
            rationale=str(raw.get("rationale") or ""),
            step_count=int(raw.get("step_count") or 0),
            verified=bool(raw.get("verified", True)),
            created_at=parse_iso(str(raw["created_at"])),
            feedback=raw.get("feedback"),
            provider=raw.get("provider"),
            model=raw.get("model"),
            repair_attempts=int(raw.get("repair_attempts") or 0),
            task_id=raw.get("task_id"),
            outcome=raw.get("outcome"),
        )


@dataclass(frozen=True, slots=True)
class PlanRecord:
    """A persisted plan: current revision, verification, history and execution state."""

    id: str
    goal: str
    status: PlanStatus
    revision: int
    strategy: str
    steps: tuple[PlanStep, ...]
    verification: VerificationReport
    history: tuple[PlanRevisionSummary, ...]
    created_at: datetime
    updated_at: datetime
    owner_agent_id: str | None = None
    agent_id: str | None = None
    session_id: str | None = None
    task_id: str | None = None
    pending_approval_id: str | None = None
    error: dict[str, Any] | None = None
    result: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "goal": self.goal,
            "status": self.status.value,
            "revision": self.revision,
            "strategy": self.strategy,
            "steps": [step.to_dict() for step in self.steps],
            "verification": self.verification.to_dict(),
            "history": [entry.to_dict() for entry in self.history],
            "owner_agent_id": self.owner_agent_id,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "pending_approval_id": self.pending_approval_id,
            "error": self.error,
            "result": self.result,
            "created_at": format_iso(self.created_at),
            "updated_at": format_iso(self.updated_at),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PlanRecord:
        steps = tuple(
            PlanStep.from_dict(item) for item in raw.get("steps") or () if isinstance(item, dict)
        )
        history = tuple(
            PlanRevisionSummary.from_dict(item)
            for item in raw.get("history") or ()
            if isinstance(item, dict)
        )
        verification = raw.get("verification")
        return cls(
            id=str(raw["id"]),
            goal=str(raw["goal"]),
            status=PlanStatus(str(raw["status"])),
            revision=int(raw["revision"]),
            strategy=str(raw["strategy"]),
            steps=steps,
            verification=(
                VerificationReport.from_dict(verification)
                if isinstance(verification, dict)
                else VerificationReport(ok=False)
            ),
            history=history,
            created_at=parse_iso(str(raw["created_at"])),
            updated_at=parse_iso(str(raw["updated_at"])),
            owner_agent_id=raw.get("owner_agent_id"),
            agent_id=raw.get("agent_id"),
            session_id=raw.get("session_id"),
            task_id=raw.get("task_id"),
            pending_approval_id=raw.get("pending_approval_id"),
            error=raw.get("error") if isinstance(raw.get("error"), dict) else None,
            result=raw.get("result") if isinstance(raw.get("result"), dict) else None,
        )

    with_updates = replace


def parse_plan_steps(raw: Any) -> tuple[PlanStep, ...]:
    """Parse and structurally validate a raw step array.

    Structural only: types, the allowed keys, id syntax/uniqueness, dependency
    list shape, ``$from`` reference shapes and declaration, and the ``expect``
    gate shape.  Graph validity (unknown dependencies, cycles), tool existence,
    grants, schemas and ordering are the verifier's job so they can be
    reported as structured issues and repaired.
    """
    if not isinstance(raw, list):
        raise ValidationError("steps must be an array of step objects", details={"field": "steps"})
    if not raw:
        raise ValidationError("steps must contain at least one step", details={"field": "steps"})
    if len(raw) > MAX_PLAN_STEPS:
        raise ValidationError(
            f"a plan supports at most {MAX_PLAN_STEPS} steps",
            details={"field": "steps", "max_steps": MAX_PLAN_STEPS},
        )
    seen: set[str] = set()
    steps: list[PlanStep] = []
    for index, item in enumerate(raw):
        path = f"$.steps[{index}]"
        if not isinstance(item, dict):
            raise ValidationError(f"{path} must be an object", details={"path": path})
        unknown = sorted(set(item) - _STEP_KEYS)
        if unknown:
            raise ValidationError(
                f"{path} has unknown keys: {unknown}", details={"path": path, "unknown": unknown}
            )
        tool = item.get("tool")
        if not isinstance(tool, str) or not tool.strip():
            raise ValidationError(
                f"{path}.tool must be a non-empty string", details={"path": f"{path}.tool"}
            )
        tool = tool.strip()
        if len(tool) > MAX_TOOL_NAME_LENGTH:
            raise ValidationError(
                f"{path}.tool supports at most {MAX_TOOL_NAME_LENGTH} characters",
                details={"path": f"{path}.tool"},
            )
        raw_id = item.get("id")
        step_id: str = f"step_{index + 1}" if raw_id is None else raw_id
        if not isinstance(step_id, str) or not STEP_ID_RE.match(step_id):
            raise ValidationError(
                f"{path}.id must match ^[A-Za-z0-9][A-Za-z0-9_.-]{{0,63}}$",
                details={"path": f"{path}.id"},
            )
        if step_id in seen:
            raise ValidationError(
                f"{path}.id duplicates an earlier step id: {step_id}",
                details={"path": f"{path}.id", "id": step_id},
            )
        arguments = item.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ValidationError(
                f"{path}.arguments must be an object", details={"path": f"{path}.arguments"}
            )
        raw_depends = item.get("depends_on", [])
        if raw_depends is None:
            raw_depends = []
        if not isinstance(raw_depends, list) or not all(isinstance(d, str) for d in raw_depends):
            raise ValidationError(
                f"{path}.depends_on must be an array of step ids",
                details={"path": f"{path}.depends_on"},
            )
        if len(set(raw_depends)) != len(raw_depends):
            raise ValidationError(
                f"{path}.depends_on contains duplicate ids",
                details={"path": f"{path}.depends_on"},
            )
        if len(raw_depends) > MAX_DEPENDENCIES_PER_STEP:
            raise ValidationError(
                f"{path}.depends_on supports at most {MAX_DEPENDENCIES_PER_STEP} ids",
                details={"path": f"{path}.depends_on"},
            )
        if step_id in raw_depends:
            raise ValidationError(
                f"{path} cannot depend on itself", details={"path": f"{path}.depends_on"}
            )
        validate_reference_shapes(arguments, path=f"{path}.arguments")
        undeclared = sorted(collect_references(arguments) - set(raw_depends))
        if undeclared:
            raise ValidationError(
                f"{path}.arguments reference step(s) not declared in depends_on: {undeclared}",
                details={"path": f"{path}.arguments", "undeclared": undeclared},
            )
        expect = parse_expectations(item.get("expect"))
        seen.add(step_id)
        steps.append(
            PlanStep(
                id=step_id,
                tool=tool,
                arguments=dict(arguments),
                depends_on=tuple(raw_depends),
                expect=expect,
            )
        )
    return tuple(steps)


__all__ = [
    "ACTIVE_PLAN_STATUSES",
    "MAX_FEEDBACK_LENGTH",
    "MAX_GOAL_LENGTH",
    "MAX_PLAN_REVISIONS",
    "MAX_PLAN_STEPS",
    "MAX_REPAIR_ATTEMPTS",
    "STEP_ID_RE",
    "TERMINAL_PLAN_STATUSES",
    "VALID_STRATEGIES",
    "PlanRecord",
    "PlanRevisionSummary",
    "PlanStatus",
    "PlanStep",
    "VerificationIssue",
    "VerificationReport",
    "parse_plan_steps",
]
