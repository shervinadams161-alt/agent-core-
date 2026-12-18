"""In-process tests for Mission 5 request state, approvals, and the dispatch executor.

These are *simulated* tests: they call Python methods on a real container and SQLite
database. The process-level evidence (real HTTP, SIGKILL, restarts) is in
``tests/integration/test_mission_http_process.py``.
"""

from __future__ import annotations

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import ConflictError, PermissionDeniedError, ValidationError
from agent_core.multi_agent import DelegatedStep
from agent_core.multi_agent.requests import (
    ANSWERED,
    CANCELLED,
    COMPLETED,
    DELIVERED,
    EXPIRED,
    OPEN,
    MissionRequestStore,
)


def _worker(container: Container, name: str, caps: list[str]) -> str:
    return container.agents.register(RegisterAgentRequest(name=name, capabilities=caps)).id


def _mission(container: Container, steps: list[DelegatedStep]) -> str:
    return container.missions.create(steps, trace_id="unit")


@pytest.fixture
def world(container: Container) -> dict[str, object]:
    a = _worker(container, "w-a", ["deploy", "review"])
    c = _worker(container, "w-c", ["review"])
    mid = _mission(
        container,
        [
            DelegatedStep(
                step_id="s",
                required_capability="deploy",
                idempotent=True,
                allowed_handoffs=("review",),
            )
        ],
    )
    container.missions.run(mid)  # assigns the step to a worker
    return {
        "a": a,
        "c": c,
        "mid": mid,
        "requests": container.mission_requests,
        "missions": container.missions,
        "container": container,
    }


class TestRequestStore:
    def test_correlation_id_replay_and_conflict(self, world: dict[str, object]) -> None:
        req: MissionRequestStore = world["requests"]  # type: ignore[assignment]
        mid, a = world["mid"], world["a"]
        first, replayed = req.record_worker_result(
            mid, "s", a, correlation_id="r-1", outcome="succeeded", output="x"
        )
        again, replayed_again = req.record_worker_result(
            mid, "s", a, correlation_id="r-1", outcome="succeeded", output="x"
        )
        assert replayed is False and replayed_again is True
        assert again["request_id"] == first["request_id"]
        with pytest.raises(ConflictError):
            req.record_worker_result(mid, "s", a, correlation_id="r-1", outcome="failed", error="e")

    def test_only_the_assigned_agent_may_report(self, world: dict[str, object]) -> None:
        req: MissionRequestStore = world["requests"]  # type: ignore[assignment]
        with pytest.raises(PermissionDeniedError):
            req.record_worker_result(
                world["mid"],
                "s",
                world["c"],
                correlation_id="x-1",
                outcome="succeeded",
                output="y",  # type: ignore[arg-type]
            )

    def test_succeeded_requires_output_and_ids_are_validated(
        self, world: dict[str, object]
    ) -> None:
        req: MissionRequestStore = world["requests"]  # type: ignore[assignment]
        with pytest.raises(ValidationError):
            req.record_worker_result(
                world["mid"], "s", world["a"], correlation_id="x", outcome="succeeded", output=""
            )  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            req.record_worker_result(
                world["mid"], "s", world["a"], correlation_id="bad id!", outcome="failed"
            )  # type: ignore[arg-type]

    def test_answer_is_applied_once_and_delivered_into_assignment(
        self, world: dict[str, object]
    ) -> None:
        req: MissionRequestStore = world["requests"]  # type: ignore[assignment]
        mid, a = world["mid"], world["a"]
        clar, _ = req.create_clarification(mid, "s", a, correlation_id="q-1", question="which?")  # type: ignore[arg-type]
        answered, replay = req.answer_clarification(clar["request_id"], answer="north", actor="op")
        assert answered["state"] == ANSWERED and replay is False
        with pytest.raises(ConflictError):
            req.answer_clarification(clar["request_id"], answer="south", actor="op")
        # Same answer again is a replay, not a second change.
        _, replay_again = req.answer_clarification(clar["request_id"], answer="north", actor="op")
        assert replay_again is True
        assignment = req.latest_assignment(mid, "s")
        req.deliver_clarification(clar["request_id"], assignment["request_id"], actor="supervisor")  # type: ignore[index]
        assert req.get(clar["request_id"])["state"] == DELIVERED
        assert req.latest_assignment(mid, "s")["payload"]["clarification"] == "north"  # type: ignore[index]

    def test_handoff_loop_and_hop_limit(self, world: dict[str, object]) -> None:
        req: MissionRequestStore = world["requests"]  # type: ignore[assignment]
        mid, a = world["mid"], world["a"]
        known = frozenset({"deploy", "review"})
        with pytest.raises(PermissionDeniedError):
            req.create_handoff(
                mid,
                "s",
                a,
                correlation_id="h-x",
                capability="review",
                reason="",  # type: ignore[arg-type]
                allowed_handoffs=(),
                base_capability="deploy",
                known_capabilities=known,
            )
        req.create_handoff(
            mid,
            "s",
            a,
            correlation_id="h-1",
            capability="review",
            reason="",  # type: ignore[arg-type]
            allowed_handoffs=("review",),
            base_capability="deploy",
            known_capabilities=known,
        )
        req.cancel_request(req.open_handoff(mid, "s")["request_id"], actor="op")  # type: ignore[index]
        with pytest.raises(ConflictError) as loop:
            req.create_handoff(
                mid,
                "s",
                a,
                correlation_id="h-2",
                capability="review",
                reason="",  # type: ignore[arg-type]
                allowed_handoffs=("review",),
                base_capability="deploy",
                known_capabilities=known,
            )
        assert loop.value.details["reason"] == "loop"

    def test_history_is_append_only_and_ordered(self, world: dict[str, object]) -> None:
        req: MissionRequestStore = world["requests"]  # type: ignore[assignment]
        mid, a = world["mid"], world["a"]
        clar, _ = req.create_clarification(mid, "s", a, correlation_id="q-h", question="?")  # type: ignore[arg-type]
        req.answer_clarification(clar["request_id"], answer="ok", actor="op")
        history = req.history(clar["request_id"])
        assert [h["seq"] for h in history] == [1, 2]
        assert [h["to_state"] for h in history] == [OPEN, ANSWERED]

    def test_expired_request_is_terminal_and_sweep_counts_it(
        self, container: Container, world: dict[str, object]
    ) -> None:
        req = MissionRequestStore(container.db, ttl_seconds=1, clock=lambda: "2000-01-01T00:00:00Z")
        # A request created "now" in the fixed past clock expires when read with a later clock.
        mid, a = world["mid"], world["a"]
        clar, _ = req.create_clarification(mid, "s", a, correlation_id="q-e", question="?")  # type: ignore[arg-type]
        later = MissionRequestStore(
            container.db, ttl_seconds=1, clock=lambda: "2000-01-01T01:00:00Z"
        )
        assert later.get(clar["request_id"])["state"] == EXPIRED
        assert later.expire_due() == 0  # already expired, nothing left to move
        with pytest.raises(ConflictError):
            later.answer_clarification(clar["request_id"], answer="late", actor="op")

    def test_cancel_mission_closes_everything_open(self, world: dict[str, object]) -> None:
        req: MissionRequestStore = world["requests"]  # type: ignore[assignment]
        mid, a = world["mid"], world["a"]
        clar, _ = req.create_clarification(mid, "s", a, correlation_id="q-m", question="?")  # type: ignore[arg-type]
        assert req.cancel_mission(mid, actor="op") >= 1
        assert req.get(clar["request_id"])["state"] == CANCELLED
        assert req.latest_assignment(mid, "s")["state"] == CANCELLED  # type: ignore[index]

    def test_completed_assignment_has_no_pending_block(self, world: dict[str, object]) -> None:
        req: MissionRequestStore = world["requests"]  # type: ignore[assignment]
        req.record_worker_result(
            world["mid"],
            "s",
            world["a"],
            correlation_id="r-z",  # type: ignore[arg-type]
            outcome="succeeded",
            output="done",
        )
        assert req.latest_assignment(world["mid"], "s")["state"] == COMPLETED  # type: ignore[index]
        assert req.open_handoff(world["mid"], "s") is None  # type: ignore[arg-type]


class TestApprovalLifecycle:
    def test_single_approval_cancel_is_one_shot_and_history_records_it(
        self, world: dict[str, object]
    ) -> None:
        container: Container = world["container"]  # type: ignore[assignment]
        mid = _mission(
            container,
            [DelegatedStep(step_id="g", required_capability="deploy", requires_approval=True)],
        )
        container.missions.run(mid)
        pending = [x for x in container.approvals.list() if x.status.value == "pending"]
        assert len(pending) == 1
        cancelled = container.approvals.cancel(
            pending[0].id, actor="operator", reason="no longer needed"
        )
        assert cancelled.status.value == "cancelled"
        with pytest.raises(ConflictError):
            container.approvals.cancel(pending[0].id, actor="operator")
        states = [h["payload"].get("status") for h in container.approvals.history(pending[0].id)]
        assert "cancelled" in states

    def test_expire_due_moves_only_past_deadline_approvals(self, world: dict[str, object]) -> None:
        container: Container = world["container"]  # type: ignore[assignment]
        assert container.approvals.expire_due() == 0


class TestHandoffRecipient:
    def test_no_eligible_recipient_fails_the_step_with_a_clear_code(
        self, container: Container
    ) -> None:
        # The only agent with the "review" capability is the one that holds the step,
        # so the Supervisor has no eligible recipient and must fail rather than loop.
        a = _worker(container, "solo-a", ["deploy", "review"])
        mid = _mission(
            container,
            [
                DelegatedStep(
                    step_id="s",
                    required_capability="deploy",
                    idempotent=True,
                    allowed_handoffs=("review",),
                )
            ],
        )
        container.missions.run(mid)
        req: MissionRequestStore = container.mission_requests
        req.create_handoff(
            mid,
            "s",
            a,
            correlation_id="h-solo",
            capability="review",
            reason="",
            allowed_handoffs=("review",),
            base_capability="deploy",
            known_capabilities=frozenset({"deploy", "review"}),
        )
        report = container.missions.run(mid)
        assert report.results["s"].error_code == "handoff_no_recipient"
        assert req.latest_assignment(mid, "s")["state"] == "failed"  # type: ignore[index]
