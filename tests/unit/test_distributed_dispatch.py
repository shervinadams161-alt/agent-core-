"""In-process tests for distributed mission dispatch (deliveries, fencing, binding, node loss).

Time is a :class:`ManualClock` shared by the transport and the mission store, so every expiry
is driven by an explicit ``advance`` rather than a sleep. Multi-process behaviour is covered by
``tests/integration/test_distributed_mission_process.py``.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container, build_container
from agent_core.clock import ManualClock, format_iso
from agent_core.config import Settings
from agent_core.distributed import StaleLeaseError, generate_node_token
from agent_core.distributed.mission_dispatch import DistributedMissionDispatch
from agent_core.errors import ConflictError, PermissionDeniedError
from agent_core.multi_agent import DelegatedStep
from agent_core.multi_agent.requests import (
    COMPLETED,
    EXPIRED,
    FAILED,
    OPEN,
    MissionRequestStore,
)

TRANSPORT_LEASE = 30  # distributed_lease_seconds default
ASSIGNMENT_LEASE = 60  # mission_worker_lease_seconds default
NODE_TIMEOUT = 30  # distributed_node_timeout_seconds default


@pytest.fixture
def dist(settings: Settings, manual_clock: ManualClock) -> Any:
    enabled = dataclasses.replace(settings, distributed_dispatch_enabled=True)
    container = build_container(enabled, clock=manual_clock, env={})
    try:
        yield _World(container, manual_clock)
    finally:
        container.close()


class _World:
    def __init__(self, container: Container, clock: ManualClock) -> None:
        self.container = container
        self.clock = clock
        self.dispatch = container.missions.distributed
        self.transport = self.dispatch.transport
        self.requests = container.mission_requests
        # 'a' can deploy (the step's capability). 'b' can only review, so it never holds the work.
        self.a = container.agents.register(
            RegisterAgentRequest(name="w-a", capabilities=["deploy"])
        ).id
        self.b = container.agents.register(
            RegisterAgentRequest(name="w-b", capabilities=["review"])
        ).id
        self.tokens: dict[str, str] = {}

    def node(self, node_id: str, *, bind: list[str], capacity: int = 4) -> str:
        token = generate_node_token()
        self.tokens[node_id] = token
        self.transport.register_node(node_id, token=token, capacity=capacity)
        for agent in bind:
            self.transport.bind_agent(node_id, agent)
        return token

    def mission(self, *, idempotent: bool = True, run: bool = True) -> str:
        mid = self.container.missions.create(
            [DelegatedStep(step_id="s", required_capability="deploy", idempotent=idempotent)],
            trace_id="unit",
        )
        if run:
            self.container.missions.run(mid)
        return mid

    def gated_mission(self, *, idempotent: bool = True) -> tuple[str, Any]:
        mid = self.container.missions.create(
            [
                DelegatedStep(
                    step_id="s",
                    required_capability="deploy",
                    idempotent=idempotent,
                    requires_approval=True,
                )
            ],
            trace_id="gated-unit",
        )
        self.container.missions.run(mid)
        approval = self.container.approvals.list()[0]
        self.container.approvals.decide(approval.id, approve=True, actor="operator")
        self.container.missions.run(mid)
        return mid, approval

    def assignment(self, mid: str) -> dict[str, Any]:
        found = self.requests.latest_assignment(mid, "s")
        assert found is not None
        return found

    def lease(self, node_id: str, *, limit: int = 1) -> list[Any]:
        return self.dispatch.lease(node_id, self.tokens[node_id], limit=limit)


@pytest.fixture
def world(dist: _World) -> _World:
    return dist


# ------------------------------------------------------------------ dispatch atomicity
def test_run_enqueues_one_delivery_keyed_by_the_assignment(world: _World) -> None:
    mid = world.mission()
    assignment = world.assignment(mid)
    assert assignment["state"] == OPEN and assignment["agent_id"] == world.a
    message = world.transport.get(assignment["request_id"])
    assert message is not None
    assert message["state"] == "ready"
    assert message["body"]["idempotency_key"] == assignment["request_id"]
    assert message["body"]["agent_id"] == world.a
    assert message["body"]["definition"]["step_id"] == "s"
    assert message["body"]["definition"]["required_capability"] == "deploy"
    # Re-enqueueing the same assignment is deduplicated.
    assert (
        world.transport.enqueue("mission.steps", {}, message_id=assignment["request_id"]) is False
    )


def test_failed_enqueue_rolls_back_the_assignment(world: _World, monkeypatch: Any) -> None:
    mid = world.mission(run=False)
    step = world.container.missions.step_definition(mid, "s")

    def boom(*_: Any, **__: Any) -> bool:
        raise RuntimeError("enqueue failed")

    monkeypatch.setattr(world.transport, "enqueue", boom)
    with pytest.raises(RuntimeError, match="enqueue failed"):
        world.dispatch.open_assignment(
            mission_id=mid, step=step, agent_id=world.a, actor="supervisor", payload={}
        )
    # No assignment without a delivery: the open was rolled back with the failed enqueue.
    assert world.requests.latest_assignment(mid, "s") is None


# ------------------------------------------------------------------ binding and artifact scope
def test_node_leases_only_work_for_agents_bound_to_it(world: _World) -> None:
    mid = world.mission()  # assigned to agent a
    world.node("node-b", bind=[world.b])  # bound to b only
    assert world.lease("node-b") == []
    world.node("node-a", bind=[world.a])
    deliveries = world.lease("node-a")
    assert [d.mission_id for d in deliveries] == [mid]


def test_delivery_carries_only_the_grant_made_for_its_agent(world: _World) -> None:
    world.mission()
    world.node("node-a", bind=[world.a])
    (delivery,) = world.lease("node-a")
    assert delivery.agent_id == world.a
    # The payload is the assignment's own grant (no other agent's references appear here).
    assert world.assignment(delivery.mission_id)["agent_id"] == world.a
    assert delivery.payload == world.assignment(delivery.mission_id)["payload"]
    assert delivery.definition["step_id"] == "s"
    assert delivery.definition["payload"] == {}


def test_generated_review_delivery_contains_its_own_definition(world: _World) -> None:
    from agent_core.multi_agent.missions import serialize_step

    mid = world.mission()
    review = DelegatedStep(
        step_id="review-r0-factual-0",
        required_capability="review",
        payload={"review": {"conclusion": "X", "kind": "factual"}},
        idempotent=True,
        target_agent_id=world.b,
    )
    world.dispatch.open_assignment(
        mission_id=mid,
        step=review,
        agent_id=world.b,
        actor="supervisor",
        payload={},
        definition=serialize_step(review),
    )
    world.node("node-b", bind=[world.b])
    (delivery,) = world.lease("node-b")
    assert delivery.step_id == review.step_id
    assert delivery.definition == serialize_step(review)
    assert delivery.definition["payload"]["review"]["conclusion"] == "X"
    assert "deploy" not in delivery.definition["payload"]


def test_unbound_node_cannot_commit_a_result(world: _World) -> None:
    world.mission()
    token = world.node("node-a", bind=[world.a])
    (delivery,) = world.lease("node-a")
    world.transport.unbind_agent("node-a", world.a)
    with pytest.raises(PermissionDeniedError, match="not bound"):
        world.dispatch.complete(
            "node-a",
            token,
            message_id=delivery.message_id,
            fence=delivery.fence,
            outcome="succeeded",
            output="result",
        )
    assert world.assignment(delivery.mission_id)["state"] == OPEN


# ------------------------------------------------------------------ capacity
def test_node_capacity_bounds_concurrent_deliveries(world: _World) -> None:
    world.mission()
    world.mission()
    world.node("node-a", bind=[world.a], capacity=1)
    first = world.lease("node-a", limit=2)
    assert len(first) == 1
    # The one slot is in use, so nothing more is leased until the first delivery finishes.
    assert world.lease("node-a", limit=2) == []


# ------------------------------------------------------------------ commit, duplicate, fencing
def test_result_commits_once_and_duplicate_completion_is_a_no_op(world: _World) -> None:
    mid = world.mission()
    token = world.node("node-a", bind=[world.a])
    (delivery,) = world.lease("node-a")
    args = {
        "message_id": delivery.message_id,
        "fence": delivery.fence,
        "outcome": "succeeded",
        "output": "deployed",
    }
    assert world.dispatch.complete("node-a", token, **args) == "completed"
    assert world.dispatch.complete("node-a", token, **args) == "duplicate"
    assignment = world.assignment(mid)
    assert assignment["state"] == COMPLETED
    assert assignment["payload"]["output"] == "deployed"


def test_stale_holder_cannot_commit_after_redelivery(world: _World) -> None:
    mid = world.mission(idempotent=True)
    token_a = world.node("node-a", bind=[world.a])
    token_b = world.node("node-b", bind=[world.a])
    (first,) = world.lease("node-a")
    # node-a stops renewing: its transport lease lapses and node-b is handed the same work.
    world.clock.advance(TRANSPORT_LEASE + 1)
    (second,) = world.lease("node-b")
    assert second.message_id == first.message_id and second.fence == first.fence + 1
    with pytest.raises(StaleLeaseError):
        world.dispatch.complete(
            "node-a",
            token_a,
            message_id=first.message_id,
            fence=first.fence,
            outcome="succeeded",
            output="stale",
        )
    assert world.assignment(mid)["state"] == OPEN  # the stale result wrote nothing
    assert (
        world.dispatch.complete(
            "node-b",
            token_b,
            message_id=second.message_id,
            fence=second.fence,
            outcome="succeeded",
            output="fresh",
        )
        == "completed"
    )
    assert world.assignment(mid)["payload"]["output"] == "fresh"


# ------------------------------------------------------------------ at-least-once vs. at-most-once
def test_non_idempotent_delivery_is_never_redelivered(world: _World) -> None:
    mid = world.mission(idempotent=False)
    world.node("node-a", bind=[world.a])
    world.node("node-b", bind=[world.a])
    (delivery,) = world.lease("node-a")
    world.clock.advance(TRANSPORT_LEASE + 1)  # the transport lease lapses ...
    assert world.lease("node-b") == []  # ... and the single attempt dead-letters: no redelivery
    assert world.transport.get(delivery.message_id)["state"] == "dead"
    # The assignment's own lease is still live, so the mission has not decided yet.
    assert world.assignment(mid)["state"] == OPEN
    world.clock.advance(ASSIGNMENT_LEASE)
    world.requests.expire_overdue_leases()
    expired = world.assignment(mid)
    assert expired["state"] == EXPIRED
    # Expired non-idempotent work becomes an unknown outcome, never a second attempt.
    assert world.requests.count_expired(mid, "s") == 1


def test_exhausted_delivery_fails_the_assignment_with_the_worker_error(world: _World) -> None:
    mid = world.mission(idempotent=False)
    token = world.node("node-a", bind=[world.a])
    (delivery,) = world.lease("node-a")
    result = world.dispatch.fail(
        "node-a", token, message_id=delivery.message_id, fence=delivery.fence, error="disk full"
    )
    assert result == "dead"
    assignment = world.assignment(mid)
    assert assignment["state"] == FAILED
    reasons = [
        event.get("detail", {}) for event in world.requests.history(assignment["request_id"])
    ]
    assert any(d.get("reason") == "transport_exhausted" for d in reasons), reasons


def test_unbound_node_cannot_fail_an_assignment(world: _World) -> None:
    mid = world.mission(idempotent=False)
    token = world.node("node-a", bind=[world.a])
    (delivery,) = world.lease("node-a")
    world.transport.unbind_agent("node-a", world.a)

    with pytest.raises(PermissionDeniedError, match="not bound"):
        world.dispatch.fail(
            "node-a", token, message_id=delivery.message_id, fence=delivery.fence, error="bad"
        )
    assert world.assignment(mid)["state"] == OPEN
    assert world.transport.get(delivery.message_id)["state"] == "leased"


def test_tampered_delivery_cannot_fail_the_original_assignment(world: _World) -> None:
    mid, approval = world.gated_mission(idempotent=False)
    token = world.node("node-a", bind=[world.a])
    (delivery,) = world.lease("node-a")
    message = world.transport.get(delivery.message_id)
    assert message is not None
    body = dict(message["body"])
    body["step_id"] = "tampered-step"
    world.container.db.execute(
        "UPDATE transport_messages SET body_json = ? WHERE message_id = ?",
        (json.dumps(body), delivery.message_id),
    )

    assert (
        world.dispatch.fail(
            "node-a", token, message_id=delivery.message_id, fence=delivery.fence, error="bad"
        )
        == "superseded"
    )
    assert world.assignment(mid)["state"] == OPEN
    assert world.transport.get(delivery.message_id)["state"] == "done"
    assert world.container.approvals.get(approval.id).status.value == "consumed"


def test_lapsed_assignment_cannot_be_failed_by_a_live_transport_lease(world: _World) -> None:
    mid, _ = world.gated_mission(idempotent=False)
    token = world.node("node-a", bind=[world.a])
    (delivery,) = world.lease("node-a")
    # Keep only the transport lease alive while the assignment lease lapses.
    world.clock.advance(25)
    world.transport.renew(delivery.message_id, "node-a", token=token, fence=delivery.fence)
    world.clock.advance(25)
    world.transport.renew(delivery.message_id, "node-a", token=token, fence=delivery.fence)
    world.clock.advance(11)  # assignment lease has lapsed; transport lease remains live

    assert (
        world.dispatch.fail(
            "node-a", token, message_id=delivery.message_id, fence=delivery.fence, error="late"
        )
        == "superseded"
    )
    assert world.assignment(mid)["state"] == OPEN
    assert world.transport.get(delivery.message_id)["state"] == "done"


def test_superseded_delivery_is_closed_and_never_run(world: _World) -> None:
    mid = world.mission(idempotent=True)
    world.node("node-a", bind=[world.a])
    world.node("node-b", bind=[world.a])
    world.lease("node-a")
    world.clock.advance(ASSIGNMENT_LEASE + 1)
    world.requests.expire_overdue_leases()
    assert world.assignment(mid)["state"] == EXPIRED
    # The message is still deliverable, but its assignment is no longer open: it is closed here.
    assert world.lease("node-b") == []
    message = world.transport.get(world.assignment(mid)["request_id"])
    assert message is not None and message["state"] == "done"


# ------------------------------------------------------------------ heartbeats and node loss
def test_heartbeat_renews_the_message_and_the_assignment(world: _World) -> None:
    mid = world.mission()
    token = world.node("node-a", bind=[world.a])
    (delivery,) = world.lease("node-a")
    world.clock.advance(TRANSPORT_LEASE - 5)
    expires = world.dispatch.heartbeat(
        "node-a", token, message_id=delivery.message_id, fence=delivery.fence
    )
    assert expires > delivery.expires_at
    # Still held after the original transport lease would have lapsed.
    world.clock.advance(10)
    assert (
        world.dispatch.complete(
            "node-a",
            token,
            message_id=delivery.message_id,
            fence=delivery.fence,
            outcome="succeeded",
            output="ok",
        )
        == "completed"
    )
    assert world.assignment(mid)["state"] == COMPLETED


def test_stale_node_loses_its_work_to_a_live_node(world: _World) -> None:
    mid = world.mission(idempotent=True)
    token_a = world.node("node-a", bind=[world.a])
    (first,) = world.lease("node-a")
    world.clock.advance(NODE_TIMEOUT + 1)
    token_b = world.node("node-b", bind=[world.a])  # node-b is alive; node-a went silent
    report = world.dispatch.maintain()
    assert report["nodes_unavailable"] == 1
    # A reclaimed delivery waits out its backoff (1 s for the first retry) before it is visible.
    world.clock.advance(2)
    (second,) = world.lease("node-b")
    assert second.fence == first.fence + 1
    with pytest.raises(StaleLeaseError):
        world.dispatch.complete(
            "node-a",
            token_a,
            message_id=first.message_id,
            fence=first.fence,
            outcome="succeeded",
            output="late",
        )
    assert (
        world.dispatch.complete(
            "node-b",
            token_b,
            message_id=second.message_id,
            fence=second.fence,
            outcome="succeeded",
            output="owner",
        )
        == "completed"
    )
    assert world.assignment(mid)["payload"]["output"] == "owner"


def test_node_authentication_rejects_a_wrong_token(world: _World) -> None:
    world.mission()
    world.node("node-a", bind=[world.a])
    from agent_core.errors import AuthenticationError

    with pytest.raises(AuthenticationError):
        world.dispatch.lease("node-a", generate_node_token(), limit=1)


def test_scheduler_tick_runs_node_loss_maintenance(world: _World) -> None:
    world.node("node-a", bind=[world.a])
    world.clock.advance(NODE_TIMEOUT + 1)
    assert world.transport.node("node-a")["state"] == "active"
    world.container.mission_scheduler.tick(wait=True)
    assert world.transport.node("node-a")["state"] == "unavailable"


def test_same_node_old_fence_cannot_commit_after_release(world: _World) -> None:
    """The fence, not the owner, must refuse this case: the same node holds the message again.

    Owner checks alone would accept the old handle. A new lease increments the fence, so the
    earlier attempt's fence no longer matches.
    """
    mid = world.mission(idempotent=True)
    token = world.node("node-a", bind=[world.a])
    (old,) = world.lease("node-a")
    world.clock.advance(TRANSPORT_LEASE + 1)  # the first lease lapses
    (new,) = world.lease("node-a")  # the same node takes it again, under a new fence
    assert new.fence == old.fence + 1
    with pytest.raises(StaleLeaseError):
        world.dispatch.complete(
            "node-a",
            token,
            message_id=old.message_id,
            fence=old.fence,
            outcome="succeeded",
            output="old attempt",
        )
    assert world.assignment(mid)["state"] == OPEN
    assert (
        world.dispatch.complete(
            "node-a",
            token,
            message_id=new.message_id,
            fence=new.fence,
            outcome="succeeded",
            output="current attempt",
        )
        == "completed"
    )


def test_node_result_completes_the_mission_end_to_end(world: _World) -> None:
    mid = world.mission(idempotent=True)
    token = world.node("node-a", bind=[world.a])
    (delivery,) = world.lease("node-a")
    world.dispatch.complete(
        "node-a",
        token,
        message_id=delivery.message_id,
        fence=delivery.fence,
        outcome="succeeded",
        output="deployed by node-a",
    )
    # The mission advances from the committed result, through the same path as HTTP workers.
    world.container.missions.run(mid)
    assert world.container.missions.get(mid)["status"] == "completed"


def test_gated_delivery_cannot_change_the_assigned_agent(world: _World) -> None:
    mid, _ = world.gated_mission()
    assignment = world.assignment(mid)
    message = world.transport.get(assignment["request_id"])
    assert message is not None
    body = dict(message["body"])
    body["agent_id"] = world.b
    world.container.db.execute(
        "UPDATE transport_messages SET body_json = ? WHERE message_id = ?",
        (json.dumps(body), assignment["request_id"]),
    )
    world.node("node-b", bind=[world.b])

    assert world.lease("node-b") == []
    assert world.assignment(mid)["state"] == OPEN


def test_gated_delivery_cannot_change_its_invocation_definition(world: _World) -> None:
    mid, _ = world.gated_mission()
    assignment = world.assignment(mid)
    message = world.transport.get(assignment["request_id"])
    assert message is not None
    body = dict(message["body"])
    body["definition"] = dict(body["definition"])
    body["definition"]["payload"] = {"injected": True}
    world.container.db.execute(
        "UPDATE transport_messages SET body_json = ? WHERE message_id = ?",
        (json.dumps(body), assignment["request_id"]),
    )
    world.node("node-a", bind=[world.a])

    assert world.lease("node-a") == []
    assert world.assignment(mid)["state"] == OPEN


def test_gated_heartbeat_rechecks_durable_authorization(world: _World) -> None:
    mid, _ = world.gated_mission()
    assignment = world.assignment(mid)
    world.node("node-a", bind=[world.a])
    (delivery,) = world.lease("node-a")
    world.container.db.execute(
        "UPDATE mission_requests SET approval_binding_json = ? WHERE request_id = ?",
        ("{}", assignment["request_id"]),
    )

    with pytest.raises(ConflictError, match="no longer current or authorized"):
        world.dispatch.heartbeat(
            "node-a",
            world.tokens["node-a"],
            message_id=delivery.message_id,
            fence=delivery.fence,
        )
    assert world.assignment(mid)["state"] == OPEN


def test_gated_delivery_authorizes_in_an_independent_request_store(world: _World) -> None:
    mid, _ = world.gated_mission()
    independent = MissionRequestStore(
        world.container.db,
        clock=lambda: format_iso(world.clock.now()),
        lease_seconds=world.requests.lease_seconds,
    )
    dispatch = DistributedMissionDispatch(
        db=world.container.db,
        transport=world.transport,
        requests=independent,
    )
    token = world.node("node-independent", bind=[world.a])
    (delivery,) = dispatch.lease("node-independent", token)

    assert (
        dispatch.complete(
            "node-independent",
            token,
            message_id=delivery.message_id,
            fence=delivery.fence,
            outcome="succeeded",
            output="independent node completed",
        )
        == "completed"
    )
    assert world.assignment(mid)["state"] == COMPLETED
