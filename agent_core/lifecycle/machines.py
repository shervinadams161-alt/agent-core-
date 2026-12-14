"""Generic state machine plus the three concrete SELF lifecycle machines.

Design rules
------------
* Transitions are **declared as immutable data** so they can be documented,
  tested and reviewed without reading control flow.
* Terminal states have no outgoing edges (except agent ``failed -> archived``,
  which is an explicit operator action, not a retry).
* Self-transitions are not allowed: a no-op transition is a bug in the caller.
* Every rejection raises :class:`InvalidTransitionError` carrying the current
  state and the allowed targets, so the API can explain the refusal.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Generic, TypeVar

from ..errors import InvalidTransitionError
from ..models import AgentStatus, SessionStatus, TaskStatus

S = TypeVar("S", bound=str)


class StateMachine(Generic[S]):
    """Immutable transition table for one entity kind."""

    def __init__(self, name: str, transitions: Mapping[S, frozenset[S]]) -> None:
        self._name = name
        self._transitions = dict(transitions)

    @property
    def name(self) -> str:
        return self._name

    def allowed(self, current: S) -> frozenset[S]:
        return self._transitions.get(current, frozenset())

    def is_terminal(self, state: S) -> bool:
        return not self.allowed(state)

    def can_transition(self, current: S, target: S) -> bool:
        return target in self.allowed(current)

    def require(self, current: S, target: S) -> None:
        if not self.can_transition(current, target):
            allowed = sorted(str(s) for s in self.allowed(current))
            raise InvalidTransitionError(
                f"invalid {self._name} transition: {current} -> {target}",
                details={
                    "entity": self._name,
                    "from": str(current),
                    "to": str(target),
                    "allowed": allowed,
                },
            )


# --- Agents -----------------------------------------------------------------
AGENT_TRANSITIONS: dict[AgentStatus, frozenset[AgentStatus]] = {
    AgentStatus.REGISTERED: frozenset(
        {AgentStatus.READY, AgentStatus.SUSPENDED, AgentStatus.ARCHIVED, AgentStatus.FAILED}
    ),
    AgentStatus.READY: frozenset(
        {AgentStatus.BUSY, AgentStatus.SUSPENDED, AgentStatus.FAILED, AgentStatus.ARCHIVED}
    ),
    AgentStatus.BUSY: frozenset({AgentStatus.READY, AgentStatus.FAILED, AgentStatus.SUSPENDED}),
    AgentStatus.SUSPENDED: frozenset({AgentStatus.READY, AgentStatus.ARCHIVED}),
    AgentStatus.FAILED: frozenset({AgentStatus.READY, AgentStatus.ARCHIVED}),
    AgentStatus.ARCHIVED: frozenset(),
}

# --- Sessions ---------------------------------------------------------------
SESSION_TRANSITIONS: dict[SessionStatus, frozenset[SessionStatus]] = {
    SessionStatus.CREATED: frozenset(
        {SessionStatus.ACTIVE, SessionStatus.CLOSED, SessionStatus.FAILED}
    ),
    SessionStatus.ACTIVE: frozenset(
        {SessionStatus.IDLE, SessionStatus.CLOSED, SessionStatus.FAILED}
    ),
    SessionStatus.IDLE: frozenset(
        {SessionStatus.ACTIVE, SessionStatus.CLOSED, SessionStatus.FAILED}
    ),
    SessionStatus.CLOSED: frozenset(),
    SessionStatus.FAILED: frozenset(),
}

# --- Tasks ------------------------------------------------------------------
TASK_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.CREATED: frozenset({TaskStatus.QUEUED, TaskStatus.CANCELLED}),
    TaskStatus.QUEUED: frozenset(
        {TaskStatus.RUNNING, TaskStatus.CANCELLED, TaskStatus.WAITING_APPROVAL}
    ),
    TaskStatus.RUNNING: frozenset(
        {
            TaskStatus.WAITING_APPROVAL,
            TaskStatus.SUCCEEDED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
            TaskStatus.TIMED_OUT,
            TaskStatus.RETRY_SCHEDULED,
        }
    ),
    TaskStatus.WAITING_APPROVAL: frozenset(
        {TaskStatus.RUNNING, TaskStatus.CANCELLED, TaskStatus.FAILED}
    ),
    # A retryable failure parks here instead of becoming terminal.  The task
    # re-enters the queue when ``next_attempt_at`` is due (or an operator
    # forces it).  Terminal states stay terminal.
    TaskStatus.RETRY_SCHEDULED: frozenset({TaskStatus.QUEUED, TaskStatus.CANCELLED}),
    TaskStatus.SUCCEEDED: frozenset(),
    TaskStatus.FAILED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
    TaskStatus.TIMED_OUT: frozenset(),
}

TERMINAL_TASK_STATES: frozenset[TaskStatus] = frozenset(
    {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.TIMED_OUT}
)

_agent_machine: StateMachine[AgentStatus] = StateMachine("agent", AGENT_TRANSITIONS)
_session_machine: StateMachine[SessionStatus] = StateMachine("session", SESSION_TRANSITIONS)
_task_machine: StateMachine[TaskStatus] = StateMachine("task", TASK_TRANSITIONS)


def agent_machine() -> StateMachine[AgentStatus]:
    return _agent_machine


def session_machine() -> StateMachine[SessionStatus]:
    return _session_machine


def task_machine() -> StateMachine[TaskStatus]:
    return _task_machine


def allowed_agent_targets(state: AgentStatus) -> frozenset[AgentStatus]:
    return _agent_machine.allowed(state)


def allowed_session_targets(state: SessionStatus) -> frozenset[SessionStatus]:
    return _session_machine.allowed(state)


def allowed_task_targets(state: TaskStatus) -> frozenset[TaskStatus]:
    return _task_machine.allowed(state)
