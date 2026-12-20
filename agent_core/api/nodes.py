"""HTTP node transport REST API routes backed by SqlTransport / DistributedMissionDispatch."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..errors import AuthenticationError, NotFoundError, ValidationError
from .router import Request, Response, Router

if TYPE_CHECKING:
    from ..bootstrap import Container


def _require_str(body: dict[str, Any], field: str) -> str:
    val = body.get(field)
    if not isinstance(val, str) or not val.strip():
        raise ValidationError(f"{field} is required", details={"field": field})
    return val.strip()


def _require_int(body: dict[str, Any], field: str, *, minimum: int = 0) -> int:
    val = body.get(field)
    if isinstance(val, bool) or not isinstance(val, int) or val < minimum:
        raise ValidationError(
            f"{field} must be an integer >= {minimum}",
            details={"field": field},
        )
    return val


def _node_token(request: Request, body: dict[str, Any]) -> str:
    header = request.header("x-node-token") or ""
    if header.strip():
        return header.strip()
    token = body.get("token")
    if isinstance(token, str) and token.strip():
        return token.strip()
    raise AuthenticationError("node token is required")


def register_node_routes(
    router: Router,
    container: Container,
    *,
    require_service: Callable[[Any, str], Any],
    require_operator: Callable[[Container, Request], None],
) -> None:
    """Register ``/v1/nodes/*`` HTTP node transport routes."""

    def _distributed() -> Any:
        missions = require_service(container.missions, "missions")
        distributed = getattr(missions, "_distributed", None)
        return require_service(distributed, "distributed_dispatch")

    def _transport() -> Any:
        return _distributed().transport

    def register_node(request: Request) -> Response:
        require_operator(container, request)
        transport = _transport()
        body = request.json()
        node_id = _require_str(body, "node_id")
        token = _require_str(body, "token")
        capacity = _require_int(body, "capacity", minimum=0)
        agent_ids = body.get("agent_ids", [])
        if not isinstance(agent_ids, list) or any(
            not isinstance(agent_id, str) or not agent_id.strip() for agent_id in agent_ids
        ):
            raise ValidationError("agent_ids must be a list of non-empty strings")
        transport.register_node(node_id, token=token, capacity=capacity)
        for agent_id in dict.fromkeys(agent_ids):
            transport.bind_agent(node_id, agent_id.strip())
        return Response(
            status=201,
            body={"node_id": node_id, "capacity": capacity, "state": "active"},
        )

    def heartbeat_node(request: Request) -> Response:
        transport = _transport()
        body = request.json()
        node_id = _require_str(body, "node_id")
        token = _node_token(request, body)
        state = transport.heartbeat(node_id, token=token)
        return Response(status=200, body={"node_id": node_id, "state": state})

    def set_capacity(request: Request) -> Response:
        require_operator(container, request)
        transport = _transport()
        body = request.json()
        node_id = _require_str(body, "node_id")
        state = body.get("state")
        if state is not None:
            if not isinstance(state, str):
                raise ValidationError("state must be a string", details={"field": "state"})
            transport.set_node_state(node_id, state)
        capacity = body.get("capacity")
        if capacity is not None:
            if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 0:
                raise ValidationError("capacity must be an integer >= 0")
            with container.db.transaction() as conn:
                cur = conn.execute(
                    "UPDATE worker_nodes SET capacity = ? WHERE node_id = ?",
                    (capacity, node_id),
                )
                if cur.rowcount == 0:
                    raise NotFoundError("node not found")
        info = transport.node(node_id)
        if info is None:
            raise NotFoundError("node not found")
        return Response(status=200, body=info)

    def dispatch_work(request: Request) -> Response:
        transport = _transport()
        body = request.json()
        node_id = _require_str(body, "node_id")
        token = _node_token(request, body)
        distributed = _distributed()
        queue = str(body.get("queue") or distributed.queue)
        limit = _require_int(body, "limit", minimum=1) if "limit" in body else 1
        if queue == distributed.queue:
            deliveries = distributed.lease(node_id, token, limit=limit)
            leases = [
                {
                    "message_id": delivery.message_id,
                    "queue": queue,
                    "body": {
                        "mission_id": delivery.mission_id,
                        "step_id": delivery.step_id,
                        "request_id": delivery.request_id,
                        "agent_id": delivery.agent_id,
                        "idempotent": delivery.idempotent,
                        "idempotency_key": delivery.idempotency_key,
                        "payload": delivery.payload,
                        "definition": delivery.definition,
                    },
                    "fence": delivery.fence,
                    "owner": node_id,
                    "expires_at": delivery.expires_at,
                    "attempts": transport.get(delivery.message_id)["attempts"],
                }
                for delivery in deliveries
            ]
        else:
            # Generic queues remain available for broker integrations. Mission work always
            # uses the canonical dispatcher above, which enforces per-agent node binding.
            leases = [
                {
                    "message_id": lease.message_id,
                    "queue": lease.queue,
                    "body": lease.body,
                    "attempts": lease.attempts,
                    "fence": lease.fence,
                    "owner": lease.owner,
                    "expires_at": lease.expires_at,
                }
                for lease in transport.lease(queue, node_id, token=token, limit=limit)
            ]
        return Response(
            status=200,
            body={"delivery_semantics": "at_least_once", "leases": leases},
        )

    def ack_lease(request: Request) -> Response:
        transport = _transport()
        body = request.json()
        node_id = _require_str(body, "node_id")
        message_id = _require_str(body, "message_id")
        fence = _require_int(body, "fence", minimum=1)
        token = _node_token(request, body)
        distributed = _distributed()
        message = transport.get(message_id)
        if message is not None and message["queue"] == distributed.queue:
            expires_at = distributed.heartbeat(node_id, token, message_id=message_id, fence=fence)
        else:
            expires_at = transport.renew(message_id, node_id, token=token, fence=fence)
        return Response(
            status=200,
            body={
                "message_id": message_id,
                "fence": fence,
                "expires_at": expires_at,
                "acked": True,
            },
        )

    def renew_lease(request: Request) -> Response:
        transport = _transport()
        body = request.json()
        node_id = _require_str(body, "node_id")
        message_id = _require_str(body, "message_id")
        fence = _require_int(body, "fence", minimum=1)
        token = _node_token(request, body)
        distributed = _distributed()
        message = transport.get(message_id)
        if message is not None and message["queue"] == distributed.queue:
            expires_at = distributed.heartbeat(node_id, token, message_id=message_id, fence=fence)
        else:
            expires_at = transport.renew(message_id, node_id, token=token, fence=fence)
        return Response(
            status=200,
            body={"message_id": message_id, "fence": fence, "expires_at": expires_at},
        )

    def complete_lease(request: Request) -> Response:
        transport = _transport()
        body = request.json()
        node_id = _require_str(body, "node_id")
        message_id = _require_str(body, "message_id")
        fence = _require_int(body, "fence", minimum=1)
        token = _node_token(request, body)
        distributed = _distributed()
        message = transport.get(message_id)
        if message is not None and message["queue"] == distributed.queue:
            result = distributed.complete(
                node_id,
                token,
                message_id=message_id,
                fence=fence,
                outcome=str(body.get("outcome") or "succeeded"),
                output=str(body.get("output") or ""),
                error=str(body.get("error") or ""),
            )
        else:
            result = transport.complete(message_id, node_id, token=token, fence=fence)
        return Response(
            status=200,
            body={"message_id": message_id, "fence": fence, "result": result},
        )

    def fail_lease(request: Request) -> Response:
        transport = _transport()
        body = request.json()
        node_id = _require_str(body, "node_id")
        message_id = _require_str(body, "message_id")
        fence = _require_int(body, "fence", minimum=1)
        error = str(body.get("error") or "worker_failed")[:500]
        token = _node_token(request, body)
        distributed = _distributed()
        message = transport.get(message_id)
        if message is not None and message["queue"] == distributed.queue:
            result = distributed.fail(
                node_id, token, message_id=message_id, fence=fence, error=error
            )
        else:
            result = transport.nack(message_id, node_id, token=token, fence=fence, error=error)
        return Response(
            status=200,
            body={"message_id": message_id, "fence": fence, "result": result},
        )

    def disconnect_node(request: Request) -> Response:
        transport = _transport()
        body = request.json()
        node_id = _require_str(body, "node_id")
        token = _node_token(request, body)
        # Authenticate before draining
        transport.heartbeat(node_id, token=token)
        transport.set_node_state(node_id, "draining")
        return Response(status=200, body={"node_id": node_id, "state": "draining"})

    def nodes_health(request: Request) -> Response:
        require_operator(container, request)
        transport = _transport()
        queue = request.query_one("queue") or "missions"
        counts = transport.counts(queue)
        dead = transport.dead_letters(queue)
        return Response(
            status=200,
            body={
                "backend": "sqlite",
                "ready": True,
                "delivery_semantics": "at_least_once",
                "queue": queue,
                "counts": counts,
                "dead_letters_count": len(dead),
            },
        )

    router.add("POST", "/v1/nodes/register", register_node)
    router.add("POST", "/v1/nodes/heartbeat", heartbeat_node)
    router.add("POST", "/v1/nodes/capacity", set_capacity)
    router.add("POST", "/v1/nodes/dispatch", dispatch_work)
    router.add("POST", "/v1/nodes/ack", ack_lease)
    router.add("POST", "/v1/nodes/lease/renew", renew_lease)
    router.add("POST", "/v1/nodes/complete", complete_lease)
    router.add("POST", "/v1/nodes/fail", fail_lease)
    router.add("POST", "/v1/nodes/disconnect", disconnect_node)
    router.add("GET", "/v1/nodes/health", nodes_health)


__all__ = ["register_node_routes"]
