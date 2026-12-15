"""Dependency graph validation and deterministic resource-aware scheduling."""

from __future__ import annotations

import heapq
from collections import defaultdict
from collections.abc import Iterable, Mapping

from agent_core.errors import PlanningError, ValidationError
from agent_core.reasoning._validators import validate_identifier
from agent_core.reasoning.models import TaskSpec


class DependencyGraph:
    """Validated task DAG with external completed IDs treated as satisfied nodes."""

    def __init__(self, tasks: Iterable[TaskSpec], *, completed_ids: Iterable[str] = ()) -> None:
        if isinstance(tasks, str | bytes):
            raise ValidationError("graph tasks must be an iterable of TaskSpec values")
        try:
            iterator = iter(tasks)
        except TypeError as exc:
            raise ValidationError("graph tasks must be an iterable of TaskSpec values") from exc
        task_list: list[TaskSpec] = []
        for task in iterator:
            if len(task_list) >= 10_000:
                raise ValidationError("dependency graph exceeds the 10000-task safety limit")
            task_list.append(task)
        task_tuple = tuple(task_list)
        if any(not isinstance(task, TaskSpec) for task in task_tuple):
            raise ValidationError("graph tasks must be TaskSpec instances")
        self._tasks: dict[str, TaskSpec] = {}
        self._order: dict[str, int] = {}
        for index, task in enumerate(task_tuple):
            if task.id in self._tasks:
                raise PlanningError(f"duplicate task id {task.id!r}")
            self._tasks[task.id] = task
            self._order[task.id] = index

        if isinstance(completed_ids, str | bytes):
            raise ValidationError("completed_ids must be an iterable of identifiers")
        try:
            completed = frozenset(completed_ids)
        except TypeError as exc:
            raise ValidationError("completed_ids must be an iterable of identifiers") from exc
        if len(completed) > 10_000:
            raise ValidationError("completed_ids exceeds the 10000-item safety limit")
        for task_id in completed:
            validate_identifier(task_id, field="completed task id")
        overlap = completed.intersection(self._tasks)
        if overlap:
            raise ValidationError(
                f"completed task IDs must not also be pending tasks: {sorted(overlap)}"
            )
        self._completed_ids = completed

        self._internal_dependencies: dict[str, tuple[str, ...]] = {}
        self._dependents: dict[str, list[str]] = {task_id: [] for task_id in self._tasks}
        for task in task_tuple:
            dependencies = tuple(dep for dep in task.dependencies if dep in self._tasks)
            self._internal_dependencies[task.id] = dependencies
            for dependency in dependencies:
                self._dependents[dependency].append(task.id)
        self._missing_dependencies = {
            task.id: tuple(
                dep
                for dep in task.dependencies
                if dep not in self._tasks and dep not in self._completed_ids
            )
            for task in task_tuple
        }
        self._cycles = self._find_cycles()

    @property
    def tasks(self) -> tuple[TaskSpec, ...]:
        return tuple(self._tasks.values())

    @property
    def ids(self) -> frozenset[str]:
        return frozenset(self._tasks)

    @property
    def missing_dependencies(self) -> Mapping[str, tuple[str, ...]]:
        return dict(self._missing_dependencies)

    @property
    def cycles(self) -> tuple[str, ...]:
        return self._cycles

    @property
    def valid(self) -> bool:
        return not any(self._missing_dependencies.values()) and not self._cycles

    def missing_prerequisites(self, available: Iterable[str]) -> dict[str, tuple[str, ...]]:
        if isinstance(available, str | bytes):
            raise ValidationError("available prerequisites must be an iterable of identifiers")
        try:
            available_set = frozenset(available)
        except TypeError as exc:
            raise ValidationError(
                "available prerequisites must be an iterable of identifiers"
            ) from exc
        for prerequisite in available_set:
            validate_identifier(prerequisite, field="available prerequisite")
        return {
            task.id: tuple(req for req in task.prerequisites if req not in available_set)
            for task in self._tasks.values()
            if any(req not in available_set for req in task.prerequisites)
        }

    def ready(
        self, completed: Iterable[str] = (), failed: Iterable[str] = ()
    ) -> tuple[TaskSpec, ...]:
        if isinstance(completed, str | bytes) or isinstance(failed, str | bytes):
            raise ValidationError(
                "completed and failed values must be iterables of task identifiers"
            )
        try:
            completed_set = self._completed_ids | frozenset(completed)
            failed_set = frozenset(failed)
        except TypeError as exc:
            raise ValidationError(
                "completed and failed values must be iterables of task identifiers"
            ) from exc
        for task_id in completed_set | failed_set:
            validate_identifier(task_id, field="task id")
        if completed_set.intersection(self._tasks):
            raise ValidationError("completed task IDs must not also be pending graph tasks")
        ready = [
            task
            for task in self._tasks.values()
            if task.id not in completed_set
            and task.id not in failed_set
            and all(dep in completed_set for dep in task.dependencies)
        ]
        return tuple(
            sorted(ready, key=lambda task: (-task.priority, self._order[task.id], task.id))
        )

    def parallelizable(self, completed: Iterable[str] = ()) -> tuple[str, ...]:
        """Return the currently dependency-ready task IDs (before resource packing)."""
        return tuple(task.id for task in self.ready(completed=completed))

    def topological_order(self) -> tuple[str, ...]:
        if not self.valid:
            raise PlanningError(self._invalid_graph_message())
        indegree, dependents = self._indegrees()
        ready = [self._heap_key(task_id) for task_id, degree in indegree.items() if degree == 0]
        heapq.heapify(ready)
        result: list[str] = []
        while ready:
            # Preserve layer-oriented semantics: nodes made ready by this
            # layer are visited on the next iteration, not appended mid-layer.
            layer_size = len(ready)
            layer = [heapq.heappop(ready)[2] for _ in range(layer_size)]
            result.extend(layer)
            for task_id in layer:
                for dependent in dependents[task_id]:
                    indegree[dependent] -= 1
                    if indegree[dependent] == 0:
                        heapq.heappush(ready, self._heap_key(dependent))
        if len(result) != len(self._tasks):
            raise PlanningError("dependency graph is cyclic")
        return tuple(result)

    def schedule(
        self,
        *,
        resource_capacities: Mapping[str, int] | None = None,
        max_parallel_tasks: int = 4,
    ) -> tuple[tuple[str, ...], ...]:
        """Produce deterministic batches respecting dependencies and resource budgets."""
        if (
            isinstance(max_parallel_tasks, bool)
            or not isinstance(max_parallel_tasks, int)
            or max_parallel_tasks < 1
        ):
            raise ValidationError("max_parallel_tasks must be a positive integer")
        capacities: dict[str, int] = {}
        if resource_capacities is not None:
            if not isinstance(resource_capacities, Mapping):
                raise ValidationError("resource_capacities must be a mapping")
            for name, amount in resource_capacities.items():
                validate_identifier(name, field="resource name")
                if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
                    raise ValidationError("resource capacities must be non-negative integers")
                capacities[name] = amount
        if not self.valid:
            raise PlanningError(self._invalid_graph_message())
        for task in self._tasks.values():
            for resource, demand in task.resources.items():
                capacity = capacities.get(resource, 0)
                if demand > capacity:
                    raise PlanningError(
                        f"task {task.id!r} requires {demand} {resource}, capacity is {capacity}"
                    )

        indegree, dependents = self._indegrees()
        ready = [self._heap_key(task_id) for task_id, degree in indegree.items() if degree == 0]
        heapq.heapify(ready)
        remaining = set(self._tasks)
        batches: list[tuple[str, ...]] = []
        while remaining:
            if not ready:
                raise PlanningError(
                    "no schedulable task remains; dependency graph is cyclic or unsatisfied"
                )
            batch: list[str] = []
            deferred: list[tuple[int, int, str]] = []
            used: dict[str, int] = defaultdict(int)
            while ready and len(batch) < max_parallel_tasks:
                key = heapq.heappop(ready)
                task_id = key[2]
                task = self._tasks[task_id]
                if all(
                    used[name] + demand <= capacities.get(name, 0)
                    for name, demand in task.resources.items()
                ):
                    batch.append(task_id)
                    for name, demand in task.resources.items():
                        used[name] += demand
                else:
                    deferred.append(key)
            for key in deferred:
                heapq.heappush(ready, key)
            if not batch:
                raise PlanningError("resource constraints prevent scheduling any ready task")

            batches.append(tuple(batch))
            remaining.difference_update(batch)
            for task_id in batch:
                for dependent in dependents[task_id]:
                    indegree[dependent] -= 1
                    if indegree[dependent] == 0:
                        heapq.heappush(ready, self._heap_key(dependent))
        return tuple(batches)

    def _indegrees(self) -> tuple[dict[str, int], dict[str, list[str]]]:
        indegree = {
            task_id: len(dependencies)
            for task_id, dependencies in self._internal_dependencies.items()
        }
        return indegree, self._dependents

    def _heap_key(self, task_id: str) -> tuple[int, int, str]:
        task = self._tasks[task_id]
        return (-task.priority, self._order[task_id], task_id)

    def _find_cycles(self) -> tuple[str, ...]:
        """Iterative color DFS; avoids recursion limits for long task chains."""
        color: dict[str, int] = {task_id: 0 for task_id in self._tasks}
        active_path: list[str] = []
        active_index: dict[str, int] = {}
        found: list[str] = []
        found_set: set[str] = set()

        for start in self._tasks:
            if color[start] != 0:
                continue
            color[start] = 1
            active_index[start] = len(active_path)
            active_path.append(start)
            stack: list[tuple[str, int]] = [(start, 0)]
            while stack:
                task_id, dependency_index = stack[-1]
                dependencies = self._internal_dependencies[task_id]
                if dependency_index >= len(dependencies):
                    stack.pop()
                    color[task_id] = 2
                    active_index.pop(task_id, None)
                    active_path.pop()
                    continue

                dependency = dependencies[dependency_index]
                stack[-1] = (task_id, dependency_index + 1)
                if color[dependency] == 0:
                    color[dependency] = 1
                    active_index[dependency] = len(active_path)
                    active_path.append(dependency)
                    stack.append((dependency, 0))
                elif color[dependency] == 1:
                    for cycle_node in active_path[active_index[dependency] :]:
                        if cycle_node not in found_set:
                            found.append(cycle_node)
                            found_set.add(cycle_node)
        return tuple(found)

    def _invalid_graph_message(self) -> str:
        problems = []
        missing = {key: value for key, value in self._missing_dependencies.items() if value}
        if missing:
            problems.append(f"missing task dependencies: {missing}")
        if self._cycles:
            problems.append(f"cyclic task dependencies: {self._cycles}")
        return "; ".join(problems) if problems else "invalid dependency graph"
