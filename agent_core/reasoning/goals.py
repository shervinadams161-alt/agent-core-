"""Thread-safe goal lifecycle and hierarchy management."""

from __future__ import annotations

import math
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import replace

from agent_core.errors import NotFoundError, ValidationError
from agent_core.reasoning._validators import (
    SecretRedactor,
    validate_identifier,
    validate_input,
    validate_timeout,
)
from agent_core.reasoning.config import ReasoningConfig
from agent_core.reasoning.models import EvaluationCriteria, EvaluationResult, Goal, GoalStatus

_TERMINAL = {GoalStatus.COMPLETED, GoalStatus.FAILED, GoalStatus.CANCELLED, GoalStatus.EXPIRED}


class GoalManager:
    """Owns goal identity, parent-child links, deadlines, and cancellation signals."""

    def __init__(
        self, config: ReasoningConfig | None = None, *, clock: Callable[[], float] = time.time
    ) -> None:
        self.config = config if config is not None else ReasoningConfig()
        if not isinstance(self.config, ReasoningConfig):
            raise ValidationError("config must be a ReasoningConfig")
        if not callable(clock):
            raise ValidationError("clock must be callable")
        self._clock = clock
        self._lock = threading.RLock()
        self._goals: dict[str, Goal] = {}
        self._children: dict[str, set[str]] = {}
        self._cancellation: dict[str, threading.Event] = {}

    def now(self) -> float:
        value = self._clock()
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(float(value))
        ):
            raise ValidationError("clock must return a finite numeric timestamp")
        return float(value)

    def create(
        self,
        description: str,
        *,
        priority: int = 50,
        parent_id: str | None = None,
        criteria: EvaluationCriteria | None = None,
        deadline_at: float | None = None,
        ttl_seconds: float | None = None,
        goal_id: str | None = None,
        owner_agent_id: str | None = None,
    ) -> Goal:
        validate_input(description, field="goal description", max_len=100_000)
        if not description.strip():
            raise ValidationError("goal description must not be empty")
        if criteria is None:
            criteria = EvaluationCriteria()
        if not isinstance(criteria, EvaluationCriteria):
            raise ValidationError("criteria must be EvaluationCriteria")
        if deadline_at is not None and ttl_seconds is not None:
            raise ValidationError("provide deadline_at or ttl_seconds, not both")
        now = self.now()
        if ttl_seconds is not None:
            ttl_seconds = validate_timeout(
                ttl_seconds, field="ttl_seconds", maximum=365 * 24 * 60 * 60
            )
            deadline_at = now + ttl_seconds
        if deadline_at is not None:
            if (
                isinstance(deadline_at, bool)
                or not isinstance(deadline_at, int | float)
                or not math.isfinite(float(deadline_at))
            ):
                raise ValidationError("deadline_at must be a finite numeric timestamp")
            if deadline_at <= now:
                raise ValidationError("deadline_at must be in the future")
        gid = f"goal-{uuid.uuid4().hex[:12]}" if goal_id is None else goal_id
        validate_identifier(gid, field="goal_id")
        if parent_id is not None:
            validate_identifier(parent_id, field="parent_id")

        with self._lock:
            if len(self._goals) >= self.config.max_goals:
                raise ValidationError("goal capacity is full")
            if gid in self._goals:
                raise ValidationError(f"goal {gid!r} already exists")
            if parent_id is not None:
                parent = self._goals.get(parent_id)
                if parent is None:
                    raise NotFoundError(f"unknown parent goal {parent_id!r}")
                if parent.status != GoalStatus.ACTIVE:
                    raise ValidationError("cannot add a child to a non-active goal")
            goal = Goal(
                id=gid,
                description=description,
                priority=priority,
                parent_id=parent_id,
                criteria=criteria,
                created_at=now,
                deadline_at=float(deadline_at) if deadline_at is not None else None,
                owner_agent_id=owner_agent_id,
            )
            self._goals[gid] = goal
            self._children.setdefault(gid, set())
            self._cancellation[gid] = threading.Event()
            if parent_id is not None:
                self._children[parent_id].add(gid)
            return goal

    def get(self, goal_id: str) -> Goal:
        validate_identifier(goal_id, field="goal_id")
        with self._lock:
            goal = self._goals.get(goal_id)
        if goal is None:
            raise NotFoundError(f"unknown goal {goal_id!r}")
        return goal

    def list_goals(
        self,
        *,
        parent_id: str | None = None,
        active_only: bool = False,
        owner_agent_id: str | None = None,
    ) -> list[Goal]:
        if parent_id is not None:
            validate_identifier(parent_id, field="parent_id")
        with self._lock:
            goals = list(self._goals.values())
        if parent_id is not None:
            goals = [goal for goal in goals if goal.parent_id == parent_id]
        if active_only:
            goals = [goal for goal in goals if goal.status == GoalStatus.ACTIVE]
        if owner_agent_id is not None:
            goals = [goal for goal in goals if goal.owner_agent_id == owner_agent_id]
        return sorted(goals, key=lambda goal: (-goal.priority, goal.created_at, goal.id))

    def children(self, goal_id: str, *, active_only: bool = False) -> list[Goal]:
        validate_identifier(goal_id, field="goal_id")
        with self._lock:
            if goal_id not in self._goals:
                raise NotFoundError(f"unknown goal {goal_id!r}")
            children = [self._goals[child] for child in self._children.get(goal_id, ())]
        if active_only:
            children = [goal for goal in children if goal.status == GoalStatus.ACTIVE]
        return sorted(children, key=lambda goal: (-goal.priority, goal.created_at, goal.id))

    def cancellation_event(self, goal_id: str) -> threading.Event:
        validate_identifier(goal_id, field="goal_id")
        with self._lock:
            if goal_id not in self._goals:
                raise NotFoundError(f"unknown goal {goal_id!r}")
            return self._cancellation[goal_id]

    def cancel(self, goal_id: str, *, cascade: bool = True) -> bool:
        validate_identifier(goal_id, field="goal_id")
        with self._lock:
            goal = self._goals.get(goal_id)
            if goal is None:
                raise NotFoundError(f"unknown goal {goal_id!r}")
            if goal.status in _TERMINAL:
                return False
            self._set_status_locked(goal_id, GoalStatus.CANCELLED, error="cancelled")
            if cascade:
                self._cancel_descendants_locked(goal_id)
            return True

    def expire_due(self, *, now: float | None = None) -> list[Goal]:
        current = self.now() if now is None else now
        if (
            isinstance(current, bool)
            or not isinstance(current, int | float)
            or not math.isfinite(float(current))
        ):
            raise ValidationError("now must be a finite numeric timestamp")
        current = float(current)
        with self._lock:
            expired = [
                goal.id
                for goal in self._goals.values()
                if goal.status == GoalStatus.ACTIVE
                and goal.deadline_at is not None
                and goal.deadline_at <= current
            ]
            for goal_id in expired:
                if self._goals[goal_id].status == GoalStatus.ACTIVE:
                    self._set_status_locked(goal_id, GoalStatus.EXPIRED, error="deadline expired")
                    self._cancel_descendants_locked(goal_id, parent_expired=True)
            return [self._goals[goal_id] for goal_id in expired]

    def complete(self, goal_id: str, *, result: str, evaluation: EvaluationResult) -> Goal:
        validate_input(result, field="goal result", max_len=100_000)
        if not isinstance(evaluation, EvaluationResult):
            raise ValidationError("evaluation must be EvaluationResult")
        if not evaluation.passed:
            raise ValidationError("cannot complete a goal with a failed evaluation")
        now = self.now()
        with self._lock:
            goal = self._require_active_locked(goal_id)
            if goal.deadline_at is not None and goal.deadline_at <= now:
                self._set_status_locked(goal_id, GoalStatus.EXPIRED, error="deadline expired")
                self._cancel_descendants_locked(goal_id, parent_expired=True)
                return self._goals[goal_id]
            unfinished_children = [
                child_id
                for child_id in self._children.get(goal_id, ())
                if self._goals[child_id].status != GoalStatus.COMPLETED
            ]
            if unfinished_children:
                raise ValidationError("all child goals must be completed before their parent")
            completed = replace(
                goal, status=GoalStatus.COMPLETED, result=result, completed_at=now, error=None
            )
            self._goals[goal_id] = completed
            return completed

    def fail(self, goal_id: str, error: str) -> Goal:
        validate_input(error, field="goal error", max_len=100_000)
        safe_error = SecretRedactor.redact(error)
        if len(safe_error) > 4096:
            safe_error = safe_error[:4096] + "...[truncated]"
        with self._lock:
            self._require_active_locked(goal_id)
            self._set_status_locked(goal_id, GoalStatus.FAILED, error=safe_error)
            self._cancel_descendants_locked(goal_id)
            return self._goals[goal_id]

    def _require_active_locked(self, goal_id: str) -> Goal:
        validate_identifier(goal_id, field="goal_id")
        goal = self._goals.get(goal_id)
        if goal is None:
            raise NotFoundError(f"unknown goal {goal_id!r}")
        if goal.status != GoalStatus.ACTIVE:
            raise ValidationError(f"goal {goal_id!r} is {goal.status.value}")
        return goal

    def _set_status_locked(
        self, goal_id: str, status: GoalStatus, *, error: str | None = None
    ) -> None:
        goal = self._goals[goal_id]
        self._goals[goal_id] = replace(goal, status=status, error=error, completed_at=self.now())
        self._cancellation[goal_id].set()

    def _cancel_descendants_locked(self, parent_id: str, *, parent_expired: bool = False) -> None:
        stack = list(self._children.get(parent_id, ()))
        while stack:
            child_id = stack.pop()
            stack.extend(self._children.get(child_id, ()))
            child = self._goals[child_id]
            if child.status == GoalStatus.ACTIVE:
                status = GoalStatus.EXPIRED if parent_expired else GoalStatus.CANCELLED
                self._set_status_locked(child_id, status, error="parent goal terminated")
