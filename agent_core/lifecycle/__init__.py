"""Explicit lifecycle state machines for agents, sessions and tasks.

Transition rules are declared once as data (:mod:`agent_core.lifecycle.machines`)
and enforced by :class:`StateMachine`.  Invalid transitions raise
:class:`InvalidTransitionError` and never mutate state.

See ``docs/LIFECYCLE.md`` for the transition tables.
"""

from .machines import (
    AGENT_TRANSITIONS,
    SESSION_TRANSITIONS,
    TASK_TRANSITIONS,
    StateMachine,
    agent_machine,
    allowed_agent_targets,
    allowed_session_targets,
    allowed_task_targets,
    session_machine,
    task_machine,
)

__all__ = [
    "AGENT_TRANSITIONS",
    "SESSION_TRANSITIONS",
    "TASK_TRANSITIONS",
    "StateMachine",
    "agent_machine",
    "allowed_agent_targets",
    "allowed_session_targets",
    "allowed_task_targets",
    "session_machine",
    "task_machine",
]
