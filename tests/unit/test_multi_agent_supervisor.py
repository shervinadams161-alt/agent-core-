"""Tests for Multi-Agent CapabilityRegistry, AgentMessageBus, and SupervisorAgent."""

from __future__ import annotations

import pytest

from agent_core.errors import DelegationError
from agent_core.multi_agent import (
    AgentHealth,
    AgentMessage,
    AgentMessageBus,
    AgentProfile,
    AgentRole,
    CapabilityRegistry,
    DelegatedStep,
    DelegationPolicy,
    MessageType,
    PreExecutionError,
    SupervisorAgent,
)


def test_message_bus_blocks_sensitive_keys_and_unauthorized_routes() -> None:
    with pytest.raises(DelegationError):
        AgentMessage(
            sender_id="sup",
            recipient_id="worker1",
            message_type=MessageType.DELEGATION,
            payload={"api_key": "sk-secret"},
        )

    bus = AgentMessageBus()
    bus.allow_route("sup", "worker1")
    with pytest.raises(DelegationError):
        bus.send(
            AgentMessage(
                sender_id="worker1",
                recipient_id="worker2",
                message_type=MessageType.TASK_REQUEST,
                payload={"task": "sneaky"},
            )
        )


def test_supervisor_delegates_verifies_and_fails_over_to_backup() -> None:
    reg = CapabilityRegistry()
    reg.register(
        AgentProfile(
            agent_id="a_primary", role=AgentRole.RESEARCHER, capabilities=frozenset({"search"})
        )
    )
    reg.register(
        AgentProfile(
            agent_id="b_backup", role=AgentRole.RESEARCHER, capabilities=frozenset({"search"})
        )
    )

    bus = AgentMessageBus()
    sup = SupervisorAgent(
        "supervisor", reg, bus, policy=DelegationPolicy(require_result_verification=True)
    )

    def executor(agent: AgentProfile, step_id: str, payload) -> str:
        if agent.agent_id == "a_primary":
            # Refusal before any work started: failover is safe.
            raise PreExecutionError("primary refused before starting")
        return f"verified result from {agent.agent_id} for {step_id}"

    report = sup.coordinate(
        [DelegatedStep(step_id="s1", required_capability="search", payload={"q": "agent core"})],
        executor,
    )
    assert report.succeeded is True
    assert report.results["s1"].agent_id == "b_backup"
    assert report.results["s1"].verified is True
    assert report.results["s1"].attempts == 2
    assert reg.get("a_primary").health == AgentHealth.DEGRADED


def test_terminal_worker_failure_does_not_execute_backup_twice() -> None:
    from agent_core.multi_agent import TerminalDelegationError

    reg = CapabilityRegistry()
    for agent_id in ("a_primary", "b_backup"):
        reg.register(
            AgentProfile(
                agent_id=agent_id,
                role=AgentRole.EXECUTOR,
                capabilities=frozenset({"math", "math.evaluate"}),
            )
        )
    sup = SupervisorAgent("supervisor", reg, AgentMessageBus())
    calls: list[str] = []

    def executor(agent: AgentProfile, step_id: str, payload) -> str:
        calls.append(agent.agent_id)
        raise TerminalDelegationError("worker already executed the tool")

    report = sup.coordinate(
        [
            DelegatedStep(
                step_id="s1",
                required_capability="math",
                required_tool="math.evaluate",
            )
        ],
        executor,
    )
    assert report.succeeded is False
    assert calls == ["a_primary"]  # no fail-over after an external side effect
    assert report.results["s1"].agent_id == "a_primary"
    assert report.results["s1"].attempts == 1


def test_required_tool_filters_capability_candidates() -> None:
    reg = CapabilityRegistry()
    reg.register(
        AgentProfile(
            agent_id="a_cap_only",
            role=AgentRole.EXECUTOR,
            capabilities=frozenset({"math"}),
        )
    )
    reg.register(
        AgentProfile(
            agent_id="b_tool",
            role=AgentRole.EXECUTOR,
            capabilities=frozenset({"math", "math.evaluate"}),
        )
    )
    sup = SupervisorAgent("supervisor", reg, AgentMessageBus())
    calls: list[str] = []

    def executor(agent: AgentProfile, step_id: str, payload) -> str:
        calls.append(agent.agent_id)
        return "ok"

    report = sup.coordinate(
        [
            DelegatedStep(
                step_id="s1",
                required_capability="math",
                required_tool="math.evaluate",
            )
        ],
        executor,
    )
    assert report.succeeded is True
    assert calls == ["b_tool"]
