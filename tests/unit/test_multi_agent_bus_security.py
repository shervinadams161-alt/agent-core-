"""Message bus authorization: defaults, sender/receiver checks, legit delegation (offline)."""

from __future__ import annotations

import pytest

from agent_core.bootstrap import Container
from agent_core.errors import DelegationError
from agent_core.multi_agent import (
    AgentMessageBus,
    AgentProfile,
    AgentRole,
    CapabilityRegistry,
    DelegatedStep,
    SupervisorAgent,
)
from agent_core.multi_agent.bus import DeliveryStatus
from agent_core.multi_agent.contracts import AgentMessage, MessageType


def _msg(sender: str, recipient: str) -> AgentMessage:
    return AgentMessage(
        sender_id=sender,
        recipient_id=recipient,
        message_type=MessageType.TASK_REQUEST,
        payload={"task": "x"},
    )


def _worker_bus() -> tuple[AgentMessageBus, SupervisorAgent]:
    bus = AgentMessageBus(default_deny=True)
    reg = CapabilityRegistry()
    reg.register(
        AgentProfile(
            agent_id="worker-a",
            role=AgentRole.EXECUTOR,
            capabilities=frozenset({"deploy"}),
            max_concurrent=2,
        )
    )
    return bus, SupervisorAgent("supervisor", reg, bus)


def test_bootstrap_bus_denies_by_default(container: Container) -> None:
    assert container.agent_bus is not None
    assert container.agent_bus.default_deny is True


def test_unlisted_sender_is_denied_and_recorded(container: Container) -> None:
    bus = container.agent_bus
    assert bus is not None
    with pytest.raises(DelegationError):
        bus.send(_msg("intruder", "worker-a"))
    denied = _msg("intruder", "worker-b")
    with pytest.raises(DelegationError):
        bus.send(denied)
    assert bus.status(denied.message_id) is DeliveryStatus.DENIED


def test_registering_a_profile_by_hand_does_not_grant_a_route() -> None:
    bus, sup = _worker_bus()

    def executor(agent, step_id, payload) -> str:
        raise AssertionError("worker must not run without an authorized route")

    report = sup.coordinate([DelegatedStep(step_id="s", required_capability="deploy")], executor)
    assert report.results["s"].error_code == "policy_denied"
    assert report.results["s"].side_effects_possible is False


def test_worker_cannot_message_another_worker(container: Container) -> None:
    bus, _ = _worker_bus()
    bus.allow_route("supervisor", "worker-a")
    with pytest.raises(DelegationError):
        bus.send(_msg("worker-a", "worker-b"))


def test_supervisor_delegation_works_once_the_worker_route_is_granted() -> None:
    bus, sup = _worker_bus()
    bus.allow_route("supervisor", "worker-a")

    def executor(agent, step_id, payload) -> str:
        return "done"

    report = sup.coordinate([DelegatedStep(step_id="s", required_capability="deploy")], executor)
    assert report.succeeded is True
    assert report.results["s"].error_code is None
