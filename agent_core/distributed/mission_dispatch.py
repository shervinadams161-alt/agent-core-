"""Mission step dispatch through the durable transport.

The mission assignment (``mission_requests``) stays the single source of truth for who holds
a step and what it reported. This module adds delivery to remote nodes on top of it:

* **Dispatch is atomic.** Opening an assignment and enqueueing its transport message happen in
  one ``BEGIN IMMEDIATE`` transaction. There is no assignment without a message, and no
  message for an assignment that was never opened.
* **Dedupe.** The transport message id is the assignment's ``request_id``. Re-dispatching the
  same open assignment enqueues nothing new.
* **Idempotency key.** ``idempotency_key`` is the assignment ``request_id``. It is stable across
  redelivery to another node, so an external system can deduplicate side effects. It is a key,
  not a guarantee: delivery is at-least-once for idempotent steps.
* **No duplicate execution of non-idempotent steps.** Those messages get ``max_attempts=1``.
  If the lease expires, the message dead-letters, and the assignment later expires to
  ``unknown outcome`` through the existing lease sweep. It is never redelivered.
* **Fencing.** A node completes, fails, or renews only with the current fence. A stale node's
  result never reaches the mission. A delivery whose assignment was already superseded is
  closed without running, so it is never handed to a node.
* **Node identity.** A node can lease only work for agents bound to it, inside the claim
  transaction (see :meth:`SqlTransport.bind_agent`).

Guarantee boundary: this is at-least-once delivery with fenced, single-commit results. It is
not exactly-once execution.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..errors import ConflictError, PermissionDeniedError, ValidationError
from ..multi_agent.requests import FAILED, KIND_ASSIGNMENT, OPEN, MissionRequestStore
from .transport import SqlTransport

MISSION_QUEUE = "mission.steps"


@dataclass(frozen=True, slots=True)
class Delivery:
    """One step delivered to a node. Carries only what the node is allowed to see."""

    message_id: str
    fence: int
    mission_id: str
    step_id: str
    request_id: str
    agent_id: str
    idempotent: bool
    idempotency_key: str
    payload: dict[str, Any]
    # The exact delegated input (including generated review/revision requests).  The
    # assignment remains the authority for ownership and reported output.
    definition: dict[str, Any]
    expires_at: str


class DistributedMissionDispatch:
    """Delivers open mission assignments to authenticated nodes through :class:`SqlTransport`."""

    def __init__(
        self,
        *,
        db: Any,
        transport: SqlTransport,
        requests: MissionRequestStore,
        queue: str = MISSION_QUEUE,
        node_timeout_seconds: float = 30.0,
    ) -> None:
        if node_timeout_seconds <= 0:
            raise ValidationError("node_timeout_seconds must be positive")
        self._db = db
        self._transport = transport
        self._requests = requests
        self._queue = queue
        self._node_timeout = node_timeout_seconds

    @property
    def transport(self) -> SqlTransport:
        return self._transport

    @property
    def queue(self) -> str:
        """Canonical mission-assignment queue used by scheduler and node API."""
        return self._queue

    # ------------------------------------------------------------------ dispatch
    def open_assignment(
        self,
        *,
        mission_id: str,
        step: Any,
        agent_id: str,
        actor: str,
        payload: dict[str, Any] | None,
        definition: dict[str, Any] | None = None,
        approval_id: str | None = None,
        approval_binding: dict[str, Any] | None = None,
        consumption_token: str | None = None,
    ) -> dict[str, Any]:
        """Open the assignment and enqueue its delivery in one transaction."""
        with self._db.transaction():
            assignment = self._requests.open_assignment(
                mission_id,
                step.step_id,
                agent_id,
                actor=actor,
                payload=payload,
                definition=definition,
                approval_id=approval_id,
                approval_binding=approval_binding,
                consumption_token=consumption_token,
            )
            if assignment["state"] == OPEN:
                self._enqueue(mission_id, step, assignment)
        return assignment

    def _enqueue(self, mission_id: str, step: Any, assignment: dict[str, Any]) -> None:
        from ..multi_agent.missions import serialize_step

        request_id = str(assignment["request_id"])
        body = {
            "mission_id": mission_id,
            "step_id": step.step_id,
            "request_id": request_id,
            "agent_id": str(assignment["agent_id"]),
            "idempotent": bool(step.idempotent),
            "idempotency_key": request_id,
            # Artifact references granted to this agent. Only nodes bound to the agent can lease
            # this message, so only they receive these references.
            "payload": dict(assignment.get("payload") or {}),
            "definition": serialize_step(step),
        }
        self._transport.enqueue(
            self._queue,
            body,
            message_id=request_id,
            # Non-idempotent work is never redelivered: one attempt, then dead-letter.
            max_attempts=None if step.idempotent else 1,
        )

    # ------------------------------------------------------------------ node operations
    def lease(
        self, node_id: str, token: str, *, limit: int = 1, global_limit: int | None = None
    ) -> list[Delivery]:
        """Lease deliveries for an authenticated node. Stale deliveries are closed, not returned."""
        leases = self._transport.lease(
            self._queue,
            node_id,
            token=token,
            limit=limit,
            global_limit=global_limit,
            require_binding=True,
        )
        deliveries: list[Delivery] = []
        for lease in leases:
            body = lease.body
            if self._is_current(body):
                deliveries.append(
                    Delivery(
                        message_id=lease.message_id,
                        fence=lease.fence,
                        mission_id=str(body["mission_id"]),
                        step_id=str(body["step_id"]),
                        request_id=str(body["request_id"]),
                        agent_id=str(body["agent_id"]),
                        idempotent=bool(body["idempotent"]),
                        idempotency_key=str(body["idempotency_key"]),
                        payload=dict(body.get("payload") or {}),
                        # Never deliver a legacy/incomplete message without its exact input.
                        # A missing definition is an integration error, not permission to invent
                        # or reconstruct a different review/revision request.
                        definition=dict(body["definition"]),
                        expires_at=lease.expires_at,
                    )
                )
            else:
                # The assignment was superseded (re-dispatched, completed, or expired). Close this
                # delivery under our own fence so it is never run.
                self._transport.complete(lease.message_id, node_id, token=token, fence=lease.fence)
        return deliveries

    def heartbeat(self, node_id: str, token: str, *, message_id: str, fence: int) -> str:
        """Renew the message lease and the assignment lease together, or neither."""
        with self._db.transaction():
            body = self._body(message_id)
            self._require_binding(node_id, body)
            if not self._is_current(body):
                raise ConflictError("delivery is no longer current or authorized")
            expires = self._transport.renew(message_id, node_id, token=token, fence=fence)
            self._requests.heartbeat(body["mission_id"], body["step_id"], agent_id=body["agent_id"])
        return expires

    def complete(
        self,
        node_id: str,
        token: str,
        *,
        message_id: str,
        fence: int,
        outcome: str,
        output: str = "",
        error: str = "",
    ) -> str:
        """Commit a worker result exactly once, under the current fence.

        Returns ``"completed"``, ``"duplicate"`` (same node and fence already committed), or
        ``"superseded"`` (the assignment moved on; the message is closed and nothing is written).
        """
        body = self._body(message_id)
        superseded = {"value": False}

        def apply() -> None:
            self._require_binding(node_id, body)
            if not self._is_current(body):
                superseded["value"] = True
                return
            self._requests.record_worker_result(
                body["mission_id"],
                body["step_id"],
                body["agent_id"],
                correlation_id=f"transport.{message_id}",
                outcome=outcome,
                output=output,
                error=error,
            )

        result = self._transport.complete(
            message_id, node_id, token=token, fence=fence, apply=apply
        )
        if superseded["value"]:
            return "superseded"
        return result

    def fail(self, node_id: str, token: str, *, message_id: str, fence: int, error: str) -> str:
        """Report a failed attempt without letting a stale/tampered delivery close work."""
        with self._db.transaction():
            body = self._body(message_id)
            self._require_binding(node_id, body)
            if not self._is_current(body):
                # Match completion's superseded behavior: close only the delivery,
                # never the assignment named by an untrusted message body.
                self._transport.complete(message_id, node_id, token=token, fence=fence)
                return "superseded"
            result = self._transport.nack(
                message_id, node_id, token=token, fence=fence, error=error
            )
            if result == "dead":
                assignment = self._requests.get(body["request_id"])
                if assignment["state"] == OPEN and assignment["kind"] == KIND_ASSIGNMENT:
                    self._requests.close_assignment(
                        assignment,
                        FAILED,
                        actor=f"node:{node_id}",
                        detail={"reason": "transport_exhausted", "error": error[:200]},
                    )
        return result

    # ------------------------------------------------------------------ maintenance
    def maintain(self) -> dict[str, int]:
        """Node-loss handling, run by the scheduler on each tick.

        Nodes with a stale heartbeat become unavailable, and their leases expire at once, so
        the work is reclaimed (or dead-lettered, for non-idempotent steps) without waiting for
        the lease to lapse.
        """
        unavailable = self._transport.mark_unavailable_nodes(older_than_seconds=self._node_timeout)
        reaped = self._transport.reap_expired(self._queue)
        return {"nodes_unavailable": len(unavailable), "messages_reaped": len(reaped)}

    # ------------------------------------------------------------------ helpers
    def _body(self, message_id: str) -> dict[str, Any]:
        message = self._transport.get(message_id)
        if message is None:
            raise ConflictError("delivery not found", details={"message_id": message_id})
        return dict(message["body"])

    def _require_binding(self, node_id: str, body: dict[str, Any]) -> None:
        if not self._transport.is_bound(node_id, str(body["agent_id"])):
            raise PermissionDeniedError(
                "node is not bound to this agent",
                details={"reason": "node_not_bound", "node_id": node_id},
            )

    def _assignment_authorized(self, body: dict[str, Any], assignment: dict[str, Any]) -> bool:
        definition = body.get("definition") or {}
        gated = bool(definition.get("requires_approval")) or bool(assignment.get("approval_id"))
        if not gated:
            return True
        return bool(
            self._requests._assignment_authorization_valid(
                assignment,
                mission_id=body["mission_id"],
                step_id=body["step_id"],
                agent_id=assignment["agent_id"],
                binding=None,
            )
        )

    def _is_current(self, body: dict[str, Any]) -> bool:
        """True only for the latest open, authorized, unmodified assignment delivery."""
        try:
            mission_id = body.get("mission_id")
            step_id = body.get("step_id")
            request_id = body.get("request_id")
            agent_id = body.get("agent_id")
            if not isinstance(mission_id, str) or not mission_id:
                return False
            if not isinstance(step_id, str) or not step_id:
                return False
            if not isinstance(request_id, str) or not request_id:
                return False
            if not isinstance(agent_id, str) or not agent_id:
                return False
            assignment = self._requests.latest_assignment(mission_id, step_id)
            if (
                assignment is None
                or assignment["request_id"] != request_id
                or assignment["state"] != OPEN
                or assignment["agent_id"] != agent_id
                or body.get("idempotency_key") != request_id
            ):
                return False
            definition = body.get("definition")
            if not isinstance(definition, dict) or definition.get("step_id") != step_id:
                return False
            if not self._requests.definition_matches(mission_id, step_id, definition):
                return False
            if not isinstance(body.get("idempotent"), bool) or body["idempotent"] != bool(
                definition.get("idempotent")
            ):
                return False
            if not self._requests._same_json(body.get("payload"), assignment.get("payload")):
                return False
            lease_until = assignment.get("lease_expires_at")
            if lease_until is not None and lease_until < self._requests._clock():
                return False
            return self._assignment_authorized(body, assignment)
        except (KeyError, TypeError, ValueError):
            # Corrupt or legacy-incomplete messages are closed, never executed.
            return False
