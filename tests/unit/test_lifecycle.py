"""Lifecycle state machine tests: valid transitions allowed, invalid rejected."""

from __future__ import annotations

import pytest

from agent_core.errors import InvalidTransitionError
from agent_core.lifecycle.machines import (
    AGENT_TRANSITIONS,
    SESSION_TRANSITIONS,
    TASK_TRANSITIONS,
    agent_machine,
    session_machine,
    task_machine,
)
from agent_core.models import AgentStatus, SessionStatus, TaskStatus


class TestStateMachineCore:
    def test_valid_edge_allowed(self) -> None:
        assert agent_machine().can_transition(AgentStatus.REGISTERED, AgentStatus.READY)

    def test_self_transition_rejected(self) -> None:
        for machine, states in (
            (agent_machine(), AgentStatus),
            (session_machine(), SessionStatus),
            (task_machine(), TaskStatus),
        ):
            for state in states:
                assert not machine.can_transition(state, state), f"{machine.name}: {state}"

    def test_require_raises_with_details(self) -> None:
        with pytest.raises(InvalidTransitionError) as exc_info:
            task_machine().require(TaskStatus.SUCCEEDED, TaskStatus.RUNNING)
        details = exc_info.value.details
        assert details["from"] == "succeeded"
        assert details["to"] == "running"
        assert details["allowed"] == []

    def test_terminal_states_have_no_outgoing_edges(self) -> None:
        assert task_machine().is_terminal(TaskStatus.SUCCEEDED)
        assert task_machine().is_terminal(TaskStatus.FAILED)
        assert task_machine().is_terminal(TaskStatus.CANCELLED)
        assert task_machine().is_terminal(TaskStatus.TIMED_OUT)
        assert agent_machine().is_terminal(AgentStatus.ARCHIVED)
        assert session_machine().is_terminal(SessionStatus.CLOSED)
        assert session_machine().is_terminal(SessionStatus.FAILED)

    def test_every_state_has_an_entry(self) -> None:
        assert set(AGENT_TRANSITIONS) == set(AgentStatus)
        assert set(SESSION_TRANSITIONS) == set(SessionStatus)
        assert set(TASK_TRANSITIONS) == set(TaskStatus)

    def test_all_targets_are_known_states(self) -> None:
        for _source, targets in TASK_TRANSITIONS.items():
            for target in targets:
                assert isinstance(target, TaskStatus)
        for _source, targets in AGENT_TRANSITIONS.items():
            for target in targets:
                assert isinstance(target, AgentStatus)
        for _source, targets in SESSION_TRANSITIONS.items():
            for target in targets:
                assert isinstance(target, SessionStatus)

    @pytest.mark.parametrize(
        ("source", "target"),
        [
            (TaskStatus.SUCCEEDED, TaskStatus.RUNNING),
            (TaskStatus.FAILED, TaskStatus.RUNNING),
            (TaskStatus.CANCELLED, TaskStatus.RUNNING),
            (TaskStatus.CREATED, TaskStatus.RUNNING),
            (TaskStatus.CREATED, TaskStatus.SUCCEEDED),
            (TaskStatus.QUEUED, TaskStatus.SUCCEEDED),
            (TaskStatus.QUEUED, TaskStatus.FAILED),
        ],
    )
    def test_invalid_task_edges(self, source: TaskStatus, target: TaskStatus) -> None:
        assert not task_machine().can_transition(source, target)

    @pytest.mark.parametrize(
        ("source", "target"),
        [
            (AgentStatus.ARCHIVED, AgentStatus.READY),
            (AgentStatus.ARCHIVED, AgentStatus.FAILED),
            (AgentStatus.REGISTERED, AgentStatus.BUSY),
            (AgentStatus.SUSPENDED, AgentStatus.BUSY),
        ],
    )
    def test_invalid_agent_edges(self, source: AgentStatus, target: AgentStatus) -> None:
        assert not agent_machine().can_transition(source, target)

    @pytest.mark.parametrize(
        ("source", "target"),
        [
            (SessionStatus.CLOSED, SessionStatus.ACTIVE),
            (SessionStatus.FAILED, SessionStatus.ACTIVE),
            (SessionStatus.CREATED, SessionStatus.IDLE),
        ],
    )
    def test_invalid_session_edges(self, source: SessionStatus, target: SessionStatus) -> None:
        assert not session_machine().can_transition(source, target)
