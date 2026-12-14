"""Proposal service tests: creation idempotency, CAS transitions, cancellation."""

from __future__ import annotations

import threading

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import ConflictError, NotFoundError
from agent_core.models import ProposalStatus
from agent_core.providers.base import ToolCallProposal
from agent_core.tasks.proposals import MAX_PROPOSALS_PER_TASK

_counter = {"n": 0}


def _seed(container: Container, count: int = 2):
    _counter["n"] += 1
    agent = container.agents.register(RegisterAgentRequest(name=f"prop-agent-{_counter['n']}"))
    session = container.sessions.create(agent_id=agent.id)
    task = container.tasks.create(
        agent_id=agent.id, session_id=session.id, title="t", input={"prompt": "hi"}
    )
    proposals = [
        ToolCallProposal(id=f"c{i}", tool_name="echo", arguments={"message": f"m{i}"})
        for i in range(count)
    ]
    created = container.proposals.create_many(
        task_id=task.id,
        session_id=session.id,
        agent_id=agent.id,
        model_invocation_id="minv_x",
        proposals=proposals,
    )
    return agent, session, task, created


class TestProposalCreation:
    def test_create_many_is_idempotent_per_task(self, container: Container) -> None:
        _agent, _session, task, created = _seed(container, 2)
        assert [p.position for p in created] == [0, 1]
        assert all(p.status is ProposalStatus.PENDING for p in created)
        again = container.proposals.create_many(
            task_id=task.id,
            session_id=task.session_id,
            agent_id=task.agent_id,
            model_invocation_id="minv_y",
            proposals=[ToolCallProposal(id="dup", tool_name="echo", arguments={})],
        )
        assert [p.id for p in again] == [p.id for p in created]
        assert len(container.proposals.list_for_task(task.id)) == 2

    def test_created_event_is_emitted_per_proposal(self, container: Container) -> None:
        _agent, _session, task, _ = _seed(container, 2)
        events = container.events.list(aggregate_id=task.id, event_type="proposal.created")
        assert len(events) == 2
        assert events[0]["payload"]["tool"] == "echo"

    def test_max_proposals_constant_is_documented_limit(self) -> None:
        assert MAX_PROPOSALS_PER_TASK == 10

    def test_get_unknown_proposal_raises_not_found(self, container: Container) -> None:
        with pytest.raises(NotFoundError):
            container.proposals.get("prp_missing")

    def test_next_pending_returns_first_non_terminal(self, container: Container) -> None:
        _agent, _session, task, created = _seed(container, 2)
        nxt = container.proposals.next_pending_task_id(task.id)
        assert nxt is not None and nxt.id == created[0].id
        container.proposals.transition(
            created[0].id, expected=ProposalStatus.PENDING, target=ProposalStatus.DENIED
        )
        nxt = container.proposals.next_pending_task_id(task.id)
        assert nxt is not None and nxt.id == created[1].id
        container.proposals.transition(
            created[1].id, expected=ProposalStatus.PENDING, target=ProposalStatus.EXECUTED
        )
        assert container.proposals.next_pending_task_id(task.id) is None


class TestProposalCas:
    def test_transition_with_stale_expected_status_conflicts(self, container: Container) -> None:
        _agent, _session, task, created = _seed(container, 1)
        proposal_id = created[0].id
        moved = container.proposals.transition(
            proposal_id, expected=ProposalStatus.PENDING, target=ProposalStatus.DENIED
        )
        assert moved.status is ProposalStatus.DENIED
        with pytest.raises(ConflictError) as info:
            container.proposals.transition(
                proposal_id, expected=ProposalStatus.PENDING, target=ProposalStatus.EXECUTED
            )
        assert info.value.details["current_status"] == "denied"

    def test_terminal_proposals_cannot_transition_at_storage_level(
        self, container: Container
    ) -> None:
        _agent, _session, task, created = _seed(container, 1)
        proposal_id = created[0].id
        for target in (ProposalStatus.EXECUTED, ProposalStatus.DENIED, ProposalStatus.REJECTED):
            # fresh proposal per terminal target check
            _agent2, _session2, task2, created2 = _seed(container, 1)
            container.proposals.transition(
                created2[0].id, expected=ProposalStatus.PENDING, target=target
            )
            won = container.uow.proposals.transition_status(
                created2[0].id,
                from_status=target,
                to_status=ProposalStatus.CANCELLED,
                updated_at="2026-01-01T00:00:00+00:00",
            )
            assert won is False
        _ = proposal_id

    def test_concurrent_transitions_only_one_wins(self, container: Container) -> None:
        _agent, _session, task, created = _seed(container, 1)
        proposal_id = created[0].id
        results: list[bool] = []
        lock = threading.Lock()
        barrier = threading.Barrier(8)

        def worker(index: int) -> None:
            barrier.wait()
            try:
                container.proposals.transition(
                    proposal_id,
                    expected=ProposalStatus.PENDING,
                    target=ProposalStatus.DENIED if index % 2 == 0 else ProposalStatus.EXECUTED,
                )
                won = True
            except ConflictError:
                won = False
            with lock:
                results.append(won)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results.count(True) == 1

    def test_awaiting_approval_records_approval_id(self, container: Container) -> None:
        _agent, _session, task, created = _seed(container, 1)
        updated = container.proposals.transition(
            created[0].id,
            expected=ProposalStatus.PENDING,
            target=ProposalStatus.AWAITING_APPROVAL,
            approval_id="apr_x",
        )
        assert updated.approval_id == "apr_x"
        assert updated.status is ProposalStatus.AWAITING_APPROVAL

    def test_cancel_pending_cancels_only_non_terminal(self, container: Container) -> None:
        _agent, _session, task, created = _seed(container, 3)
        container.proposals.transition(
            created[0].id, expected=ProposalStatus.PENDING, target=ProposalStatus.EXECUTED
        )
        cancelled = container.proposals.cancel_pending_for_task(task.id)
        assert cancelled == 2
        statuses = [p.status for p in container.proposals.list_for_task(task.id)]
        assert statuses == [
            ProposalStatus.EXECUTED,
            ProposalStatus.CANCELLED,
            ProposalStatus.CANCELLED,
        ]
        cancel_events = container.events.list(aggregate_id=task.id, event_type="proposal.cancelled")
        assert len(cancel_events) == 2
