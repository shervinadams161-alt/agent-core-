from __future__ import annotations

import json
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from agent_core.api.server import ApiServer
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.distributed.interface import (
    InMemoryBrokerTransport,
    MessageTransport,
    create_transport,
)
from agent_core.distributed.transport import generate_node_token
from agent_core.errors import ConflictError


def _http_json(
    base_url: str,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers=req_headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw) if raw else {}


def _make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "db_path": tmp_path / "infra.sqlite3",
        "api_host": "127.0.0.1",
        "api_port": 0,
        "api_token": "test-bearer-token-123456",
        "operator_key": "test-operator-key-123456",
        "token_signing_secret": "test-signing-secret-1234567890",
        "distributed_dispatch_enabled": True,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_in_memory_broker_lifecycle_retries_dead_letter_and_shutdown() -> None:
    now = [1000.0]
    broker = create_transport(
        "in_memory",
        clock=lambda: now[0],
        lease_seconds=10.0,
        max_attempts=2,
        backoff_base_seconds=2.0,
    )
    assert isinstance(broker, MessageTransport)
    assert isinstance(broker, InMemoryBrokerTransport)
    broker.register_worker("node-a", capacity=1)
    broker.register_worker("node-b", capacity=1)

    # Dedupe by message_id and idempotency_key
    assert broker.publish("missions", {"step": 1}, message_id="m1", idempotency_key="ik-1") is True
    assert broker.publish("missions", {"step": 1}, message_id="m1", idempotency_key="ik-1") is False
    assert broker.publish("missions", {"step": 1}, message_id="m2", idempotency_key="ik-1") is False

    # Fault injection on publish
    broker.inject_publish_failure(True)
    with pytest.raises(RuntimeError, match="injected broker publish failure"):
        broker.publish("missions", {"step": 2}, message_id="m-fail")

    # Consume on node-a, verify capacity=1 blocks second claim
    leases_a = broker.consume("missions", "node-a", limit=2)
    assert len(leases_a) == 1
    meta = leases_a[0].metadata
    assert meta.delivery_semantics == "at_least_once"
    assert meta.attempts == 1
    assert meta.fence == 1

    # Nack triggers delayed retry
    assert broker.nack("m1", "node-a", fence=1, error="transient") == "retry"
    assert broker.consume("missions", "node-b") == []  # still in backoff window

    # Advance past backoff, lease on node-b with incremented fence
    now[0] += 5.0
    leases_b = broker.consume("missions", "node-b")
    assert len(leases_b) == 1
    assert leases_b[0].metadata.fence == 2
    assert leases_b[0].metadata.attempts == 2

    # Stale worker node-a cannot ack with old fence
    with pytest.raises(ConflictError):
        broker.ack("m1", "node-a", fence=1)

    # Exhaust attempts -> dead letter
    assert broker.nack("m1", "node-b", fence=2, error="fatal") == "dead"
    dead = broker.dead_letters("missions")
    assert len(dead) == 1
    assert dead[0]["message_id"] == "m1"

    # Publish & ack duplicate delivery check
    assert broker.publish("missions", {"step": 3}, message_id="m3") is True
    l3 = broker.consume("missions", "node-a")[0]
    assert broker.ack("m3", "node-a", fence=l3.metadata.fence) == "completed"
    assert broker.ack("m3", "node-a", fence=l3.metadata.fence) == "duplicate"

    # Graceful shutdown
    assert broker.health().ready is True
    broker.shutdown()
    assert broker.health().ready is False
    assert broker.health().shutting_down is True
    with pytest.raises(ConflictError):
        broker.publish("missions", {"step": 4}, message_id="m4")


def test_http_node_transport_endpoints_end_to_end() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        settings = _make_settings(Path(tmp))
        container = build_container(settings)
        server = ApiServer(container)
        server.start_background()
        try:
            base = f"http://127.0.0.1:{server.address[1]}"
            op_headers = {
                "Authorization": f"Bearer {settings.api_token}",
                "X-Operator-Key": settings.operator_key,
            }
            bearer_headers = {"Authorization": f"Bearer {settings.api_token}"}

            node_token = generate_node_token()
            # Unauthorized register rejected
            code, _ = _http_json(
                base,
                "POST",
                "/v1/nodes/register",
                body={"node_id": "worker-1", "token": node_token, "capacity": 2},
                headers=bearer_headers,
            )
            assert code == 401

            # Register node
            code, data = _http_json(
                base,
                "POST",
                "/v1/nodes/register",
                body={
                    "node_id": "worker-1",
                    "token": node_token,
                    "capacity": 2,
                    "agent_ids": ["agent-1"],
                },
                headers=op_headers,
            )
            assert code == 201
            assert data["state"] == "active"

            # Enqueue work into canonical SqlTransport
            assert container.missions is not None
            transport = container.missions._distributed.transport
            assert transport.is_bound("worker-1", "agent-1")
            transport.enqueue("missions", {"task": "t1"}, message_id="msg-http-1")

            node_headers = {**bearer_headers, "X-Node-Token": node_token}

            # Heartbeat
            code, data = _http_json(
                base,
                "POST",
                "/v1/nodes/heartbeat",
                body={"node_id": "worker-1"},
                headers=node_headers,
            )
            assert code == 200
            assert data["state"] == "active"

            # Update capacity
            code, data = _http_json(
                base,
                "POST",
                "/v1/nodes/capacity",
                body={"node_id": "worker-1", "capacity": 3},
                headers=op_headers,
            )
            assert code == 200
            assert data["capacity"] == 3

            # Dispatch (lease)
            code, data = _http_json(
                base,
                "POST",
                "/v1/nodes/dispatch",
                body={"node_id": "worker-1", "queue": "missions", "limit": 1},
                headers=node_headers,
            )
            assert code == 200
            assert data["delivery_semantics"] == "at_least_once"
            assert len(data["leases"]) == 1
            lease = data["leases"][0]
            assert lease["message_id"] == "msg-http-1"
            fence = lease["fence"]

            # Ack & Renew
            code, data = _http_json(
                base,
                "POST",
                "/v1/nodes/ack",
                body={"node_id": "worker-1", "message_id": "msg-http-1", "fence": fence},
                headers=node_headers,
            )
            assert code == 200
            assert data["acked"] is True

            code, data = _http_json(
                base,
                "POST",
                "/v1/nodes/lease/renew",
                body={"node_id": "worker-1", "message_id": "msg-http-1", "fence": fence},
                headers=node_headers,
            )
            assert code == 200

            # Stale fence fails
            code, _ = _http_json(
                base,
                "POST",
                "/v1/nodes/complete",
                body={"node_id": "worker-1", "message_id": "msg-http-1", "fence": fence + 99},
                headers=node_headers,
            )
            assert code == 409

            # Complete & duplicate complete
            code, data = _http_json(
                base,
                "POST",
                "/v1/nodes/complete",
                body={"node_id": "worker-1", "message_id": "msg-http-1", "fence": fence},
                headers=node_headers,
            )
            assert code == 200
            assert data["result"] == "completed"

            code, data = _http_json(
                base,
                "POST",
                "/v1/nodes/complete",
                body={"node_id": "worker-1", "message_id": "msg-http-1", "fence": fence},
                headers=node_headers,
            )
            assert code == 200
            assert data["result"] == "duplicate"

            # Disconnect
            code, data = _http_json(
                base,
                "POST",
                "/v1/nodes/disconnect",
                body={"node_id": "worker-1"},
                headers=node_headers,
            )
            assert code == 200
            assert data["state"] == "draining"

            # Health
            code, data = _http_json(
                base,
                "GET",
                "/v1/nodes/health?queue=missions",
                headers=op_headers,
            )
            assert code == 200
            assert data["ready"] is True
            assert data["counts"].get("done") == 1
        finally:
            server.close()
