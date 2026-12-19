"""Multi-process tests: mission deliveries executed by independent worker-node processes.

Each node is a separate OS process with its own SQLite connection to the shared database. The
guarantees under test (single lease, fencing, single commit, binding, no redelivery of
non-idempotent work) are enforced by the database, not by in-process state.

Synchronisation is by observable events: a process exiting, a process printing that it holds a
lease, or the database reaching a state. Lease expiry is the intended behaviour under test, not a
timing assumption.
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.distributed import generate_node_token
from agent_core.multi_agent import DelegatedStep
from agent_core.multi_agent.requests import COMPLETED, EXPIRED, OPEN

from .mission_harness import wait_until

ROOT = Path(__file__).resolve().parents[2]
QUEUE = "mission.steps"

# Each node process: lease one delivery at a time and act on it according to its mode.
#   normal : complete the delivery
#   crash  : exit while holding the lease (no ack, no nack)
#   slow   : hold the lease past its expiry, then try to complete it
NODE = r"""
import json, os, sys, time
from datetime import UTC, datetime
sys.path.insert(0, sys.argv[1])
from agent_core.clock import format_iso
from agent_core.distributed.mission_dispatch import DistributedMissionDispatch
from agent_core.distributed.transport import SqlTransport, StaleLeaseError
from agent_core.multi_agent.requests import MissionRequestStore
from agent_core.persistence.database import SqliteDatabase

db_path, node, token, mode, lease_s, queue = sys.argv[2:8]
lease_s = float(lease_s)
db = SqliteDatabase(db_path)
transport = SqlTransport(
    db, lease_seconds=lease_s, max_attempts=3, backoff_base_seconds=0.05, backoff_cap_seconds=0.2
)
requests = MissionRequestStore(
    db, ttl_seconds=3600, clock=lambda: format_iso(datetime.now(UTC)), lease_seconds=60
)
dispatch = DistributedMissionDispatch(db=db, transport=transport, requests=requests, queue=queue)
completed, stale, fences = 0, 0, []
while True:
    if not transport.counts(queue).keys() & {"ready", "leased"}:
        break  # nothing left to deliver, and nothing held
    deliveries = dispatch.lease(node, token, limit=1)
    if not deliveries:
        time.sleep(0.02)  # bounded poll for the next ready delivery
        continue
    d = deliveries[0]
    fences.append(d.fence)
    if mode == "crash":
        os._exit(3)  # die while holding the lease
    if mode == "slow":
        print(json.dumps({"leased": d.message_id}), flush=True)
        time.sleep(lease_s * 3)  # outlive the lease on purpose
    try:
        dispatch.complete(
            node, token, message_id=d.message_id, fence=d.fence,
            outcome="succeeded", output=f"by {node} fence {d.fence}",
        )
        completed += 1
    except StaleLeaseError:
        stale += 1
print(json.dumps({"node": node, "completed": completed, "stale": stale, "fences": fences}))
"""


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return env


class _Fleet:
    """A container on a shared database, with worker nodes registered and bound to one agent."""

    def __init__(self, settings: Settings, *, idempotent: bool, gated: bool = False) -> None:
        self.container = build_container(settings, env={})
        self.db_path = settings.db_path
        self.dispatch = self.container.missions.distributed
        self.transport = self.dispatch.transport
        self.requests = self.container.mission_requests
        self.idempotent = idempotent
        self.gated = gated
        self.agent = self.container.agents.register(
            RegisterAgentRequest(name="remote-worker", capabilities=["deploy"])
        ).id
        self.tokens: dict[str, str] = {}

    def node(self, node_id: str, *, capacity: int = 1) -> str:
        token = generate_node_token()
        self.tokens[node_id] = token
        self.transport.register_node(node_id, token=token, capacity=capacity)
        self.transport.bind_agent(node_id, self.agent)
        return token

    def mission(self) -> str:
        mid = self.container.missions.create(
            [
                DelegatedStep(
                    step_id="s",
                    required_capability="deploy",
                    idempotent=self.idempotent,
                    requires_approval=self.gated,
                )
            ],
            trace_id="process",
        )
        self.container.missions.run(mid)
        if self.gated:
            approval = self.container.approvals.list()[0]
            self.container.approvals.decide(approval.id, approve=True, actor="operator")
            self.container.missions.run(mid)
        return mid

    def assignment(self, mid: str) -> dict[str, Any]:
        found = self.requests.latest_assignment(mid, "s")
        assert found is not None
        return found

    def close(self) -> None:
        self.container.close()


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    base = Settings(
        db_path=str(tmp_path / "shared.db"),
        api_host="127.0.0.1",
        api_port=0,
        api_token="test-token",
        operator_key="test-operator-key",
        log_level="ERROR",
        model_provider="mock",
        model="mock-fast",
        distributed_dispatch_enabled=True,
    )
    return dataclasses.replace(base, **overrides)


def _spawn(fleet_db: str, node: str, token: str, mode: str, lease: float) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", NODE, str(ROOT), fleet_db, node, token, mode, str(lease), QUEUE],
        cwd=str(ROOT),
        env=_env(),
        stdout=subprocess.PIPE,
        text=True,
    )


def _result(proc: subprocess.Popen[str]) -> dict[str, Any]:
    out, _ = proc.communicate(timeout=120)
    assert proc.returncode == 0, out
    return json.loads(out.strip().splitlines()[-1])


def test_crashed_idempotent_holder_is_redelivered_and_committed_once(tmp_path: Path) -> None:
    fleet = _Fleet(_settings(tmp_path, distributed_lease_seconds=1.5), idempotent=True)
    try:
        crash_token = fleet.node("node-crash")
        healthy = {n: fleet.node(n) for n in ("node-1", "node-2")}
        mid = fleet.mission()
        request_id = fleet.assignment(mid)["request_id"]

        # The crashing node leases the delivery and exits without acknowledging anything.
        crash = _spawn(fleet.db_path, "node-crash", crash_token, "crash", 1.5)
        assert crash.wait(timeout=60) == 3

        # Two healthy nodes race for the reclaimed delivery once its lease lapses.
        procs = [_spawn(fleet.db_path, n, t, "normal", 1.5) for n, t in healthy.items()]
        results = [_result(p) for p in procs]

        assert sum(r["completed"] for r in results) == 1
        assert sum(r["stale"] for r in results) == 0
        message = fleet.transport.get(request_id)
        assert message is not None and message["state"] == "done"
        assert message["fence"] == 2  # the crashed holder's fence was 1
        assignment = fleet.assignment(mid)
        assert assignment["state"] == COMPLETED
        assert assignment["payload"]["output"].endswith("fence 2")
    finally:
        fleet.close()


def test_crashed_non_idempotent_holder_is_never_redelivered(tmp_path: Path) -> None:
    fleet = _Fleet(
        _settings(tmp_path, distributed_lease_seconds=1.5, mission_worker_lease_seconds=2),
        idempotent=False,
    )
    try:
        crash_token = fleet.node("node-crash")
        healthy_token = fleet.node("node-1")
        mid = fleet.mission()
        request_id = fleet.assignment(mid)["request_id"]

        crash = _spawn(fleet.db_path, "node-crash", crash_token, "crash", 1.5)
        assert crash.wait(timeout=60) == 3

        # The single attempt is gone: the delivery dead-letters and nobody else may run it.
        healthy = _spawn(fleet.db_path, "node-1", healthy_token, "normal", 1.5)
        result = _result(healthy)
        assert result["completed"] == 0
        message = fleet.transport.get(request_id)
        assert message is not None and message["state"] == "dead"

        # The assignment lease lapses and the mission records an unknown outcome, not a retry.
        def expired() -> bool:
            fleet.requests.expire_overdue_leases()
            return fleet.assignment(mid)["state"] == EXPIRED

        wait_until(expired, what="the assignment lease to lapse", timeout=30)
        assert fleet.requests.count_expired(mid, "s") == 1
    finally:
        fleet.close()


def test_concurrent_nodes_commit_each_assignment_exactly_once(tmp_path: Path) -> None:
    fleet = _Fleet(_settings(tmp_path, distributed_lease_seconds=30), idempotent=True)
    try:
        tokens = {n: fleet.node(n, capacity=1) for n in ("node-1", "node-2", "node-3")}
        mids = [fleet.mission() for _ in range(4)]
        request_ids = [fleet.assignment(m)["request_id"] for m in mids]
        procs = [_spawn(fleet.db_path, n, t, "normal", 30) for n, t in tokens.items()]
        results = [_result(p) for p in procs]

        # Every delivery is completed by exactly one node, with no stale attempts.
        assert sum(r["completed"] for r in results) == len(mids)
        assert sum(r["stale"] for r in results) == 0
        for mid, request_id in zip(mids, request_ids, strict=True):
            assert fleet.assignment(mid)["state"] == COMPLETED
            message = fleet.transport.get(request_id)
            assert message is not None and message["state"] == "done"
            assert message["fence"] == 1  # never redelivered
    finally:
        fleet.close()


def test_slow_holder_past_its_lease_cannot_commit(tmp_path: Path) -> None:
    fleet = _Fleet(_settings(tmp_path, distributed_lease_seconds=1.5), idempotent=True)
    try:
        slow_token = fleet.node("node-slow")
        healthy_token = fleet.node("node-1")
        mid = fleet.mission()
        request_id = fleet.assignment(mid)["request_id"]

        slow = _spawn(fleet.db_path, "node-slow", slow_token, "slow", 1.5)
        # The slow node reports that it holds the delivery before anyone else can see it.
        first = json.loads(slow.stdout.readline())  # type: ignore[union-attr]
        assert first == {"leased": request_id}

        # The healthy node takes over once the slow node's lease lapses.
        healthy = _spawn(fleet.db_path, "node-1", healthy_token, "normal", 1.5)
        healthy_result = _result(healthy)
        slow_result = _result(slow)

        assert healthy_result["completed"] == 1
        # The slow node tried to commit after losing the lease. The fence refused it.
        assert slow_result["completed"] == 0
        assert slow_result["stale"] == 1
        assignment = fleet.assignment(mid)
        assert assignment["state"] == COMPLETED
        assert assignment["payload"]["output"].endswith("fence 2")
        assert assignment["state"] != OPEN
    finally:
        fleet.close()


def test_gated_assignment_survives_container_restart(tmp_path: Path) -> None:
    settings = _settings(tmp_path, distributed_lease_seconds=30)
    fleet = _Fleet(settings, idempotent=True, gated=True)
    token = fleet.node("node-restart")
    mid = fleet.mission()
    request_id = fleet.assignment(mid)["request_id"]
    fleet.close()

    restarted = build_container(settings, env={})
    try:
        dispatch = restarted.missions.distributed
        (delivery,) = dispatch.lease("node-restart", token)
        assert delivery.request_id == request_id
        assert (
            dispatch.complete(
                "node-restart",
                token,
                message_id=delivery.message_id,
                fence=delivery.fence,
                outcome="succeeded",
                output="after restart",
            )
            == "completed"
        )
        assignment = restarted.mission_requests.latest_assignment(mid, "s")
        assert assignment is not None and assignment["state"] == COMPLETED
    finally:
        restarted.close()


def test_gated_delivery_completes_in_an_independent_node_process(tmp_path: Path) -> None:
    fleet = _Fleet(_settings(tmp_path, distributed_lease_seconds=30), idempotent=True, gated=True)
    try:
        token = fleet.node("node-gated")
        mid = fleet.mission()
        request_id = fleet.assignment(mid)["request_id"]
        proc = _spawn(fleet.db_path, "node-gated", token, "normal", 30)
        result = _result(proc)

        assert result["completed"] == 1
        assert fleet.assignment(mid)["state"] == COMPLETED
        message = fleet.transport.get(request_id)
        assert message is not None and message["state"] == "done"
    finally:
        fleet.close()
