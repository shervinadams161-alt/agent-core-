"""Validated DAG analysis for multi-step plans.

The heavy lifting is delegated to the repository's existing, tested
:class:`agent_core.reasoning.graph.DependencyGraph` (cycle detection, missing
dependencies, priority-aware topological order, resource-aware batch
scheduling).  This module adapts :class:`PlanStep` to that graph and adds the
read-only analysis the planning API exposes: parallel groups, earliest-start
critical path, slack and failure propagation.

It is deliberately side-effect free.  Execution still goes through the
canonical task/runtime services.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from ..errors import ValidationError
from ..reasoning.graph import DependencyGraph
from ..reasoning.models import TaskSpec
from .spec import PlanStep

#: A planning step is an opaque unit of work to the graph; the tool is the action.
_ACTION = "execute_tool"


def to_task_spec(step: PlanStep) -> TaskSpec:
    """Map a plan step to the reasoning graph's immutable TaskSpec."""
    return TaskSpec(
        id=step.id,
        description=f"{step.tool} ({step.id})",
        action=_ACTION,
        dependencies=tuple(step.depends_on),
        resources=dict(step.resources),
        estimated_seconds=step.estimated_seconds,
        priority=step.priority,
    )


@dataclass(frozen=True, slots=True)
class CriticalPath:
    """One deterministic earliest-start critical path through the DAG."""

    path: tuple[str, ...]
    makespan: float
    earliest_start: Mapping[str, float]
    earliest_finish: Mapping[str, float]
    slack: Mapping[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": list(self.path),
            "makespan": self.makespan,
            "earliest_start": dict(self.earliest_start),
            "earliest_finish": dict(self.earliest_finish),
            "slack": dict(self.slack),
        }


@dataclass(frozen=True, slots=True)
class PlanGraph:
    """Immutable DAG view over a plan's steps."""

    steps: tuple[PlanStep, ...]
    _task_specs: tuple[TaskSpec, ...] = field(init=False, repr=False)
    _graph: DependencyGraph = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.steps, tuple):
            object.__setattr__(self, "steps", tuple(self.steps))
        if not self.steps:
            raise ValidationError("a plan graph needs at least one step")
        if len({step.id for step in self.steps}) != len(self.steps):
            raise ValidationError("plan graph step ids must be unique")
        # TaskSpec validates ids/resources/priority/duration and rejects self
        # dependencies, so construction doubles as a structural check.
        specs = tuple(to_task_spec(step) for step in self.steps)
        object.__setattr__(self, "_task_specs", specs)
        object.__setattr__(self, "_graph", DependencyGraph(specs))

    @property
    def graph(self) -> DependencyGraph:
        return self._graph

    @property
    def valid(self) -> bool:
        return bool(self._graph.valid)

    @property
    def missing_dependencies(self) -> Mapping[str, tuple[str, ...]]:
        return self._graph.missing_dependencies

    @property
    def cycles(self) -> tuple[str, ...]:
        return self._graph.cycles

    def topological_order(self) -> tuple[str, ...]:
        return self._graph.topological_order()

    def ready(
        self, *, completed: Sequence[str] = (), failed: Sequence[str] = ()
    ) -> tuple[str, ...]:
        """Dependency-ready step ids in deterministic priority order.

        Implemented locally instead of delegating ``ready()``: the reasoning
        graph's readiness helper treats completed *internal* nodes as an
        error, while plan scheduling must evaluate the remaining subgraph.
        """
        completed_set = set(completed)
        failed_set = set(failed)
        order = {step.id: index for index, step in enumerate(self.steps)}
        ready = [
            step
            for step in self.steps
            if step.id not in completed_set
            and step.id not in failed_set
            and all(dep in completed_set for dep in step.depends_on)
        ]
        ready.sort(key=lambda step: (-step.priority, order[step.id], step.id))
        return tuple(step.id for step in ready)

    def parallelizable(self, *, completed: Sequence[str] = ()) -> tuple[str, ...]:
        return self.ready(completed=completed)

    def batches(
        self,
        *,
        max_parallel: int = 4,
        resource_capacities: Mapping[str, int] | None = None,
    ) -> tuple[tuple[str, ...], ...]:
        """Resource-aware batches; default capacities make each resource unlimited."""
        capacities = self._effective_capacities(resource_capacities)
        return self._graph.schedule(
            resource_capacities=capacities,
            max_parallel_tasks=max_parallel,
        )

    def descendants(self, step_id: str) -> frozenset[str]:
        """Every step transitively depending on ``step_id`` (failure blast radius)."""
        if step_id not in {step.id for step in self.steps}:
            raise ValidationError(f"unknown step id: {step_id}")
        children: dict[str, list[str]] = {step.id: [] for step in self.steps}
        for step in self.steps:
            for dependency in step.depends_on:
                children[dependency].append(step.id)
        found: set[str] = set()
        stack = list(children[step_id])
        while stack:
            current = stack.pop()
            if current in found:
                continue
            found.add(current)
            stack.extend(children[current])
        return frozenset(found)

    def blocked_by(self, failed_step_ids: Sequence[str]) -> frozenset[str]:
        """Steps that cannot run because a dependency failed (transitively)."""
        blocked: set[str] = set()
        for step_id in failed_step_ids:
            blocked.add(step_id)
            blocked |= self.descendants(step_id)
        return frozenset(blocked)

    def critical_path(self) -> CriticalPath:
        """Longest-duration path (CPM-style earliest start, one deterministic chain)."""
        order = self.topological_order()
        by_id = {step.id: step for step in self.steps}
        earliest_start: dict[str, float] = {}
        earliest_finish: dict[str, float] = {}
        for step_id in order:
            step = by_id[step_id]
            start = max(
                (earliest_finish[dep] for dep in step.depends_on if dep in earliest_finish),
                default=0.0,
            )
            earliest_start[step_id] = start
            earliest_finish[step_id] = start + step.estimated_seconds
        makespan = max(earliest_finish.values(), default=0.0)
        # Latest-finish/slack backward pass, deterministic tie-breaking.
        latest_finish: dict[str, float] = {step_id: makespan for step_id in order}
        children: dict[str, list[str]] = {step_id: [] for step_id in order}
        for step in self.steps:
            for dependency in step.depends_on:
                children[dependency].append(step.id)
        for step_id in reversed(order):
            if children[step_id]:
                latest_finish[step_id] = min(
                    latest_finish[child] - by_id[child].estimated_seconds
                    for child in children[step_id]
                )
        slack = {
            step_id: max(0.0, latest_finish[step_id] - earliest_finish[step_id])
            for step_id in order
        }
        critical = [step_id for step_id in order if slack[step_id] <= 1e-9]
        # Walk backwards from the latest-finishing critical node, selecting a
        # predecessor that actually determines its earliest start.  Starting
        # from an arbitrary critical root can jump between disconnected
        # critical chains and produce a "path" that is not a path.
        critical_set = set(critical)
        if critical_set:
            end = min(
                critical_set,
                key=lambda step_id: (-earliest_finish[step_id], step_id),
            )
            reverse_path = [end]
            current = end
            while True:
                predecessors = [
                    dependency
                    for dependency in by_id[current].depends_on
                    if dependency in critical_set
                    and abs(earliest_finish[dependency] - earliest_start[current]) <= 1e-9
                ]
                if not predecessors:
                    break
                current = min(predecessors)
                reverse_path.append(current)
            path = tuple(reversed(reverse_path))
        else:
            path = ()
        return CriticalPath(
            path=path,
            makespan=makespan,
            earliest_start=earliest_start,
            earliest_finish=earliest_finish,
            slack=slack,
        )

    def analysis(
        self,
        *,
        max_parallel: int = 4,
        resource_capacities: Mapping[str, int] | None = None,
    ) -> dict[str, Any]:
        """JSON-serialisable scheduling view for the API/observability."""
        if not self.valid:
            return {
                "valid": False,
                "missing_dependencies": dict(self.missing_dependencies),
                "cycles": list(self.cycles),
            }
        critical = self.critical_path()
        return {
            "valid": True,
            "topological_order": list(self.topological_order()),
            "batches": [
                list(batch)
                for batch in self.batches(
                    max_parallel=max_parallel, resource_capacities=resource_capacities
                )
            ],
            "parallelizable": list(self.parallelizable()),
            "critical_path": critical.to_dict(),
        }

    def with_dependencies(self, step_id: str, depends_on: Sequence[str]) -> tuple[PlanStep, ...]:
        """Return updated steps for a dynamic dependency change (validated later)."""
        if step_id not in {step.id for step in self.steps}:
            raise ValidationError(f"unknown step id: {step_id}")
        return tuple(
            replace(step, depends_on=tuple(depends_on)) if step.id == step_id else step
            for step in self.steps
        )

    def resource_capacities(
        self, resource_capacities: Mapping[str, int] | None = None
    ) -> dict[str, int]:
        """Effective per-resource capacity for this plan.

        An explicit mapping wins.  Otherwise each resource's capacity is the
        largest demand any single step declares, which keeps every step
        individually schedulable while still serializing steps whose combined
        demand exceeds what the plan has provisioned.
        """
        return self._effective_capacities(resource_capacities)

    def _effective_capacities(
        self, resource_capacities: Mapping[str, int] | None
    ) -> dict[str, int]:
        if resource_capacities is not None:
            return dict(resource_capacities)
        needed: dict[str, int] = {}
        for step in self.steps:
            for resource, demand in step.resources.items():
                needed[resource] = max(needed.get(resource, 0), demand)
        return needed


def analyze_steps(
    steps: Sequence[PlanStep],
    *,
    max_parallel: int = 4,
    resource_capacities: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Convenience wrapper used by PlanningService."""
    return PlanGraph(tuple(steps)).analysis(
        max_parallel=max_parallel, resource_capacities=resource_capacities
    )


__all__ = [
    "CriticalPath",
    "PlanGraph",
    "analyze_steps",
    "to_task_spec",
]
