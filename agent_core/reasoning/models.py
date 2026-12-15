"""Typed, provider-independent contracts for planning and evaluation."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType

from agent_core.errors import ValidationError
from agent_core.reasoning._validators import validate_identifier, validate_input, validate_timeout


class GoalStatus(str, Enum):
    ACTIVE = "active"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class TaskRunStatus(str, Enum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"


class ExecutionStatus(str, Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


def _tuple_of_strings(
    value: object, *, field_name: str, max_items: int = 10_000
) -> tuple[str, ...]:
    if not isinstance(value, tuple | list):
        raise ValidationError(f"{field_name} must be a sequence of strings")
    if len(value) > max_items:
        raise ValidationError(f"{field_name} has too many entries")
    result = tuple(value)
    for item in result:
        validate_input(item, field=field_name, max_len=4096)
        if not item.strip():
            raise ValidationError(f"{field_name} entries must not be empty")
    return result


def _freeze_string_mapping(
    value: Mapping[str, str], *, field_name: str, max_value: int = 100_000
) -> Mapping[str, str]:
    if not isinstance(value, Mapping):
        raise ValidationError(f"{field_name} must be a mapping")
    copied = {}
    for key, item in value.items():
        validate_identifier(key, field=f"{field_name} key")
        validate_input(item, field=f"{field_name}[{key}]", max_len=max_value)
        copied[key] = item
    return MappingProxyType(copied)


@dataclass(frozen=True)
class EvaluationCriteria:
    """Explicit text-output acceptance rules.

    Every ``required_term`` must occur, each ``any_of`` group must contain
    at least one occurrence, no ``forbidden_term`` may occur, and the output
    must meet ``min_chars``. Matching is case-insensitive substring matching.
    """

    required_terms: tuple[str, ...] = ()
    any_of: tuple[tuple[str, ...], ...] = ()
    forbidden_terms: tuple[str, ...] = ()
    min_chars: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "required_terms",
            _tuple_of_strings(self.required_terms, field_name="required_terms"),
        )
        object.__setattr__(
            self,
            "forbidden_terms",
            _tuple_of_strings(self.forbidden_terms, field_name="forbidden_terms"),
        )
        if not isinstance(self.any_of, tuple | list) or len(self.any_of) > 1000:
            raise ValidationError("any_of must be a sequence of at most 1000 groups")
        groups = []
        for index, group in enumerate(self.any_of):
            values = _tuple_of_strings(group, field_name=f"any_of[{index}]", max_items=100)
            if not values:
                raise ValidationError("any_of groups must not be empty")
            groups.append(values)
        object.__setattr__(self, "any_of", tuple(groups))
        criterion_count = (
            len(self.required_terms)
            + len(self.forbidden_terms)
            + sum(len(group) for group in groups)
        )
        if criterion_count + 1 > 10_000:
            raise ValidationError("evaluation criteria exceed the 10000-check safety limit")
        if (
            isinstance(self.min_chars, bool)
            or not isinstance(self.min_chars, int)
            or not (0 <= self.min_chars <= 100_000)
        ):
            raise ValidationError("min_chars must be an integer in [0, 100000]")


@dataclass(frozen=True)
class Goal:
    id: str
    description: str
    priority: int = 50
    parent_id: str | None = None
    criteria: EvaluationCriteria = field(default_factory=EvaluationCriteria)
    created_at: float = field(default_factory=time.time)
    deadline_at: float | None = None
    status: GoalStatus = GoalStatus.ACTIVE
    result: str | None = None
    error: str | None = None
    completed_at: float | None = None
    owner_agent_id: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.id, field="goal_id")
        validate_input(self.description, field="goal description", max_len=100_000)
        if not self.description.strip():
            raise ValidationError("goal description must not be empty")
        if (
            isinstance(self.priority, bool)
            or not isinstance(self.priority, int)
            or not (1 <= self.priority <= 100)
        ):
            raise ValidationError("goal priority must be an integer in [1, 100]")
        if self.parent_id is not None:
            validate_identifier(self.parent_id, field="parent_id")
        if not isinstance(self.criteria, EvaluationCriteria):
            raise ValidationError("criteria must be EvaluationCriteria")
        if not isinstance(self.status, GoalStatus):
            raise ValidationError("status must be a GoalStatus")
        for name, value in (
            ("created_at", self.created_at),
            ("deadline_at", self.deadline_at),
            ("completed_at", self.completed_at),
        ):
            if value is None:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, float | int)
                or not math.isfinite(float(value))
            ):
                raise ValidationError(f"{name} must be a finite timestamp")
        if self.result is not None:
            validate_input(self.result, field="goal result", max_len=100_000)
        if self.error is not None:
            validate_input(self.error, field="goal error", max_len=4096)


@dataclass(frozen=True)
class TaskSpec:
    """A pure task description; execution is supplied by a TaskHandler."""

    id: str
    description: str
    action: str = "complete"
    dependencies: tuple[str, ...] = ()
    prerequisites: tuple[str, ...] = ()
    resources: Mapping[str, int] = field(default_factory=dict)
    estimated_seconds: float = 1.0
    priority: int = 50
    strategy_id: str = ""

    def __post_init__(self) -> None:
        validate_identifier(self.id, field="task_spec_id")
        validate_input(self.description, field="task description", max_len=100_000)
        if not self.description.strip():
            raise ValidationError("task description must not be empty")
        validate_identifier(self.action, field="task action")
        dependencies = _tuple_of_strings(
            self.dependencies, field_name="dependencies", max_items=10_000
        )
        for dependency in dependencies:
            validate_identifier(dependency, field="dependency id")
        if self.id in dependencies:
            raise ValidationError("task must not depend on itself")
        if len(set(dependencies)) != len(dependencies):
            raise ValidationError("task dependencies must be unique")
        object.__setattr__(self, "dependencies", dependencies)
        prerequisites = _tuple_of_strings(
            self.prerequisites, field_name="prerequisites", max_items=1000
        )
        for prerequisite in prerequisites:
            validate_identifier(prerequisite, field="prerequisite")
        if len(set(prerequisites)) != len(prerequisites):
            raise ValidationError("task prerequisites must be unique")
        object.__setattr__(self, "prerequisites", prerequisites)
        if not isinstance(self.resources, Mapping):
            raise ValidationError("resources must be a mapping")
        if len(self.resources) > 1000:
            raise ValidationError("task resources exceed the 1000-name safety limit")
        resources = {}
        for name, amount in self.resources.items():
            validate_identifier(name, field="resource name")
            if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
                raise ValidationError("resource requirements must be non-negative integers")
            if amount:
                resources[name] = amount
        object.__setattr__(self, "resources", MappingProxyType(resources))
        object.__setattr__(
            self,
            "estimated_seconds",
            validate_timeout(self.estimated_seconds, field="estimated_seconds"),
        )
        if (
            isinstance(self.priority, bool)
            or not isinstance(self.priority, int)
            or not (1 <= self.priority <= 100)
        ):
            raise ValidationError("task priority must be an integer in [1, 100]")
        if self.strategy_id:
            validate_identifier(self.strategy_id, field="strategy_id")


@dataclass(frozen=True)
class PlanProposal:
    strategy_id: str
    tasks: tuple[TaskSpec, ...]
    rationale: str

    def __post_init__(self) -> None:
        validate_identifier(self.strategy_id, field="strategy_id")
        if not isinstance(self.tasks, tuple | list) or len(self.tasks) > 10_000:
            raise ValidationError(
                "proposal tasks must be a sequence of at most 10000 TaskSpec values"
            )
        object.__setattr__(self, "tasks", tuple(self.tasks))
        if any(not isinstance(task, TaskSpec) for task in self.tasks):
            raise ValidationError("proposal tasks must be TaskSpec instances")
        validate_input(self.rationale, field="proposal rationale", max_len=4096)


@dataclass(frozen=True)
class PlanningContext:
    """Snapshot of prerequisites, resource capacity, and deadline constraints."""

    available_prerequisites: frozenset[str] = frozenset()
    resource_capacities: Mapping[str, int] = field(default_factory=dict)
    max_parallel_tasks: int = 4
    deadline_at: float | None = None
    now: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        if isinstance(self.available_prerequisites, str | bytes):
            raise ValidationError("available_prerequisites must be an iterable of identifiers")
        try:
            available = frozenset(self.available_prerequisites)
        except TypeError as exc:
            raise ValidationError("available_prerequisites must be iterable") from exc
        if len(available) > 10_000:
            raise ValidationError("available_prerequisites exceeds the 10000-item safety limit")
        for item in available:
            validate_identifier(item, field="available prerequisite")
        object.__setattr__(self, "available_prerequisites", available)
        if not isinstance(self.resource_capacities, Mapping):
            raise ValidationError("resource_capacities must be a mapping")
        if len(self.resource_capacities) > 1000:
            raise ValidationError("resource_capacities exceeds the 1000-name safety limit")
        capacities = {}
        for name, amount in self.resource_capacities.items():
            validate_identifier(name, field="resource name")
            if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
                raise ValidationError("resource capacities must be non-negative integers")
            capacities[name] = amount
        object.__setattr__(self, "resource_capacities", MappingProxyType(capacities))
        if (
            isinstance(self.max_parallel_tasks, bool)
            or not isinstance(self.max_parallel_tasks, int)
            or not (1 <= self.max_parallel_tasks <= 32)
        ):
            raise ValidationError("max_parallel_tasks must be an integer in [1, 32]")
        for name, value in (("deadline_at", self.deadline_at), ("now", self.now)):
            if value is None:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not math.isfinite(float(value))
            ):
                raise ValidationError(f"{name} must be a finite timestamp")

    @property
    def constraint_signature(self) -> tuple:
        return (
            tuple(sorted(self.available_prerequisites)),
            tuple(sorted(self.resource_capacities.items())),
            self.max_parallel_tasks,
            self.deadline_at,
        )


@dataclass(frozen=True)
class TaskOutcome:
    task: TaskSpec
    status: TaskRunStatus
    result: str | None = None
    error: str | None = None
    attempts: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.task, TaskSpec) or not isinstance(self.status, TaskRunStatus):
            raise ValidationError("TaskOutcome requires a TaskSpec and TaskRunStatus")
        if self.result is not None:
            validate_input(self.result, field="task result", max_len=100_000)
        if self.error is not None:
            validate_input(self.error, field="task error", max_len=4096)
        if (
            isinstance(self.attempts, bool)
            or not isinstance(self.attempts, int)
            or self.attempts < 0
        ):
            raise ValidationError("attempts must be a non-negative integer")


@dataclass(frozen=True)
class EvaluationResult:
    passed: bool
    satisfied: tuple[str, ...]
    missing: tuple[str, ...]
    forbidden_matches: tuple[str, ...]
    output_length: int
    confidence: float

    def __post_init__(self) -> None:
        if not isinstance(self.passed, bool):
            raise ValidationError("passed must be a boolean")
        for name in ("satisfied", "missing", "forbidden_matches"):
            values = getattr(self, name)
            if not isinstance(values, tuple | list) or len(values) > 10_000:
                raise ValidationError(f"{name} must be a sequence of at most 10000 strings")
            normalized = tuple(values)
            for item in normalized:
                validate_input(item, field=name, max_len=4096)
            object.__setattr__(self, name, normalized)
        if (
            isinstance(self.output_length, bool)
            or not isinstance(self.output_length, int)
            or self.output_length < 0
        ):
            raise ValidationError("output_length must be a non-negative integer")
        if (
            isinstance(self.confidence, bool)
            or not isinstance(self.confidence, int | float)
            or not math.isfinite(float(self.confidence))
            or not (0 <= self.confidence <= 1)
        ):
            raise ValidationError("confidence must be in [0, 1]")

    @property
    def additional_work_justified(self) -> bool:
        return not self.passed and bool(self.missing or self.forbidden_matches)


@dataclass(frozen=True)
class DecisionRecord:
    id: str
    goal_id: str
    decision_type: str
    chosen_option: str
    rationale: str
    confidence: float
    constraints: Mapping[str, str] = field(default_factory=dict)
    considered_options: tuple[str, ...] = ()
    timestamp: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        validate_identifier(self.id, field="decision_id")
        validate_identifier(self.goal_id, field="goal_id")
        validate_identifier(self.decision_type, field="decision_type")
        validate_identifier(self.chosen_option, field="chosen_option")
        validate_input(self.rationale, field="decision rationale", max_len=4096)
        if (
            not isinstance(self.confidence, int | float)
            or isinstance(self.confidence, bool)
            or not math.isfinite(float(self.confidence))
            or not (0 <= self.confidence <= 1)
        ):
            raise ValidationError("decision confidence must be in [0, 1]")
        if not isinstance(self.constraints, Mapping):
            raise ValidationError("decision constraints must be a mapping")
        if len(self.constraints) > 1000:
            raise ValidationError("decision constraints exceed the 1000-entry safety limit")
        frozen_constraints = {}
        for key, value in self.constraints.items():
            validate_identifier(key, field="constraint name")
            validate_input(value, field="constraint value", max_len=1024)
            frozen_constraints[key] = value
        object.__setattr__(self, "constraints", MappingProxyType(frozen_constraints))
        object.__setattr__(
            self,
            "considered_options",
            _tuple_of_strings(
                self.considered_options, field_name="considered_options", max_items=1000
            ),
        )
        if (
            isinstance(self.timestamp, bool)
            or not isinstance(self.timestamp, int | float)
            or not math.isfinite(float(self.timestamp))
        ):
            raise ValidationError("timestamp must be finite")


@dataclass(frozen=True)
class PlanValidation:
    valid: bool
    issues: tuple[str, ...] = ()
    missing_prerequisites: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    cycles: tuple[str, ...] = ()
    batches: tuple[tuple[str, ...], ...] = ()
    estimated_seconds: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.valid, bool):
            raise ValidationError("valid must be a boolean")
        object.__setattr__(
            self, "issues", _tuple_of_strings(self.issues, field_name="issues", max_items=10_000)
        )
        object.__setattr__(
            self, "cycles", _tuple_of_strings(self.cycles, field_name="cycles", max_items=10_000)
        )
        if not isinstance(self.batches, tuple | list):
            raise ValidationError("batches must be a sequence")
        normalized_batches = []
        for batch in self.batches:
            if not isinstance(batch, tuple | list):
                raise ValidationError("each batch must be a sequence of task IDs")
            normalized_batches.append(
                _tuple_of_strings(batch, field_name="batch", max_items=10_000)
            )
        object.__setattr__(self, "batches", tuple(normalized_batches))
        if not isinstance(self.missing_prerequisites, Mapping):
            raise ValidationError("missing_prerequisites must be a mapping")
        frozen_missing = {}
        for key, value in self.missing_prerequisites.items():
            validate_identifier(key, field="task id")
            frozen_missing[key] = _tuple_of_strings(
                value, field_name="missing prerequisites", max_items=1000
            )
        object.__setattr__(self, "missing_prerequisites", MappingProxyType(frozen_missing))
        if (
            isinstance(self.estimated_seconds, bool)
            or not isinstance(self.estimated_seconds, int | float)
            or not math.isfinite(float(self.estimated_seconds))
            or self.estimated_seconds < 0
        ):
            raise ValidationError("estimated_seconds must be finite and non-negative")
        object.__setattr__(self, "estimated_seconds", float(self.estimated_seconds))


@dataclass(frozen=True)
class Plan:
    id: str
    goal_id: str
    strategy_id: str
    revision: int
    tasks: tuple[TaskSpec, ...]
    batches: tuple[tuple[str, ...], ...]
    estimated_seconds: float
    max_parallel_tasks: int = 4
    resource_capacities: Mapping[str, int] = field(default_factory=dict)
    deadline_at: float | None = None
    completed_results: Mapping[str, str] = field(default_factory=dict)
    excluded_strategies: frozenset[str] = frozenset()
    evidence: tuple[str, ...] = ()
    constraint_signature: tuple = ()
    parent_plan_id: str | None = None
    rationale: str = ""
    decision: DecisionRecord | None = None
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        validate_identifier(self.id, field="plan_id")
        validate_identifier(self.goal_id, field="goal_id")
        validate_identifier(self.strategy_id, field="strategy_id")
        if (
            isinstance(self.revision, bool)
            or not isinstance(self.revision, int)
            or self.revision < 0
        ):
            raise ValidationError("revision must be a non-negative integer")
        if not isinstance(self.tasks, tuple | list) or len(self.tasks) > 10_000:
            raise ValidationError("plan tasks must be a sequence of at most 10000 TaskSpec values")
        object.__setattr__(self, "tasks", tuple(self.tasks))
        if any(not isinstance(task, TaskSpec) for task in self.tasks):
            raise ValidationError("plan tasks must be TaskSpec instances")
        task_ids = [task.id for task in self.tasks]
        if len(task_ids) != len(set(task_ids)):
            raise ValidationError("plan task IDs must be unique")
        if not isinstance(self.batches, tuple | list):
            raise ValidationError("batches must be a sequence")
        normalized_batches = []
        for batch in self.batches:
            if not isinstance(batch, tuple | list):
                raise ValidationError("each batch must be a sequence of task IDs")
            normalized_batches.append(
                _tuple_of_strings(batch, field_name="batch", max_items=10_000)
            )
        object.__setattr__(self, "batches", tuple(normalized_batches))
        if (
            isinstance(self.max_parallel_tasks, bool)
            or not isinstance(self.max_parallel_tasks, int)
            or not (1 <= self.max_parallel_tasks <= 32)
        ):
            raise ValidationError("max_parallel_tasks must be an integer in [1, 32]")
        if (
            not isinstance(self.resource_capacities, Mapping)
            or len(self.resource_capacities) > 1000
        ):
            raise ValidationError("resource_capacities must be a mapping of at most 1000 names")
        capacities = {}
        for name, amount in self.resource_capacities.items():
            validate_identifier(name, field="resource name")
            if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
                raise ValidationError("resource capacities must be non-negative integers")
            capacities[name] = amount
        object.__setattr__(self, "resource_capacities", MappingProxyType(capacities))
        if self.deadline_at is not None and (
            isinstance(self.deadline_at, bool)
            or not isinstance(self.deadline_at, int | float)
            or not math.isfinite(float(self.deadline_at))
        ):
            raise ValidationError("deadline_at must be a finite timestamp")
        object.__setattr__(
            self,
            "completed_results",
            _freeze_string_mapping(self.completed_results, field_name="completed_results"),
        )
        if isinstance(self.excluded_strategies, str | bytes):
            raise ValidationError("excluded_strategies must be an iterable of strategy IDs")
        try:
            excluded = frozenset(self.excluded_strategies)
        except TypeError as exc:
            raise ValidationError(
                "excluded_strategies must be an iterable of strategy IDs"
            ) from exc
        for strategy in excluded:
            validate_identifier(strategy, field="excluded strategy")
        object.__setattr__(self, "excluded_strategies", excluded)
        object.__setattr__(
            self,
            "evidence",
            _tuple_of_strings(self.evidence, field_name="evidence", max_items=1000),
        )
        validate_input(self.rationale, field="plan rationale", max_len=4096)
        object.__setattr__(
            self,
            "estimated_seconds",
            validate_timeout(self.estimated_seconds, field="estimated_seconds", maximum=600_000),
        )
        if self.parent_plan_id is not None:
            validate_identifier(self.parent_plan_id, field="parent_plan_id")
        if self.decision is not None and not isinstance(self.decision, DecisionRecord):
            raise ValidationError("decision must be a DecisionRecord")
        if (
            isinstance(self.created_at, bool)
            or not isinstance(self.created_at, int | float)
            or not math.isfinite(float(self.created_at))
        ):
            raise ValidationError("created_at must be a finite timestamp")
