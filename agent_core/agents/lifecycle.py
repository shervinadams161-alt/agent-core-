"""Agent lifecycle: initialization, shutdown, health and the lifecycle stream.

These are the operations that make an agent's life explicit beyond the generic
status endpoint:

* :meth:`AgentLifecycleService.initialize` — readiness check against the tool
  registry, then ``registered -> ready``;
* :meth:`AgentLifecycleService.shutdown` — operator-only, idempotent: cancels
  the agent's non-terminal tasks (with their pending approvals and proposals)
  and moves the agent to ``suspended`` or ``archived``;
* :meth:`AgentLifecycleService.health` — a read-only snapshot of what the agent
  is doing and what is wrong with it;
* :meth:`AgentLifecycleService.lifecycle` — the agent's lifecycle events
  (``created``, ``initialized``, ``ready``, ``degraded``, ``failed``,
  ``shutdown_requested``, ``shutdown_completed``, ``suspended``, ``archived``)
  in order.

Cancellation is cooperative: a task that is already inside a tool call when
shutdown cancels it finishes that call and is recorded; it is not preempted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from ..clock import Clock, SystemClock, format_iso, parse_iso
from ..errors import ConflictError, InvalidTransitionError, ValidationError
from ..events.bus import EventBus
from ..events.contracts import (
    AGENT_LIFECYCLE_EVENT_TYPES,
    Event,
    EventType,
    agent_lifecycle_phase,
)
from ..lifecycle.machines import TERMINAL_TASK_STATES, agent_machine
from ..memory.store import MemoryStore
from ..models import Agent, AgentStatus, ApprovalStatus, SessionStatus, TaskStatus
from ..persistence.repositories import UnitOfWork
from ..providers.registry import ProviderRegistry
from ..tasks.service import TaskService
from ..tools.registry import ToolRegistry
from .service import AgentService

SHUTDOWN_MODES: tuple[str, ...] = ("suspend", "archive")
RECENT_FAILURES_LIMIT = 5
#: How many failed / timed-out tasks are inspected to find the most recent ones.
FAILURE_SCAN_LIMIT = 100
STUCK_TASK_LIMIT = 100
DEFAULT_STUCK_AFTER_SECONDS = 900
_ACTIVE_STATUSES = (AgentStatus.READY, AgentStatus.BUSY)


@dataclass(frozen=True, slots=True)
class InitializeResult:
    agent: Agent
    initialized: bool
    checks: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent.to_dict(),
            "initialized": self.initialized,
            "checks": [dict(check) for check in self.checks],
        }


@dataclass(frozen=True, slots=True)
class ShutdownResult:
    agent: Agent
    mode: str
    already_shut_down: bool
    cancelled_task_ids: tuple[str, ...]
    running_task_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent.to_dict(),
            "mode": self.mode,
            "already_shut_down": self.already_shut_down,
            "cancelled_tasks": list(self.cancelled_task_ids),
            "cancelled_count": len(self.cancelled_task_ids),
            "running_tasks_cancelled": list(self.running_task_ids),
            "note": (
                "a cancelled task that was already executing finishes its current "
                "tool call and is then recorded as cancelled; it is not preempted"
                if self.running_task_ids
                else None
            ),
        }


class AgentLifecycleService:
    def __init__(
        self,
        uow: UnitOfWork,
        *,
        agents: AgentService,
        tasks: TaskService,
        registry: ToolRegistry,
        memory_store: MemoryStore | None = None,
        providers: ProviderRegistry | None = None,
        events: EventBus,
        clock: Clock | None = None,
        stuck_after_seconds: int = DEFAULT_STUCK_AFTER_SECONDS,
    ) -> None:
        self._uow = uow
        self._agents = agents
        self._tasks = tasks
        self._registry = registry
        self._memory_store = memory_store
        self._providers = providers
        self._events = events
        self._clock = clock or SystemClock()
        self._stuck_after = max(1, int(stuck_after_seconds))

    # -- initialization -----------------------------------------------------
    def initialize(
        self, agent_id: str, *, actor: str = "operator", trace_id: str | None = None
    ) -> InitializeResult:
        """Validate the agent's grants and move it ``registered -> ready``.

        Only a ``registered`` agent can be initialized; any other status is an
        invalid transition (use the status endpoint to resume a suspended or
        failed agent).  Every granted tool must still be registered and
        enabled, otherwise the agent is not ready to run.
        """
        agent = self._agents.get(agent_id)
        if agent.status is not AgentStatus.REGISTERED:
            raise InvalidTransitionError(
                f"agent {agent_id} cannot be initialized from status {agent.status.value} "
                "(only a registered agent can be initialized)",
                details={
                    "entity": "agent",
                    "from": agent.status.value,
                    "to": AgentStatus.READY.value,
                    "allowed": sorted(s.value for s in agent_machine().allowed(agent.status)),
                },
            )
        self._agents.validate_tool_grants(agent.allowed_tools)
        checks = self._readiness_checks(agent)
        self._events.emit(
            Event(
                event_type=EventType.AGENT_INITIALIZED,
                aggregate_type="agent",
                aggregate_id=agent.id,
                payload={
                    "actor": actor,
                    "checks": [{"name": c["name"], "status": c["status"]} for c in checks],
                },
                trace_id=trace_id,
                occurred_at=self._clock.now(),
            )
        )
        ready = self._agents.transition(
            agent.id, AgentStatus.READY, reason="initialized", actor=actor, trace_id=trace_id
        )
        return InitializeResult(agent=ready, initialized=True, checks=tuple(checks))

    def _readiness_checks(self, agent: Agent) -> list[dict[str, Any]]:
        granted = sorted(agent.allowed_tools)
        checks: list[dict[str, Any]] = [
            {
                "name": "tool_grants",
                "status": "ok",
                "detail": (
                    f"{len(granted)} tool(s) granted, registered and enabled"
                    if granted
                    else "no tools granted (default-deny)"
                ),
            },
            {
                "name": "tool_budget",
                "status": "ok",
                "detail": f"max_tool_calls_per_task={agent.max_tool_calls_per_task}",
            },
        ]
        if not agent.preferred_provider and not agent.preferred_model:
            checks.append(
                {
                    "name": "model_preference",
                    "status": "ok",
                    "detail": "no preference; the router default applies",
                }
            )
            return checks
        unknown = (
            agent.preferred_provider is not None
            and self._providers is not None
            and not self._providers.has(agent.preferred_provider)
        )
        checks.append(
            {
                "name": "model_preference",
                "status": "warning" if unknown else "ok",
                "detail": (
                    f"preferred provider {agent.preferred_provider!r} is not registered"
                    if unknown
                    else "preferred provider is registered"
                    if agent.preferred_provider
                    else "preferred model only; the router picks the provider"
                ),
            }
        )
        return checks

    # -- shutdown -----------------------------------------------------------
    def shutdown(
        self,
        agent_id: str,
        *,
        mode: str = "suspend",
        reason: str | None = None,
        actor: str = "operator",
        trace_id: str | None = None,
    ) -> ShutdownResult:
        """Stop an agent: cancel its tasks, then suspend or archive it.

        Idempotent: an agent that is already ``suspended`` or ``archived`` (the
        requested mode) is returned unchanged, with ``already_shut_down`` set
        and no new events; asking to *suspend* an agent that is already
        ``archived`` or ``failed`` is also a no-op, because it is not running.
        Archiving a ``suspended`` or ``failed`` agent is a real transition and
        is carried out.
        """
        if mode not in SHUTDOWN_MODES:
            raise ValidationError(
                "mode must be 'suspend' or 'archive'",
                details={"field": "mode", "allowed": list(SHUTDOWN_MODES)},
            )
        agent = self._agents.get(agent_id)
        target = AgentStatus.SUSPENDED if mode == "suspend" else AgentStatus.ARCHIVED
        if agent.status is target or (
            mode == "suspend" and agent.status in (AgentStatus.ARCHIVED, AgentStatus.FAILED)
        ):
            return ShutdownResult(
                agent=agent,
                mode=mode,
                already_shut_down=True,
                cancelled_task_ids=(),
                running_task_ids=(),
            )

        why = reason or f"agent shutdown ({mode})"
        self._events.emit(
            Event(
                event_type=EventType.AGENT_SHUTDOWN_REQUESTED,
                aggregate_type="agent",
                aggregate_id=agent.id,
                payload={
                    "mode": mode,
                    "reason": reason,
                    "actor": actor,
                    "from": agent.status.value,
                },
                trace_id=trace_id,
                occurred_at=self._clock.now(),
            )
        )
        cancelled, running = self._cancel_tasks(
            agent.id, reason=why, actor=actor, trace_id=trace_id
        )
        if agent.status is AgentStatus.FAILED:
            # failed -> suspended is not a legal transition; archive directly.
            final = self._agents.transition(
                agent.id, AgentStatus.ARCHIVED, reason=why, actor=actor, trace_id=trace_id
            )
        else:
            final = agent
            if agent.status is not AgentStatus.SUSPENDED:
                final = self._agents.transition(
                    agent.id, AgentStatus.SUSPENDED, reason=why, actor=actor, trace_id=trace_id
                )
            if target is AgentStatus.ARCHIVED:
                final = self._agents.transition(
                    agent.id, AgentStatus.ARCHIVED, reason=why, actor=actor, trace_id=trace_id
                )
        self._events.emit(
            Event(
                event_type=EventType.AGENT_SHUTDOWN_COMPLETED,
                aggregate_type="agent",
                aggregate_id=final.id,
                payload={
                    "mode": mode,
                    "status": final.status.value,
                    "reason": reason,
                    "actor": actor,
                    "cancelled_tasks": len(cancelled),
                    "running_tasks_cancelled": len(running),
                },
                trace_id=trace_id,
                occurred_at=self._clock.now(),
            )
        )
        return ShutdownResult(
            agent=final,
            mode=mode,
            already_shut_down=False,
            cancelled_task_ids=tuple(cancelled),
            running_task_ids=tuple(running),
        )

    def _cancel_tasks(
        self, agent_id: str, *, reason: str, actor: str, trace_id: str | None
    ) -> tuple[list[str], list[str]]:
        """Cancel every non-terminal task of the agent (oldest first per status)."""
        cancelled: list[str] = []
        running: list[str] = []
        for status in (
            TaskStatus.RUNNING,
            TaskStatus.QUEUED,
            TaskStatus.WAITING_APPROVAL,
            TaskStatus.RETRY_SCHEDULED,
            TaskStatus.CREATED,
        ):
            for task in self._uow.tasks.list(agent_id=agent_id, status=status):
                try:
                    self._tasks.cancel(task.id, reason=reason, actor=actor, trace_id=trace_id)
                except ConflictError:
                    continue  # reached a terminal state concurrently
                cancelled.append(task.id)
                if status is TaskStatus.RUNNING:
                    running.append(task.id)
        return cancelled, running

    # -- health -------------------------------------------------------------
    def health(self, agent_id: str, *, stuck_after_seconds: int | None = None) -> dict[str, Any]:
        """Read-only health snapshot of one agent.

        ``health`` is ``ok`` (ready/busy, nothing wrong), ``degraded`` (the
        agent is ``failed`` or has tasks stuck in ``running``) or ``inactive``
        (registered, suspended or archived — not serving).  A task is *stuck*
        when it is ``running`` and nothing about it has changed for longer than
        the threshold; a task inside one long tool call looks stuck too.
        """
        agent = self._agents.get(agent_id)
        now = self._clock.now()
        threshold = self._stuck_after if stuck_after_seconds is None else int(stuck_after_seconds)
        if threshold < 1:
            raise ValidationError(
                "stuck_after_seconds must be a positive integer",
                details={"field": "stuck_after_seconds"},
            )

        task_counts = self._uow.tasks.status_counts(agent.id)
        by_status = {status.value: task_counts.get(status.value, 0) for status in TaskStatus}
        total_tasks = sum(by_status.values())
        terminal = sum(
            count
            for status, count in by_status.items()
            if status in {s.value for s in TERMINAL_TASK_STATES}
        )

        cutoff = now - timedelta(seconds=threshold)
        stuck: list[dict[str, Any]] = []
        for task in self._uow.tasks.list(
            agent_id=agent.id, status=TaskStatus.RUNNING, limit=STUCK_TASK_LIMIT
        ):
            if task.updated_at > cutoff:
                continue
            stuck.append(
                {
                    "task_id": task.id,
                    "title": task.title,
                    "started_at": format_iso(task.started_at),
                    "updated_at": format_iso(task.updated_at),
                    "idle_seconds": round((now - task.updated_at).total_seconds(), 3),
                }
            )

        failures = self._uow.tasks.list(
            agent_id=agent.id, status=TaskStatus.FAILED, limit=FAILURE_SCAN_LIMIT
        ) + self._uow.tasks.list(
            agent_id=agent.id, status=TaskStatus.TIMED_OUT, limit=FAILURE_SCAN_LIMIT
        )
        failures.sort(key=lambda task: (task.updated_at, task.id), reverse=True)
        recent_failures = [
            {
                "task_id": task.id,
                "status": task.status.value,
                "error_code": (task.error or {}).get("code"),
                "error_message": (task.error or {}).get("message"),
                "at": format_iso(task.updated_at),
            }
            for task in failures[:RECENT_FAILURES_LIMIT]
        ]

        session_counts = self._uow.sessions.status_counts(agent.id)
        sessions = {status.value: session_counts.get(status.value, 0) for status in SessionStatus}

        granted = sorted(agent.allowed_tools)
        enabled = [name for name in granted if self._registry.is_enabled(name)]
        disabled = [name for name in granted if name not in enabled]

        pending_approvals = sum(
            1
            for approval in self._uow.approvals.list(status=ApprovalStatus.PENDING)
            if approval.agent_id == agent.id
        )

        last_activity = self._last_activity(agent)
        reasons: list[str] = []
        if agent.status is AgentStatus.FAILED:
            reasons.append("agent_failed")
        if stuck:
            reasons.append(f"stuck_tasks:{len(stuck)}")
        if agent.status not in _ACTIVE_STATUSES and agent.status is not AgentStatus.FAILED:
            state = "inactive"
        elif reasons:
            state = "degraded"
        else:
            state = "ok"

        return {
            "agent_id": agent.id,
            "name": agent.name,
            "status": agent.status.value,
            "status_reason": agent.status_reason,
            "health": state,
            "reasons": reasons,
            "checked_at": format_iso(now),
            "last_activity_at": format_iso(last_activity),
            "tasks": {
                "by_status": by_status,
                "total": total_tasks,
                "active": total_tasks - terminal,
                "stuck": stuck,
                "stuck_after_seconds": threshold,
                "recent_failures": recent_failures,
            },
            "sessions": {
                "by_status": sessions,
                "total": sum(sessions.values()),
                "open": sum(
                    count
                    for status, count in sessions.items()
                    if status not in (SessionStatus.CLOSED.value, SessionStatus.FAILED.value)
                ),
            },
            "memories": {
                "active": self._memory_store.count(agent_id=agent.id) if self._memory_store else 0
            },
            "tools": {"granted": granted, "enabled": enabled, "disabled": disabled},
            "pending_approvals": pending_approvals,
        }

    def _last_activity(self, agent: Agent) -> datetime:
        moments = [agent.updated_at]
        for stored in (
            self._uow.tasks.latest_updated_at(agent.id),
            self._uow.sessions.latest_updated_at(agent.id),
        ):
            if stored:
                moments.append(parse_iso(stored))
        return max(moments)

    # -- lifecycle stream ---------------------------------------------------
    def lifecycle(
        self, agent_id: str, *, limit: int = 100, offset: int = 0
    ) -> tuple[list[dict[str, Any]], bool]:
        """The agent's lifecycle events, oldest first; returns ``(page, has_more)``."""
        self._agents.get(agent_id)
        wanted = tuple(sorted(set(AGENT_LIFECYCLE_EVENT_TYPES.values())))
        records = self._events.list(
            aggregate_type="agent",
            aggregate_id=agent_id,
            event_types=wanted,
            limit=limit + 1,
            offset=offset,
        )
        page = records[:limit]
        items: list[dict[str, Any]] = []
        for record in page:
            payload = record.get("payload") or {}
            items.append(
                {
                    "id": record["id"],
                    "event": agent_lifecycle_phase(record["type"]),
                    "type": record["type"],
                    "at": record["occurred_at"],
                    "from": payload.get("from"),
                    "to": payload.get("to"),
                    "reason": payload.get("reason"),
                    "actor": payload.get("actor"),
                    "task_id": payload.get("task_id"),
                    "error_code": payload.get("error_code"),
                    "trace_id": record.get("trace_id"),
                }
            )
        return items, len(records) > limit


__all__ = [
    "DEFAULT_STUCK_AFTER_SECONDS",
    "SHUTDOWN_MODES",
    "AgentLifecycleService",
    "InitializeResult",
    "ShutdownResult",
]
