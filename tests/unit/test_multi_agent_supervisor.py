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
            raise RuntimeError("primary crashed")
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
