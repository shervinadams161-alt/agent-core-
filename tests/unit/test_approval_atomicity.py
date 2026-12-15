"""Approval atomicity and immutability tests (Phase 1.1).

* Only one concurrent decision may transition a pending approval.
* A second decision receives a structured conflict.
* Expired approvals can never be approved.
* Terminal approvals (rejected, cancelled, expired, consumed) are immutable.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container, build_container
from agent_core.config import Settings
from agent_core.errors import ApprovalExpiredError, ConflictError
from agent_core.models import ApprovalStatus, TaskStatus


def _parked_task(container: Container):
    """Create a task that parks on a pending approval; returns (task, approval_id)."""
    agent = container.agents.register(
        RegisterAgentRequest(
            name="atomic-agent",
            allowed_tools=frozenset({"mock.publish_report"}),
        )
    )
    session = container.sessions.create(agent_id=agent.id)
    container.sessions.activate(session.id)
    task = container.tasks.create(
        agent_id=agent.id,
        session_id=session.id,
        title="atomic approval",
        input={"tool": "mock.publish_report", "arguments": {"title": "T", "body": "B"}},
    )
    container.tasks.enqueue(task.id)
    report = container.runtime.execute(task.id)
    assert report.task.status is TaskStatus.WAITING_APPROVAL
    assert report.pending_approval_id is not None
    return task, report.pending_approval_id


class TestAtomicDecision:
    def test_competing_decisions_exactly_one_wins(self, container: Container) -> None:
        _, approval_id = _parked_task(container)
        workers = 8
        barrier = threading.Barrier(workers)
        successes: list[str] = []
        conflicts: list[str] = []
        unexpected: list[BaseException] = []
        lock = threading.Lock()

        def decide(index: int) -> None:
            approve = index % 2 == 0
            barrier.wait()
            try:
                decided = container.approvals.decide(
                    approval_id,
                    approve=approve,
                    actor=f"operator-{index}",
                    decision_reason=f"race {index}",
                )
                with lock:
                    successes.append(decided.status.value)
            except ConflictError:
                with lock:
                    conflicts.append("conflict")
            except BaseException as exc:
                with lock:
                    unexpected.append(exc)

        threads = [threading.Thread(target=decide, args=(i,)) for i in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert unexpected == []
        assert len(successes) == 1, successes
        assert len(conflicts) == workers - 1
        assert successes[0] in ("approved", "rejected")
        # The stored status matches the single winner, and only one event was emitted.
        assert container.approvals.get(approval_id).status.value == successes[0]
        events = container.events.list(aggregate_id=approval_id, event_type="approval.decided")
        assert len(events) == 1
        assert events[0]["payload"]["status"] == successes[0]

    def test_competing_decisions_across_two_connections(self, tmp_path: Path) -> None:
        """Two containers (two SQLite connections) racing to decide one approval."""
        settings = Settings(db_path=str(tmp_path / "race.db"), log_level="ERROR")
        owner = build_container(settings)
        rival = build_container(settings)
        try:
            _, approval_id = _parked_task(owner)
            barrier = threading.Barrier(2)
            results: list[str] = []
            lock = threading.Lock()

            def attempt(c: Container, approve: bool) -> None:
                barrier.wait()
                try:
                    decided = c.approvals.decide(approval_id, approve=approve, actor="operator")
                    with lock:
                        results.append(f"won:{decided.status.value}")
                except ConflictError:
                    with lock:
                        results.append("conflict")

            t1 = threading.Thread(target=attempt, args=(owner, True))
            t2 = threading.Thread(target=attempt, args=(rival, False))
            t1.start()
            t2.start()
            t1.join()
            t2.join()

            wins = [r for r in results if r.startswith("won:")]
            conflicts = [r for r in results if r == "conflict"]
            assert len(wins) == 1, results
            assert len(conflicts) == 1, results
            final = owner.approvals.get(approval_id).status.value
            assert f"won:{final}" == wins[0]
        finally:
            owner.close()
            rival.close()

    def test_atomic_consume_exactly_one_consumer_wins(self, container: Container) -> None:
        _, approval_id = _parked_task(container)
        container.approvals.decide(approval_id, approve=True, actor="operator")
        barrier = threading.Barrier(6)
        consumed: list[str] = []
        conflicts: list[str] = []
        lock = threading.Lock()

        def consume() -> None:
            barrier.wait()
            try:
                approval = container.approvals.consume(approval_id)
                with lock:
                    consumed.append(approval.status.value)
            except ConflictError:
                with lock:
                    conflicts.append("conflict")

        threads = [threading.Thread(target=consume) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert consumed == ["consumed"]
        assert len(conflicts) == 5
        assert container.approvals.get(approval_id).status is ApprovalStatus.CONSUMED

    def test_repository_compare_and_set_rejects_stale_from_status(
        self, container: Container
    ) -> None:
        _, approval_id = _parked_task(container)
        repo = container.uow.approvals
        # Wrong expected status: must not modify the row.
        assert (
            repo.transition_status(
                approval_id,
                from_status=ApprovalStatus.APPROVED,
                to_status=ApprovalStatus.REJECTED,
                decided_by="stale",
            )
            is False
        )
        assert container.approvals.get(approval_id).status is ApprovalStatus.PENDING
        # Correct expected status succeeds exactly once.
        assert (
            repo.transition_status(
                approval_id,
                from_status=ApprovalStatus.PENDING,
                to_status=ApprovalStatus.APPROVED,
                decided_by="operator",
            )
            is True
        )
        assert (
            repo.transition_status(
                approval_id,
                from_status=ApprovalStatus.PENDING,
                to_status=ApprovalStatus.REJECTED,
                decided_by="stale",
            )
            is False
        )
        assert container.approvals.get(approval_id).status is ApprovalStatus.APPROVED


class TestExpiredVsCancelRace:
    def test_expired_pending_cannot_be_cancelled_or_approved(
        self, clock_container: Container, manual_clock
    ) -> None:
        """If an approval is already past expiry, cancellation reports it expired
        (not cancelled) and approval decisively raises approval_expired."""
        task, approval_id = _parked_task(clock_container)
        manual_clock.advance(3600)
        # cancel_pending_for_task sweeps expiry first -> truthfully expired
        cancelled_count = clock_container.approvals.cancel_pending_for_task(task.id)
        assert cancelled_count == 0
        assert clock_container.approvals.get(approval_id).status is ApprovalStatus.EXPIRED
        with pytest.raises(ApprovalExpiredError):
            clock_container.approvals.decide(approval_id, approve=True, actor="operator")


class TestTerminalImmutability:
    def test_rejected_cannot_become_approved(self, container: Container) -> None:
        _, approval_id = _parked_task(container)
        container.approvals.decide(approval_id, approve=False, actor="operator")
        with pytest.raises(ConflictError):
            container.approvals.decide(approval_id, approve=True, actor="operator")
        assert container.approvals.get(approval_id).status is ApprovalStatus.REJECTED

    def test_cancelled_cannot_become_approved(self, container: Container) -> None:
        task, approval_id = _parked_task(container)
        container.tasks.cancel(task.id, reason="stop")
        assert container.approvals.get(approval_id).status is ApprovalStatus.CANCELLED
        with pytest.raises(ConflictError):
            container.approvals.decide(approval_id, approve=True, actor="operator")
        assert container.approvals.get(approval_id).status is ApprovalStatus.CANCELLED

    def test_expired_cannot_be_approved(self, clock_container: Container, manual_clock) -> None:
        _, approval_id = _parked_task(clock_container)
        manual_clock.advance(3600)
        with pytest.raises(ApprovalExpiredError):
            clock_container.approvals.decide(approval_id, approve=True, actor="operator")
        assert clock_container.approvals.get(approval_id).status is ApprovalStatus.EXPIRED

    def test_consumed_cannot_be_redecided_or_reconsumed(self, container: Container) -> None:
        _, approval_id = _parked_task(container)
        container.approvals.decide(approval_id, approve=True, actor="operator")
        container.approvals.consume(approval_id)
        with pytest.raises(ConflictError):
            container.approvals.decide(approval_id, approve=True, actor="operator")
        with pytest.raises(ConflictError):
            container.approvals.consume(approval_id)
        assert container.approvals.get(approval_id).status is ApprovalStatus.CONSUMED

    def test_consume_requires_approved_status(self, container: Container) -> None:
        _, approval_id = _parked_task(container)
        with pytest.raises(ConflictError):
            container.approvals.consume(approval_id)  # still pending
        assert container.approvals.get(approval_id).status is ApprovalStatus.PENDING

    def test_cancelled_approval_stays_cancelled_when_task_cancel_repeats(
        self, container: Container
    ) -> None:
        task, approval_id = _parked_task(container)
        container.tasks.cancel(task.id)
        with pytest.raises(ConflictError):
            container.tasks.cancel(task.id)
        assert container.approvals.get(approval_id).status is ApprovalStatus.CANCELLED
