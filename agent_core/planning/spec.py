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

import math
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
RESOURCE_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_STEP_KEYS = frozenset(
    {
        "id",
        "tool",
        "arguments",
        "depends_on",
        "expect",
        "priority",
        "estimated_seconds",
        "resources",
        "capability",
        "agent_id",
        "idempotent",
    }
)
_STRATEGIES = frozenset({"auto", "deterministic", "model"})
EXECUTION_MODES = frozenset({"sequential", "dag", "mission"})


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
#: Execution modes that run through the DAG executor and may delegate steps. ``mission`` runs
#: the whole plan as one durable mission (see ``mission_bridge``).
DAG_EXECUTION_MODES: frozenset[str] = frozenset({"dag", "mission"})


@dataclass(frozen=True, slots=True)
class PlanStep:
    """One verified step of a plan; compiles 1:1 to a canonical task step."""

    id: str
    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    expect: tuple[dict[str, Any], ...] = ()
    #: Scheduling hints (used by DAG analysis/execution; ignored by the
    #: canonical sequential task contract).
    priority: int = 50
    estimated_seconds: float = 1.0
    resources: dict[str, int] = field(default_factory=dict)
    #: Optional multi-agent delegation: required capability and/or a specific
    #: worker agent.  The tool/args remain the contract the worker must be
    #: granted and approved for.
    capability: str | None = None
    agent_id: str | None = None
    #: Whether a delegated revision may repeat this step safely.  Defaults to false;
    #: canonical task-id deduplication does not make a new revision side-effect free.
    idempotent: bool = False

    def to_task_dict(self, *, include_dependencies: bool = True) -> dict[str, Any]:
        """Compile to the canonical task step contract.

        Scheduling/delegation metadata belongs to the plan layer and is not
        accepted by the task parser.  A DAG scheduler also materializes one
        step per task, so dependency ids are omitted there.
        """
        payload: dict[str, Any] = {
            "id": self.id,
            "tool": self.tool,
            "arguments": self.arguments,
        }
        if include_dependencies:
            payload["depends_on"] = list(self.depends_on)
        if self.expect:
            payload["expect"] = [dict(condition) for condition in self.expect]
        return payload

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "tool": self.tool,
            "arguments": self.arguments,
            "depends_on": list(self.depends_on),
            "expect": [dict(condition) for condition in self.expect],
        }
        if self.priority != 50:
            payload["priority"] = self.priority
        if self.estimated_seconds != 1.0:
            payload["estimated_seconds"] = self.estimated_seconds
        if self.resources:
            payload["resources"] = dict(self.resources)
        if self.capability is not None:
            payload["capability"] = self.capability
        if self.agent_id is not None:
            payload["agent_id"] = self.agent_id
        if self.idempotent:
            payload["idempotent"] = True
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PlanStep:
        return cls(
            id=str(raw["id"]),
            tool=str(raw["tool"]),
            arguments=dict(raw.get("arguments") or {}),
            depends_on=tuple(str(item) for item in raw.get("depends_on") or ()),
            expect=tuple(dict(item) for item in raw.get("expect") or ()),
            priority=int(raw.get("priority", 50)),
            estimated_seconds=float(raw.get("estimated_seconds", 1.0)),
            resources={str(k): int(v) for k, v in dict(raw.get("resources") or {}).items()},
            capability=raw.get("capability"),
            agent_id=raw.get("agent_id"),
            idempotent=bool(raw.get("idempotent", False)),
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
    execution_mode: str = "sequential"
    max_concurrent: int = 1
    replanning_count: int = 0
    evaluation: dict[str, Any] | None = None
    budget: dict[str, Any] = field(default_factory=dict)
    deadline_at: datetime | None = None
    goal_spec: dict[str, Any] = field(default_factory=dict)
    auto_replan: bool = False
    #: Whether this plan's creator authorized cross-agent delegation.  It is
    #: persisted with the plan so automatic replanning cannot broaden the
    #: original authority boundary.
    delegation_allowed: bool = True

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
            "execution_mode": self.execution_mode,
            "max_concurrent": self.max_concurrent,
            "replanning_count": self.replanning_count,
            "evaluation": self.evaluation,
            "budget": self.budget,
            "deadline_at": format_iso(self.deadline_at) if self.deadline_at else None,
            "goal_spec": self.goal_spec,
            "auto_replan": self.auto_replan,
            "delegation_allowed": self.delegation_allowed,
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
        raw_delegation = raw.get("delegation_allowed", True)
        raw_auto_replan = raw.get("auto_replan", False)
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
            execution_mode=str(raw.get("execution_mode") or "sequential"),
            max_concurrent=int(raw.get("max_concurrent") or 1),
            replanning_count=int(raw.get("replanning_count") or 0),
            evaluation=raw.get("evaluation") if isinstance(raw.get("evaluation"), dict) else None,
            budget=dict(raw.get("budget") or {}),
            deadline_at=(parse_iso(str(raw["deadline_at"])) if raw.get("deadline_at") else None),
            goal_spec=dict(raw.get("goal_spec") or {}),
            auto_replan=(raw_auto_replan if isinstance(raw_auto_replan, bool) else False),
            delegation_allowed=(raw_delegation if isinstance(raw_delegation, bool) else False),
        )

    with_updates = replace


class StepRunStatus(StrEnum):
    """Durable state of one step inside one plan revision."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    WAITING_APPROVAL = "waiting_approval"
    RETRY_SCHEDULED = "retry_scheduled"
    BLOCKED = "blocked"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


TERMINAL_STEP_RUN_STATUSES: frozenset[StepRunStatus] = frozenset(
    {
        StepRunStatus.SUCCEEDED,
        StepRunStatus.FAILED,
        StepRunStatus.BLOCKED,
        StepRunStatus.SKIPPED,
        StepRunStatus.CANCELLED,
    }
)


@dataclass(frozen=True, slots=True)
class PlanStepRun:
    """Persisted execution of a plan step in one revision (migration v9)."""

    plan_id: str
    revision: int
    step_id: str
    status: StepRunStatus
    updated_at: datetime
    task_id: str | None = None
    agent_id: str | None = None
    approval_id: str | None = None
    output: Any = None
    error: dict[str, Any] | None = None
    attempts: int = 0
    started_at: datetime | None = None
    ended_at: datetime | None = None
    preserved: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "revision": self.revision,
            "step_id": self.step_id,
            "status": self.status.value,
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "approval_id": self.approval_id,
            "output": self.output,
            "error": self.error,
            "attempts": self.attempts,
            "started_at": format_iso(self.started_at) if self.started_at else None,
            "ended_at": format_iso(self.ended_at) if self.ended_at else None,
            "updated_at": format_iso(self.updated_at),
            "preserved": self.preserved,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PlanStepRun:
        return cls(
            plan_id=str(raw["plan_id"]),
            revision=int(raw["revision"]),
            step_id=str(raw["step_id"]),
            status=StepRunStatus(str(raw["status"])),
            updated_at=parse_iso(str(raw["updated_at"])),
            task_id=raw.get("task_id"),
            agent_id=raw.get("agent_id"),
            approval_id=raw.get("approval_id"),
            output=raw.get("output"),
            error=raw.get("error") if isinstance(raw.get("error"), dict) else None,
            attempts=int(raw.get("attempts") or 0),
            started_at=parse_iso(str(raw["started_at"])) if raw.get("started_at") else None,
            ended_at=parse_iso(str(raw["ended_at"])) if raw.get("ended_at") else None,
            preserved=bool(raw.get("preserved", False)),
        )


def _parse_priority(raw: Any, *, path: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not (1 <= raw <= 100):
        raise ValidationError(f"{path} must be an integer in [1, 100]", details={"path": path})
    return raw


def _parse_estimated_seconds(raw: Any, *, path: str) -> float:
    if (
        isinstance(raw, bool)
        or not isinstance(raw, int | float)
        or not math.isfinite(float(raw))
        or not (0 < float(raw) <= 86_400)
    ):
        raise ValidationError(f"{path} must be a number in (0, 86400]", details={"path": path})
    return float(raw)


def _parse_resources(raw: Any, *, path: str) -> dict[str, int]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > 32:
        raise ValidationError(
            f"{path} must be an object with at most 32 entries", details={"path": path}
        )
    resources: dict[str, int] = {}
    for name, amount in raw.items():
        if not isinstance(name, str) or not RESOURCE_NAME_RE.match(name):
            # The graph adapter maps resources to reasoning TaskSpec, whose
            # identifier contract is the same; reject mismatches at parse
            # time rather than failing only when execution builds the graph.
            raise ValidationError(f"{path} has an invalid resource name", details={"path": path})
        if (
            isinstance(amount, bool)
            or not isinstance(amount, int)
            or not (0 <= amount <= 1_000_000)
        ):
            raise ValidationError(
                f"{path}.{name} must be a non-negative integer",
                details={"path": f"{path}.{name}"},
            )
        if amount:
            resources[name] = amount
    return resources


def _parse_optional_identifier(raw: Any, *, path: str, max_length: int) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip() or len(raw) > max_length:
        raise ValidationError(
            f"{path} must be a non-empty string of at most {max_length} characters",
            details={"path": path},
        )
    return raw.strip()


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
        priority = _parse_priority(item.get("priority", 50), path=f"{path}.priority")
        estimated_seconds = _parse_estimated_seconds(
            item.get("estimated_seconds", 1.0), path=f"{path}.estimated_seconds"
        )
        resources = _parse_resources(item.get("resources", {}), path=f"{path}.resources")
        capability = _parse_optional_identifier(
            item.get("capability"), path=f"{path}.capability", max_length=128
        )
        delegated_agent = _parse_optional_identifier(
            item.get("agent_id"), path=f"{path}.agent_id", max_length=128
        )
        idempotent = item.get("idempotent", False)
        if not isinstance(idempotent, bool):
            raise ValidationError(
                f"{path}.idempotent must be a boolean", details={"path": f"{path}.idempotent"}
            )
        seen.add(step_id)
        steps.append(
            PlanStep(
                id=step_id,
                tool=tool,
                arguments=dict(arguments),
                depends_on=tuple(raw_depends),
                expect=expect,
                priority=priority,
                estimated_seconds=estimated_seconds,
                resources=resources,
                capability=capability,
                agent_id=delegated_agent,
                idempotent=idempotent,
            )
        )
    return tuple(steps)


__all__ = [
    "ACTIVE_PLAN_STATUSES",
    "EXECUTION_MODES",
    "MAX_FEEDBACK_LENGTH",
    "MAX_GOAL_LENGTH",
    "MAX_PLAN_REVISIONS",
    "MAX_PLAN_STEPS",
    "MAX_REPAIR_ATTEMPTS",
    "STEP_ID_RE",
    "TERMINAL_PLAN_STATUSES",
    "TERMINAL_STEP_RUN_STATUSES",
    "VALID_STRATEGIES",
    "PlanRecord",
    "PlanRevisionSummary",
    "PlanStatus",
    "PlanStep",
    "PlanStepRun",
    "StepRunStatus",
    "VerificationIssue",
    "VerificationReport",
    "parse_plan_steps",
]
