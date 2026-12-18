"""Unit tests for the distributed work transport (fencing, capacity, dedupe, retries)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from agent_core.clock import ManualClock
from agent_core.distributed import SqlTransport, StaleLeaseError, generate_node_token
from agent_core.errors import AuthenticationError, NotFoundError, ValidationError
from agent_core.persistence import migrations
from agent_core.persistence.database import SqliteDatabase

QUEUE = "missions"


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(datetime(2026, 12, 17, 12, 0, tzinfo=UTC))


@pytest.fixture
def db(tmp_path):
    handle = SqliteDatabase(tmp_path / "transport.db")
    migrations.apply_migrations(handle)
    yield handle
    handle.close()


def _transport(db, clock, **kwargs) -> SqlTransport:
    return SqlTransport(db, clock=clock, lease_seconds=10, **kwargs)


def _node(transport: SqlTransport, node_id: str, capacity: int = 1) -> str:
    token = generate_node_token()
    transport.register_node(node_id, token=token, capacity=capacity)
    return token


def test_enqueue_is_deduplicated_by_message_id(db, clock):
    t = _transport(db, clock)
    assert t.enqueue(QUEUE, {"n": 1}, message_id="m-1") is True
    assert t.enqueue(QUEUE, {"n": 1}, message_id="m-1") is False
    assert t.counts(QUEUE) == {"ready": 1}


def test_lease_requires_authenticated_node(db, clock):
    t = _transport(db, clock)
    token = _node(t, "node-a")
    t.enqueue(QUEUE, {}, message_id="m-1")
    with pytest.raises(AuthenticationError):
        t.lease(QUEUE, "node-a", token="x" * 40)
    with pytest.raises(AuthenticationError):
        t.lease(QUEUE, "node-unknown", token=token)
    assert t.lease(QUEUE, "node-a", token=token)[0].message_id == "m-1"


def test_node_capacity_is_enforced_across_leases(db, clock):
    t = _transport(db, clock)
    token = _node(t, "node-a", capacity=1)
    for i in range(3):
        t.enqueue(QUEUE, {"i": i}, message_id=f"m-{i}")
    first = t.lease(QUEUE, "node-a", token=token, limit=3)
    assert len(first) == 1
    assert t.lease(QUEUE, "node-a", token=token, limit=3) == []


def test_global_limit_is_shared_by_all_nodes(db, clock):
    t = _transport(db, clock)
    tok_a = _node(t, "node-a", capacity=5)
    tok_b = _node(t, "node-b", capacity=5)
    for i in range(5):
        t.enqueue(QUEUE, {}, message_id=f"m-{i}")
    got_a = t.lease(QUEUE, "node-a", token=tok_a, limit=5, global_limit=2)
    got_b = t.lease(QUEUE, "node-b", token=tok_b, limit=5, global_limit=2)
    assert len(got_a) == 2
    assert got_b == []


def test_draining_node_receives_no_new_work(db, clock):
    t = _transport(db, clock)
    token = _node(t, "node-a", capacity=2)
    t.enqueue(QUEUE, {}, message_id="m-1")
    t.set_node_state("node-a", "draining")
    assert t.lease(QUEUE, "node-a", token=token) == []
    t.set_node_state("node-a", "active")
    assert len(t.lease(QUEUE, "node-a", token=token)) == 1


def test_stale_holder_cannot_commit_after_lease_expiry(db, clock):
    t = _transport(db, clock)
    tok_a = _node(t, "node-a")
    tok_b = _node(t, "node-b")
    t.enqueue(QUEUE, {}, message_id="m-1")
    old = t.lease(QUEUE, "node-a", token=tok_a)[0]

    clock.advance(11)  # node-a's lease has expired
    clock.advance(1)  # the reclaimed message waits out its 1s retry backoff
    new = t.lease(QUEUE, "node-b", token=tok_b)[0]
    assert new.fence == old.fence + 1

    writes: list[str] = []
    with pytest.raises(StaleLeaseError):
        t.complete(
            "m-1",
            "node-a",
            token=tok_a,
            fence=old.fence,
            apply=lambda: writes.append("stale"),
        )
    assert writes == []  # the stale holder's write never ran

    assert (
        t.complete(
            "m-1", "node-b", token=tok_b, fence=new.fence, apply=lambda: writes.append("fresh")
        )
        == "completed"
    )
    assert writes == ["fresh"]
    assert t.get("m-1")["state"] == "done"


def test_duplicate_completion_does_not_reapply(db, clock):
    t = _transport(db, clock)
    token = _node(t, "node-a")
    t.enqueue(QUEUE, {}, message_id="m-1")
    lease = t.lease(QUEUE, "node-a", token=token)[0]
    writes: list[int] = []
    assert (
        t.complete("m-1", "node-a", token=token, fence=lease.fence, apply=lambda: writes.append(1))
        == "completed"
    )
    assert (
        t.complete("m-1", "node-a", token=token, fence=lease.fence, apply=lambda: writes.append(1))
        == "duplicate"
    )
    assert writes == [1]


def test_failed_apply_rolls_back_completion(db, clock):
    t = _transport(db, clock)
    token = _node(t, "node-a")
    t.enqueue(QUEUE, {}, message_id="m-1")
    lease = t.lease(QUEUE, "node-a", token=token)[0]

    def boom() -> None:
        raise RuntimeError("result write failed")

    with pytest.raises(RuntimeError):
        t.complete("m-1", "node-a", token=token, fence=lease.fence, apply=boom)
    # The message is still leased to node-a; a retry can complete it.
    assert t.get("m-1")["state"] == "leased"
    assert t.complete("m-1", "node-a", token=token, fence=lease.fence) == "completed"


def test_nack_retries_with_backoff_then_dead_letters(db, clock):
    t = _transport(db, clock, max_attempts=2, backoff_base_seconds=4, backoff_cap_seconds=60)
    token = _node(t, "node-a")
    t.enqueue(QUEUE, {"job": "x"}, message_id="m-1")

    first = t.lease(QUEUE, "node-a", token=token)[0]
    assert t.nack("m-1", "node-a", token=token, fence=first.fence, error="boom") == "retry"

    # Backoff: not visible for 4 seconds.
    assert t.lease(QUEUE, "node-a", token=token) == []
    clock.advance(4)
    second = t.lease(QUEUE, "node-a", token=token)[0]
    assert second.attempts == 2

    assert t.nack("m-1", "node-a", token=token, fence=second.fence, error="boom 2") == "dead"
    assert t.counts(QUEUE) == {"dead": 1}
    dead = t.dead_letters(QUEUE)
    assert [row["message_id"] for row in dead] == ["m-1"]
    assert dead[0]["last_error"] == "boom 2"


def test_expired_attempts_retry_then_dead_letter(db, clock):
    t = _transport(db, clock, max_attempts=1)
    token = _node(t, "node-a")
    t.enqueue(QUEUE, {}, message_id="m-1")
    t.lease(QUEUE, "node-a", token=token)
    clock.advance(11)
    assert t.reap_expired(QUEUE) == ["m-1"]
    assert t.counts(QUEUE) == {"dead": 1}


def test_renew_extends_live_lease_and_refuses_lost_lease(db, clock):
    t = _transport(db, clock)
    token = _node(t, "node-a")
    t.enqueue(QUEUE, {}, message_id="m-1")
    lease = t.lease(QUEUE, "node-a", token=token)[0]
    clock.advance(8)
    t.renew("m-1", "node-a", token=token, fence=lease.fence)
    clock.advance(8)  # 16s after the grant, but renewed at 8s, so still live
    assert t.complete("m-1", "node-a", token=token, fence=lease.fence) == "completed"

    t.enqueue(QUEUE, {}, message_id="m-2")
    lease2 = t.lease(QUEUE, "node-a", token=token)[0]
    clock.advance(11)
    with pytest.raises(StaleLeaseError):
        t.renew("m-2", "node-a", token=token, fence=lease2.fence)


def test_unavailable_node_work_is_redistributed(db, clock):
    t = _transport(db, clock)
    tok_a = _node(t, "node-a")
    tok_b = _node(t, "node-b")
    t.enqueue(QUEUE, {}, message_id="m-1")
    lost = t.lease(QUEUE, "node-a", token=tok_a)[0]

    clock.advance(30)
    assert t.heartbeat("node-b", token=tok_b) == "active"  # node-b is alive
    assert t.mark_unavailable_nodes(older_than_seconds=20) == ["node-a"]
    assert t.node("node-a")["state"] == "unavailable"

    # node-a's lease is expired immediately (not after its 10s lease), so the work moves on
    # once the 1s retry backoff has passed.
    clock.advance(1)
    t_b = t.lease(QUEUE, "node-b", token=tok_b)
    assert [lease.message_id for lease in t_b] == ["m-1"]
    with pytest.raises(StaleLeaseError):
        t.complete("m-1", "node-a", token=tok_a, fence=lost.fence)


def test_unavailable_node_returns_to_service_on_heartbeat(db, clock):
    t = _transport(db, clock)
    token = _node(t, "node-a")
    clock.advance(30)
    t.mark_unavailable_nodes(older_than_seconds=20)
    assert t.heartbeat("node-a", token=token) == "active"


def test_retired_node_cannot_heartbeat(db, clock):
    t = _transport(db, clock)
    token = _node(t, "node-a")
    t.set_node_state("node-a", "retired")
    with pytest.raises(StaleLeaseError):
        t.heartbeat("node-a", token=token)


def test_node_token_rotation_invalidates_old_token(db, clock):
    t = _transport(db, clock)
    old = _node(t, "node-a")
    _node(t, "node-a")  # rotate
    with pytest.raises(AuthenticationError):
        t.heartbeat("node-a", token=old)


def test_state_survives_restart(tmp_path, clock):
    path = tmp_path / "restart.db"
    db = SqliteDatabase(path)
    migrations.apply_migrations(db)
    t = _transport(db, clock)
    token = _node(t, "node-a")
    t.enqueue(QUEUE, {"k": 1}, message_id="m-1")
    lease = t.lease(QUEUE, "node-a", token=token)[0]
    db.close()

    reopened = SqliteDatabase(path)
    t2 = _transport(reopened, clock)
    assert t2.get("m-1")["state"] == "leased"
    assert t2.complete("m-1", "node-a", token=token, fence=lease.fence) == "completed"
    reopened.close()


def test_validation_and_not_found(db, clock):
    t = _transport(db, clock)
    with pytest.raises(ValidationError):
        t.enqueue("", {}, message_id="m-1")
    with pytest.raises(ValidationError):
        t.enqueue(QUEUE, {"f": object()}, message_id="m-1")
    with pytest.raises(ValidationError):
        t.register_node("node-a", token="short", capacity=1)
    token = _node(t, "node-a")
    with pytest.raises(NotFoundError):
        t.complete("missing", "node-a", token=token, fence=1)
