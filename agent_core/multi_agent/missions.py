"""External-worker missions: the Supervisor dispatches, workers report over HTTP.

The Supervisor never runs a worker's tool here. ``dispatch`` records an assignment in
the durable request store and raises :class:`AwaitingWorker`, which parks the step as
WAITING. Worker reports (result, clarification, handoff) are stored as requests.
The Supervisor applies them only when the mission is resumed (``run``), so mission
state is written from one place.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ..agents.service import RegisterAgentRequest
from ..clock import format_iso
from ..errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from ..events.contracts import Event, EventType
from ..memory.permissions import MemoryActor
from ..observability.mission_metrics import MissionMetrics
from ..persistence.database import SqliteDatabase
from .approval_gate import DelegationApprovalGate
from .contracts import AwaitingWorker, DelegatedStep, TerminalDelegationError
from .decision import DecisionPolicy, parse_report
from .durable import Mission, MissionStatus, MissionStore, StaleMissionVersion, canonical_json
from .requests import (
    ACCEPTED,
    ANSWERED,
    CANCELLED,
    COMPLETED,
    EXPIRED,
    FAILED,
    HANDED_OFF,
    KIND_ASSIGNMENT,
    KIND_CLARIFICATION,
    OPEN,
    MissionRequestStore,
)
from .schedule import enqueue, shift

UNKNOWN_OUTCOME = "unknown_outcome"
MAX_STEPS = 50


def serialize_step(step: DelegatedStep) -> dict[str, Any]:
    return {
        "step_id": step.step_id,
        "required_capability": step.required_capability,
        "payload": dict(step.payload),
        "allowed_handoffs": list(step.allowed_handoffs),
        "required_tool": step.required_tool,
        "depends_on": list(step.depends_on),
        "idempotent": bool(step.idempotent),
        "requires_approval": bool(step.requires_approval),
        "deadline_seconds": step.deadline_seconds,
        "model_policy": dict(step.model_policy) if step.model_policy is not None else None,
    }


def deserialize_step(data: dict[str, Any]) -> DelegatedStep:
    return DelegatedStep(
        step_id=data["step_id"],
        required_capability=data["required_capability"],
        payload=data.get("payload") or {},
        allowed_handoffs=tuple(data.get("allowed_handoffs") or ()),
        required_tool=data.get("required_tool"),
        depends_on=tuple(data.get("depends_on") or ()),
        idempotent=bool(data.get("idempotent", False)),
        requires_approval=bool(data.get("requires_approval", False)),
        deadline_seconds=data.get("deadline_seconds"),
        model_policy=data.get("model_policy"),
    )


@dataclass(frozen=True, slots=True)
class DispatchView:
    """What the Supervisor is allowed to know about a dispatched step."""

    step_id: str
    assignment_state: str | None


_RUN_ATTEMPTS = 3


class MissionDispatch:
    """The Supervisor-side executor for one mission run.

    Called once per reserved attempt. It never invokes worker code. It either
    returns a worker-reported output, raises a terminal error for a worker-reported
    failure or an unsafe state, or raises :class:`AwaitingWorker` to park the step.
    """

    def __init__(
        self,
        *,
        mission_id: str,
        requests: MissionRequestStore,
        registry: Any,
        steps: dict[str, DelegatedStep],
        actor: str = "supervisor",
        max_redispatch: int = 0,
        share: Callable[[Sequence[str], str], list[dict[str, Any]]] | None = None,
        distributed: Any | None = None,
        metrics: Any | None = None,
    ) -> None:
        self._m = MissionMetrics(metrics)
        self._mission_id = mission_id
        self._requests = requests
        self._registry = registry
        self._steps = steps
        self._actor = actor
        self._max_redispatch = max_redispatch
        # Grants read access to artifacts for a worker before it is dispatched.
        self._share = share
        # When set, opening an assignment also enqueues its delivery to a node, atomically.
        self._distributed = distributed

    def _open(self, step_id: str, agent_id: str, payload: dict[str, Any] | None) -> dict[str, Any]:
        if self._distributed is None:
            return self._requests.open_assignment(
                self._mission_id, step_id, agent_id, actor=self._actor, payload=payload
            )
        return self._distributed.open_assignment(
            mission_id=self._mission_id,
            step=self._steps[step_id],
            agent_id=agent_id,
            actor=self._actor,
            payload=payload,
        )

    def _grant_inputs(self, payload: Any, agent_id: str) -> dict[str, Any]:
        """Grant ``agent_id`` read access to the payload's artifacts and return their references.

        Runs before the assignment is written. A grant that fails stops the dispatch, so the
        worker is never given a reference it cannot read.
        """
        ids = (
            [str(ref) for ref in (payload.get("artifact_refs") or ())]
            if isinstance(payload, Mapping)
            else []
        )
        if not ids or self._share is None:
            return {}
        try:
            references = self._share(ids, agent_id)
        except (NotFoundError, ConflictError, PermissionDeniedError, ValidationError) as exc:
            raise TerminalDelegationError(
                "an input artifact is unavailable to this worker", code="artifact_unavailable"
            ) from exc
        return {"artifact_refs": ids, "artifact_references": references}

    @staticmethod
    def _inherited_inputs(assignment: dict[str, Any]) -> dict[str, Any]:
        """The artifact inputs a handed-off or re-dispatched step was started with."""
        prior = assignment.get("payload") or {}
        return {"artifact_refs": list(prior.get("artifact_refs") or ())}

    # Used by the Supervisor to skip a second approval check for a dispatched step.
    def dispatched(self, step_id: str) -> bool:
        return self._requests.latest_assignment(self._mission_id, step_id) is not None

    def __call__(self, candidate: Any, step_id: str, payload: Any) -> Any:
        agent_id = candidate.agent_id  # the executor receives the AgentProfile
        mid = self._mission_id
        req = self._requests
        step = self._steps[step_id]
        assignment = req.latest_assignment(mid, step_id)
        if assignment is None:
            grant = self._grant_inputs(payload, agent_id)
            self._open(step_id, agent_id, grant)
            raise AwaitingWorker(agent_id, "assigned")
        state = assignment["state"]
        if state == COMPLETED:
            output = str(assignment["payload"].get("output", ""))
            # A worker that reports a structured SpecialistReport contributes evidence.
            return parse_report(output) or output
        if state == FAILED:
            raise TerminalDelegationError(
                str(assignment["payload"].get("error") or "worker reported failure"),
                code="worker_reported_failure",
            )
        if state == EXPIRED:
            # The worker may have acted before its lease lapsed. A non-idempotent step is
            # never re-run: its outcome is unknown and goes to reconciliation. An idempotent
            # step is re-dispatched, with the same idempotency key, to another worker, up to
            # max_redispatch times. That is safe only if the worker enforces the key.
            if not step.idempotent:
                raise TerminalDelegationError(
                    "assignment expired without a result", code=UNKNOWN_OUTCOME
                )
            if self._requests.count_expired(mid, step_id) > self._max_redispatch:
                raise TerminalDelegationError(
                    "assignment expired and the re-dispatch limit was reached",
                    code="assignment_expired",
                )
            expired_agent = str(assignment["agent_id"])
            if agent_id != expired_agent:
                # This attempt already holds a slot on the candidate it was given. Choosing a
                # second recipient would count that slot as busy and find nobody.
                recipient: str | None = agent_id
            else:
                recipient = self._choose_recipient(step.required_capability, {expired_agent})
            if recipient is None:
                raise TerminalDelegationError(
                    "no other worker is available to re-dispatch", code="assignment_expired"
                )
            grant = self._grant_inputs(payload, recipient)
            self._open(step_id, recipient, grant)
            self._m.retry("lease_lapsed")
            raise AwaitingWorker(recipient, "redispatched")
        if state == CANCELLED:
            raise TerminalDelegationError("assignment cancelled", code="assignment_cancelled")
        if state != OPEN:
            raise TerminalDelegationError(
                f"unexpected assignment state {state}", code="assignment_state"
            )

        handoff = req.open_handoff(mid, step_id) or req.accepted_handoff(mid, step_id)
        if handoff is not None:
            return self._resolve_handoff(handoff, assignment, step)

        answered = self._answered_clarification(step_id)
        if answered is not None:
            req.deliver_clarification(
                answered["request_id"], assignment["request_id"], actor=self._actor
            )
        pending = req.latest(mid, step_id, KIND_CLARIFICATION)
        if pending is not None and pending["state"] == "open":
            raise AwaitingWorker(assignment["agent_id"], "clarification_pending")
        raise AwaitingWorker(assignment["agent_id"], "awaiting_result")

    def _answered_clarification(self, step_id: str) -> dict[str, Any] | None:
        latest = self._requests.latest(self._mission_id, step_id, KIND_CLARIFICATION)
        if latest is not None and latest["state"] == ANSWERED:
            return latest
        return None

    def _resolve_handoff(
        self, handoff: dict[str, Any], assignment: dict[str, Any], step: DelegatedStep
    ) -> str:
        """The Supervisor, not the worker, chooses the recipient of a handoff."""
        req = self._requests
        mid = self._mission_id
        if handoff["state"] == "open":
            handoff = req.accept_handoff(handoff["request_id"], actor=self._actor)
        capability = handoff["payload"]["capability"]
        recipient = self._choose_recipient(capability, req.held_agents(mid, step.step_id))
        if recipient is None:
            req.cancel_request(handoff["request_id"], actor=self._actor, reason="no recipient")
            req.close_assignment(
                assignment, FAILED, actor=self._actor, detail={"reason": "handoff_no_recipient"}
            )
            raise TerminalDelegationError(
                "no authorised recipient holds this capability",
                code="handoff_no_recipient",
            )
        # Transfer the step's artifact context to the recipient before it is assigned. If the
        # recipient cannot be granted read access, the handoff fails here, not at the worker.
        try:
            inherited = self._grant_inputs(self._inherited_inputs(assignment), recipient)
        except TerminalDelegationError:
            req.cancel_request(
                handoff["request_id"], actor=self._actor, reason="artifact_unavailable"
            )
            req.close_assignment(
                assignment,
                FAILED,
                actor=self._actor,
                detail={"reason": "handoff_artifact_unavailable"},
            )
            raise
        req.assign_handoff(handoff["request_id"], recipient, actor=self._actor)
        req.close_assignment(assignment, HANDED_OFF, actor=self._actor, detail={"to": recipient})
        self._open(step.step_id, recipient, inherited)
        raise AwaitingWorker(recipient, "handed_off")

    def _choose_recipient(self, capability: str, held: set[str]) -> str | None:
        for candidate in self._registry.select(capability=capability, exclude=sorted(held)):
            agent_id = candidate.profile.agent_id
            if agent_id in held:
                continue
            if candidate.free_slots > 0:
                return agent_id
        return None


class MissionService:
    """Creates, runs, cancels, and reads external-worker missions."""

    def __init__(
        self,
        *,
        db: SqliteDatabase,
        supervisor: Any,
        requests: MissionRequestStore,
        approvals: Any,
        agents: Any,
        sessions: Any,
        tasks: Any,
        mission_store: MissionStore,
        id_factory: Callable[[], str] = lambda: uuid.uuid4().hex[:16],
        clock: Callable[[], str] = lambda: format_iso(datetime.now(UTC)),
        max_active_missions: int = 1000,
        max_redispatch: int = 2,
        artifacts: Any | None = None,
        artifact_ttl_seconds: float = 3600.0,
        distributed: Any | None = None,
        metrics: Any | None = None,
    ) -> None:
        if max_active_missions < 1:
            raise ValidationError("max_active_missions must be positive")
        if max_redispatch < 0:
            raise ValidationError("max_redispatch must be zero or more")
        if artifact_ttl_seconds <= 0:
            raise ValidationError("artifact_ttl_seconds must be positive")
        self._m = MissionMetrics(metrics)
        # Artifact grants made for a mission end with it (see _settle).
        self._artifacts = artifacts
        self._artifact_ttl = artifact_ttl_seconds
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        # Read-model subscribers (for example the plan mirror). Called after every state change
        # made through this service. They must be idempotent: they re-read the mission row.
        self._observers: list[Callable[[str], None]] = []
        self._clock = clock
        self._max_active = max_active_missions
        self._max_redispatch = max_redispatch
        self._db = db
        self._supervisor = supervisor
        self._requests = requests
        self._approvals = approvals
        self._agents = agents
        self._sessions = sessions
        self._tasks = tasks
        self._missions = mission_store
        self._new_id = id_factory
        self._distributed = distributed

    @property
    def distributed(self) -> Any | None:
        """The node dispatcher, when distributed dispatch is enabled (else None)."""
        return self._distributed

    @property
    def requests(self) -> MissionRequestStore:
        return self._requests

    def known_capabilities(self) -> frozenset[str]:
        """Capabilities a handoff may target: the registered (synced) workers' capabilities."""
        self._supervisor.sync_workers(self._agents)
        return frozenset(c for p in self._supervisor.registry.discover() for c in p.capabilities)

    def create(
        self,
        steps: Iterable[DelegatedStep],
        *,
        trace_id: str,
        decision_policy: DecisionPolicy | None = None,
        priority: int = 0,
        deadline_seconds: float | None = None,
    ) -> str:
        step_list = list(steps)
        if isinstance(priority, bool) or not isinstance(priority, int) or not 0 <= priority <= 100:
            raise ValidationError(
                "priority must be an integer 0..100", details={"field": "priority"}
            )
        if deadline_seconds is not None and not (0 < deadline_seconds <= 365 * 86400):
            raise ValidationError(
                "deadline_seconds must be in (0, 31536000]", details={"field": "deadline_seconds"}
            )
        active = self._db.query_one(
            "SELECT COUNT(*) AS n FROM coordination_missions WHERE status = 'active'"
        )
        if active is not None and int(active["n"]) >= self._max_active:
            # Backpressure: refuse rather than queue without bound.
            self._m.conflict("capacity")
            raise ConflictError(
                "mission capacity reached; retry after active missions finish",
                details={"max_active_missions": self._max_active},
            )
        if not step_list or len(step_list) > MAX_STEPS:
            raise ValidationError(f"steps must contain 1-{MAX_STEPS} entries")
        ids = [s.step_id for s in step_list]
        if len(set(ids)) != len(ids):
            raise ValidationError("step ids must be unique")
        self._supervisor.plan_team(step_list)  # validates graph, capabilities, and depends_on
        mission_id = f"mis_{self._new_id()}"
        state: dict[str, Any] = {"step_ids": ids, "schema_version": 2}
        if decision_policy is not None:
            # Stored with the mission so every run decides with the same policy.
            state["decision_policy"] = decision_policy.to_dict()
        self._missions.create(trace_id=trace_id, state=state, mission_id=mission_id)
        now = self._clock()
        deadline_at = shift(now, deadline_seconds) if deadline_seconds is not None else None
        with self._db.transaction() as conn:
            for step in step_list:
                conn.execute(
                    "INSERT INTO mission_steps (mission_id, step_id, definition_json) VALUES "
                    "(?, ?, ?)",
                    (mission_id, step.step_id, canonical_json(serialize_step(step))),
                )
            # Due now: the scheduler advances it without an operator calling run.
            enqueue(conn, mission_id, now=now, priority=priority, deadline_at=deadline_at)
        if any(step.requires_approval for step in step_list):
            self._create_gate_context(mission_id)
        self._m.event("created")
        self._emit_lifecycle(EventType.MISSION_CREATED, mission_id, trace_id, {"steps": len(ids)})
        return mission_id

    def _emit_lifecycle(
        self, event_type: str, mission_id: str, trace_id: str | None, payload: dict[str, Any]
    ) -> None:
        """Audit a mission lifecycle event on the bus the request store already uses.

        Ids and counts only. Step inputs, outputs, and payloads are never placed on the bus.
        """
        bus = getattr(self._requests, "_events", None)
        if bus is None:
            return
        bus.emit(
            Event(
                event_type=event_type,
                aggregate_type="mission",
                aggregate_id=mission_id,
                trace_id=trace_id,
                payload=payload,
            )
        )

    def _create_gate_context(self, mission_id: str) -> None:
        """Approval-gated steps need a requester, session, and task to attach approvals to."""
        agent = self._agents.register(
            RegisterAgentRequest(name=f"mission-gate-{mission_id}", activate=True)
        )
        session = self._sessions.create(agent_id=agent.id)
        self._sessions.activate(session.id)
        task = self._tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title=f"approvals for {mission_id}",
            input={"tool": "none", "arguments": {}},
        )
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO mission_gate_contexts (mission_id, requester_agent_id, "
                "session_id, task_id) "
                "VALUES (?, ?, ?, ?)",
                (mission_id, agent.id, session.id, task.id),
            )

    def _approval_gate(self, mission_id: str) -> DelegationApprovalGate | None:
        row = self._db.query_one(
            "SELECT requester_agent_id, session_id, task_id FROM mission_gate_contexts WHERE "
            "mission_id = ?",
            (mission_id,),
        )
        if row is None:
            return None
        return DelegationApprovalGate(
            self._approvals,
            requester_agent_id=row["requester_agent_id"],
            session_id=row["session_id"],
            task_id=row["task_id"],
        )

    def steps(self, mission_id: str) -> dict[str, DelegatedStep]:
        rows = self._db.query_all(
            "SELECT step_id, definition_json FROM mission_steps WHERE mission_id = ? ORDER BY "
            "rowid",
            (mission_id,),
        )
        if not rows:
            raise NotFoundError("mission not found", details={"mission_id": mission_id})
        import json

        return {r["step_id"]: deserialize_step(json.loads(r["definition_json"])) for r in rows}

    def step_definition(self, mission_id: str, step_id: str) -> DelegatedStep:
        steps = self.steps(mission_id)
        if step_id not in steps:
            raise NotFoundError("step not found", details={"step_id": step_id})
        return steps[step_id]

    def run(self, mission_id: str, *, deadline_seconds: float | None = None) -> Any:
        """Advance a mission once. Every run continues the durable mission row."""
        # One advancer per mission in this process (the scheduler and an operator run can
        # overlap). Other processes are still guarded by the version check in _run.
        with self._mission_lock(mission_id):
            report = self._run(mission_id, deadline_seconds=deadline_seconds)
            self._settle(mission_id)
        self.publish(mission_id)
        return report

    def add_observer(self, observer: Callable[[str], None]) -> None:
        """Register a read-model subscriber, called with the mission id after each change."""
        self._observers.append(observer)

    def publish(self, mission_id: str) -> None:
        """Notify subscribers that the mission row changed. Failures propagate to the caller."""
        for observer in list(self._observers):
            observer(mission_id)

    def mission(self, mission_id: str) -> Mission:
        """The durable mission row (status, version, and state including per-step results)."""
        return self._missions.get(mission_id)

    def approval_pending(self, mission_id: str, step: DelegatedStep) -> bool:
        """True while an approval requested for this mission step is still undecided."""
        gate = self._approval_gate(mission_id)
        return gate is not None and gate.pending(step, mission_id=mission_id)

    def _mission_lock(self, mission_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._locks.get(mission_id)
            if lock is None:
                lock = self._locks[mission_id] = threading.Lock()
            return lock

    def _share_for(
        self, mission_id: str
    ) -> Callable[[Sequence[str], str], list[dict[str, Any]]] | None:
        if self._artifacts is None:
            return None
        artifacts = self._artifacts
        ttl = self._artifact_ttl

        def share(ids: Sequence[str], agent_id: str) -> list[dict[str, Any]]:
            return artifacts.share_for_dispatch(
                list(ids), agent_id=agent_id, scope_id=mission_id, ttl_seconds=ttl
            )

        return share

    def _settle(self, mission_id: str) -> None:
        """Revoke the mission's temporary artifact grants once the mission has ended."""
        if self._artifacts is None:
            return
        if self._missions.get(mission_id).status in MissionStatus.TERMINAL:
            self._artifacts.revoke_scope(mission_id, actor=MemoryActor.operator())

    def _run(self, mission_id: str, *, deadline_seconds: float | None = None) -> Any:
        steps = self.steps(mission_id)
        mission = self._missions.get(mission_id)
        if mission.status in MissionStatus.TERMINAL:
            raise ConflictError(
                "mission has already finished",
                details={"mission_id": mission_id, "status": mission.status},
            )
        # Workers enter the roster only through AgentService; this grants their routes.
        self._supervisor.sync_workers(self._agents)
        dispatch = MissionDispatch(
            mission_id=mission_id,
            requests=self._requests,
            registry=self._supervisor.registry,
            steps=steps,
            max_redispatch=self._max_redispatch,
            share=self._share_for(mission_id),
            distributed=self._distributed,
            metrics=self._m.registry,
        )
        # The mission row exists from ``create``; every run continues it durably. The background
        # scheduler may advance the same mission at the same moment. Its write wins the CAS and
        # this run resumes from the fresh row. Every step is idempotent, so a retry is safe.
        for attempt in range(1, _RUN_ATTEMPTS + 1):
            try:
                return self._supervisor.coordinate(
                    list(steps.values()),
                    dispatch,
                    coordination_id=mission_id,
                    resume_mission_id=mission_id,
                    approval_gate=self._approval_gate(mission_id),
                    deadline_seconds=deadline_seconds,
                    trace_id=mission.trace_id,
                )
            except StaleMissionVersion:
                if attempt == _RUN_ATTEMPTS:
                    raise
        raise AssertionError("unreachable")  # pragma: no cover

    def heartbeat(self, mission_id: str, step_id: str, *, agent_id: str) -> dict[str, Any]:
        """A worker renews its lease on the step it holds. Refused once the lease has lapsed."""
        self._missions.get(mission_id)  # the mission must exist
        return self._requests.heartbeat(mission_id, step_id, agent_id)

    def cancel(self, mission_id: str, *, actor: str) -> dict[str, Any]:
        # The mission check, the request cancellations, and the status change are one unit of
        # work. A concurrent run that advanced the mission makes the CAS fail, and the request
        # cancellations roll back with it. Requests are never cancelled under a live mission.
        with self._mission_lock(mission_id), self._db.transaction():
            mission = self._missions.get(mission_id)
            if mission.status in MissionStatus.TERMINAL:
                raise ConflictError(
                    "mission has already finished",
                    details={"mission_id": mission_id, "status": mission.status},
                )
            cancelled = self._requests.cancel_mission(mission_id, actor=actor)
            self._missions.update(
                mission_id,
                expected_version=mission.version,
                state=mission.state,
                status=MissionStatus.CANCELLED,
            )
            # A cancelled mission is never due again.
            self._db.execute("DELETE FROM mission_schedule WHERE mission_id = ?", (mission_id,))
        self._settle(mission_id)
        self._m.mission_status(MissionStatus.CANCELLED)
        self._emit_lifecycle(
            EventType.MISSION_CANCELLED,
            mission_id,
            mission.trace_id,
            {"requests_cancelled": cancelled},
        )
        self.publish(mission_id)
        return {
            "mission_id": mission_id,
            "status": MissionStatus.CANCELLED,
            "requests_cancelled": cancelled,
        }

    def get(self, mission_id: str) -> dict[str, Any]:
        mission = self._missions.get(mission_id)
        steps = self.steps(mission_id)
        assignments = []
        for step_id in steps:
            latest = self._requests.latest_assignment(mission_id, step_id)
            assignments.append(
                {
                    "step_id": step_id,
                    "assignment_state": latest["state"] if latest else None,
                    "agent_id": latest["agent_id"] if latest else None,
                    "lease_expires_at": latest.get("lease_expires_at") if latest else None,
                }
            )
        return {
            "mission_id": mission.mission_id,
            "trace_id": mission.trace_id,
            "status": mission.status,
            "version": mission.version,
            "steps": assignments,
            # The policy the mission decides with, exactly as stored (None if it has none).
            "decision_policy": mission.state.get("decision_policy"),
            "decision": mission.state.get("decision"),
        }


__all__ = [
    "ACCEPTED",
    "ANSWERED",
    "KIND_ASSIGNMENT",
    "DispatchView",
    "MissionDispatch",
    "MissionService",
    "deserialize_step",
    "serialize_step",
]
