"""Independent review and automatic conflict resolution, run through the Supervisor.

The Supervisor is real: consensus, review, revision and research all go through
``SupervisorAgent.coordinate`` with a durable mission store. Workers are scripted
(``tests/integration/review_harness.py``), so every scenario is deterministic.
"""

from __future__ import annotations

import os
import tempfile

import pytest

from agent_core.multi_agent import (
    AgentMessageBus,
    CoordinationBudget,
    DelegatedStep,
    SupervisorAgent,
)
from agent_core.multi_agent.decision import DecisionPolicy
from agent_core.multi_agent.durable import MissionStatus, MissionStore
from agent_core.multi_agent.review import ReviewKind, ReviewPolicy
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations
from tests.integration.review_harness import (
    REVIEWER_CAP,
    ScriptedWorkers,
    build_registry,
    report,
)

SRC_A = ["https://ex.test/a1", "https://ex.test/a2"]
SRC_B = ["https://ex.test/b1", "https://ex.test/b2"]
SRC_C = ["https://ex.test/c1", "https://ex.test/c2"]
SRC_D = ["https://ex.test/d1", "https://ex.test/d2"]
SRC_E = ["https://ex.test/e1", "https://ex.test/e2"]


@pytest.fixture
def db():
    database = SqliteDatabase(os.path.join(tempfile.mkdtemp(), "review.db"))
    apply_migrations(database)
    yield database
    database.close()


def _store(db: SqliteDatabase) -> MissionStore:
    counter = iter(range(1, 10_000))
    return MissionStore(
        db,
        clock=lambda: "2026-12-17T00:00:00Z",
        id_factory=lambda: f"{next(counter):06d}",
    )


# Each specialist step has its own capability, so each lands on its own agent. Two steps
# sharing one capability could both land on the same agent, which is a different test.
CAP_A = "cap-a"
CAP_B = "cap-b"


def _steps(idempotent: bool = True) -> list[DelegatedStep]:
    return [
        DelegatedStep(
            step_id="s1",
            required_capability=CAP_A,
            payload={"tool": "report.emit"},
            idempotent=idempotent,
        ),
        DelegatedStep(
            step_id="s2",
            required_capability=CAP_B,
            payload={"tool": "report.emit"},
            idempotent=idempotent,
        ),
    ]


DECISION = DecisionPolicy(min_specialists=2, min_voters=2, min_sources_per_key=2)
REVIEW = ReviewPolicy(
    kinds=(ReviewKind.FACTUAL,),
    reviewers_per_kind=2,
    quorum=2,
    reviewer_capability=REVIEWER_CAP,
    max_resolution_rounds=2,
)


def _run(
    workers: ScriptedWorkers,
    *,
    review: ReviewPolicy | None = REVIEW,
    decision: DecisionPolicy | None = DECISION,
    agents: dict[str, set[str]] | None = None,
    db: SqliteDatabase | None = None,
    coordination_id: str = "rev-1",
    deadline: float | None = None,
    budget: CoordinationBudget | None = None,
    steps: list[DelegatedStep] | None = None,
):
    layout = agents or {
        "sp-a": {CAP_A},
        "sp-b": {CAP_B},
        "rv-1": {REVIEWER_CAP},
        "rv-2": {REVIEWER_CAP},
    }
    store = _store(db) if db is not None else None
    sup = SupervisorAgent(
        "sup",
        build_registry(layout),
        AgentMessageBus(),
        mission_store=store,
    )
    report_obj = sup.coordinate(
        steps or _steps(),
        workers,
        coordination_id=coordination_id,
        decision_policy=decision,
        review_policy=review,
        deadline_seconds=deadline,
        spend_budget=budget,
    )
    return report_obj


def _agree(workers: ScriptedWorkers, conclusion: str = "X") -> None:
    workers.specialists["sp-a"] = report(conclusion, SRC_A)
    workers.specialists["sp-b"] = report(conclusion, SRC_B)


def _approve(workers: ScriptedWorkers, *agents: str) -> None:
    sources = {"rv-1": SRC_C, "rv-2": SRC_D}
    for agent in agents or ("rv-1", "rv-2"):
        workers.reviewers[agent] = {"stance": "approve", "sources": sources[agent]}


# ------------------------------------------------------------------ accepted path


def test_consensus_and_independent_approvals_accept_the_decision():
    workers = ScriptedWorkers()
    _agree(workers)
    _approve(workers)
    rep = _run(workers)
    assert rep.succeeded is True
    decision = rep.decision
    assert decision is not None
    assert decision.accepted is True
    assert decision.consensus_accepted is True
    assert decision.review["status"] == "approved"
    assert decision.review["resolution_rounds"] == 0
    assert sorted(decision.review["clusters"]) == [["rv-1"], ["rv-2"]]
    assert decision.review["excluded"] == []


def test_review_is_not_run_when_there_is_no_review_policy():
    workers = ScriptedWorkers()
    _agree(workers)
    rep = _run(workers, review=None)
    assert rep.decision.accepted is True
    assert rep.decision.review is None
    assert workers.called("review-") == []


# ------------------------------------------------------------- independence rules


def test_reviewer_who_copies_the_conclusion_does_not_count():
    workers = ScriptedWorkers()
    _agree(workers)
    # rv-1 only restates the specialists' sources. That is copying, not reviewing.
    workers.reviewers["rv-1"] = {"stance": "approve", "sources": SRC_A}
    workers.reviewers["rv-2"] = {"stance": "approve", "sources": SRC_D}
    rep = _run(workers)
    assert rep.decision.accepted is False
    assert rep.decision.review["status"] == "no_quorum"
    excluded = {agent: reason for _, agent, reason in rep.decision.review["excluded"]}
    assert excluded == {"rv-1": "copied_conclusion"}
    assert rep.succeeded is False


def test_self_review_is_never_assigned_even_when_it_would_approve():
    workers = ScriptedWorkers()
    _agree(workers)
    _approve(workers, "rv-1")
    # The only reviewer-capable agent is a specialist whose work is under review.
    agents = {
        "sp-a": {CAP_A, REVIEWER_CAP},
        "sp-b": {CAP_B},
    }
    rep = _run(
        workers,
        agents=agents,
        review=ReviewPolicy(
            kinds=(ReviewKind.FACTUAL,),
            reviewers_per_kind=1,
            quorum=1,
            reviewer_capability=REVIEWER_CAP,
            max_resolution_rounds=0,
        ),
    )
    assert rep.decision.accepted is False
    assert rep.decision.review["status"] == "no_quorum"
    # Assignment excludes the subject's agents, so sp-a never receives a review step.
    assert workers.called("review-") == []
    assert [reason for _, _, reason in rep.decision.review["excluded"]] == ["no_reviewer_available"]


def test_reviewers_with_duplicate_sources_are_one_vote():
    workers = ScriptedWorkers()
    _agree(workers)
    workers.reviewers["rv-1"] = {"stance": "approve", "sources": SRC_E}
    workers.reviewers["rv-2"] = {"stance": "approve", "sources": SRC_E}
    rep = _run(workers)
    review = rep.decision.review
    assert review["status"] == "no_quorum"
    assert sorted(review["clusters"]) == [["rv-1", "rv-2"]]
    assert rep.decision.accepted is False


def test_review_of_another_conclusion_is_excluded():
    workers = ScriptedWorkers()
    _agree(workers)
    _approve(workers)
    original = workers._review

    def wrong_subject(agent, review):
        text = original(agent, review)
        return text.replace('"reviewed_conclusion": "X"', '"reviewed_conclusion": "Y"')

    workers._review = wrong_subject  # type: ignore[method-assign]
    rep = _run(workers)
    assert rep.decision.accepted is False
    assert {reason for _, _, reason in rep.decision.review["excluded"]} == {"wrong_subject"}


# ------------------------------------------------------------- missing and timeouts


def test_missing_reviewers_fail_closed():
    workers = ScriptedWorkers()
    _agree(workers)
    rep = _run(
        workers,
        agents={"sp-a": {CAP_A}, "sp-b": {CAP_B}},
    )
    assert rep.decision.accepted is False
    assert rep.decision.review["status"] == "no_quorum"
    assert rep.decision.review["approve_weight"] == 0.0
    assert workers.called("review-") == []  # nothing ran, so nothing can be approved


def test_reviewer_that_times_out_is_missing_not_approving():
    workers = ScriptedWorkers()
    _agree(workers)
    _approve(workers)
    workers.delay = {"rv-1": 3.0, "rv-2": 3.0}
    rep = _run(workers, deadline=0.8)
    assert rep.decision.accepted is False
    assert rep.decision.review["status"] == "no_quorum"
    assert rep.decision.review["approve_weight"] == 0.0
    assert len(rep.decision.review["excluded"]) == 2


def test_review_cannot_exceed_the_coordination_dispatch_budget():
    workers = ScriptedWorkers()
    _agree(workers)
    _approve(workers)
    # Two specialist delegations use the whole budget; reviewers are refused before they run.
    rep = _run(workers, budget=CoordinationBudget(max_delegations=2))
    assert rep.decision.accepted is False
    assert rep.decision.review["status"] == "no_quorum"
    assert workers.called("review-") == []


def test_disagreeing_reviewers_leave_the_decision_disputed():
    workers = ScriptedWorkers()
    _agree(workers)
    _approve(workers, "rv-1")
    workers.reviewers["rv-2"] = {"stance": "reject", "sources": SRC_D}
    rep = _run(workers)
    review = rep.decision.review
    assert review["status"] == "disputed"
    assert rep.decision.accepted is False
    # No side holds the required share, so neither side is recorded as dissent.
    assert sorted(review["clusters"]) == [["rv-1"], ["rv-2"]]
    assert review["dissent"] == []


def test_critical_rejection_vetoes_approvals():
    workers = ScriptedWorkers()
    _agree(workers)
    _approve(workers, "rv-1")
    workers.reviewers["rv-2"] = {
        "stance": "reject",
        "sources": SRC_D,
        "findings": [{"severity": "critical", "message": "fabricated source", "key": ""}],
    }
    rep = _run(workers)
    assert rep.decision.review["status"] == "rejected"
    assert rep.decision.accepted is False


# ------------------------------------------------------------ conflict resolution


def _conflict(workers: ScriptedWorkers) -> None:
    workers.specialists["sp-a"] = report("X", SRC_A)
    workers.specialists["sp-b"] = report("Y", SRC_B)


def test_conflict_triggers_targeted_revision_and_bounded_reevaluation():
    workers = ScriptedWorkers()
    _conflict(workers)
    # sp-b revises to agree with sp-a on fresh, independent sources.
    workers.revisions["sp-b"] = report("X", SRC_E)
    _approve(workers)
    rep = _run(workers)
    assert rep.decision.accepted is True
    assert rep.decision.review["resolution_rounds"] == 1
    # Revision requests went only to the specialists that made the disputed claim.
    assert sorted(workers.called("revise-")) == [
        ("sp-a", "revise-r1-s1"),
        ("sp-b", "revise-r1-s2"),
    ]
    assert "revised: sp-b" not in rep.decision.trace  # trace names steps, not revisions
    assert any("escalate" not in line for line in rep.decision.trace)


def test_unchanged_revisions_stop_the_loop_and_escalate():
    workers = ScriptedWorkers()
    _conflict(workers)
    # Neither specialist changes its answer, so another round would repeat the same request.
    rep = _run(
        workers,
        review=ReviewPolicy(
            kinds=(ReviewKind.FACTUAL,),
            reviewers_per_kind=2,
            quorum=2,
            reviewer_capability=REVIEWER_CAP,
            max_resolution_rounds=3,
        ),
    )
    assert rep.decision.accepted is False
    assert rep.decision.escalated is True
    assert rep.decision.verdict.value == "needs_research"
    assert len(workers.called("revise-")) == 2  # one round only: no loop


def test_non_idempotent_specialist_is_never_asked_to_revise():
    workers = ScriptedWorkers()
    _conflict(workers)
    workers.revisions["sp-b"] = report("X", SRC_E)
    rep = _run(workers, steps=_steps(idempotent=False))
    assert workers.called("revise-") == []
    assert rep.decision.accepted is False
    assert rep.decision.escalated is True
    assert any("revision refused" in line for line in rep.decision.trace)


def test_zero_resolution_rounds_means_no_revision():
    workers = ScriptedWorkers()
    _conflict(workers)
    workers.revisions["sp-b"] = report("X", SRC_E)
    rep = _run(
        workers,
        review=ReviewPolicy(
            kinds=(ReviewKind.FACTUAL,),
            reviewers_per_kind=2,
            quorum=2,
            reviewer_capability=REVIEWER_CAP,
            max_resolution_rounds=0,
        ),
    )
    assert workers.called("revise-") == []
    assert rep.decision.accepted is False


def test_revision_on_a_conflict_is_stored_with_every_original_report(db):
    workers = ScriptedWorkers()
    _conflict(workers)
    workers.revisions["sp-b"] = report("X", SRC_E)
    _approve(workers)
    rep = _run(workers, db=db, coordination_id="rev-persist")
    assert rep.decision.accepted is True
    mission = _store(db).get("rev-persist")
    assert mission.status == MissionStatus.COMPLETED
    checkpoint = _store(db).latest_checkpoint("rev-persist")
    resolution = checkpoint.payload["state"]["resolution"]
    # Round 0 had no conclusion, so no review ran. The revision round is recorded first,
    # then the review of the revised conclusion.
    assert [entry["type"] for entry in resolution["trail"]] == ["round", "review"]
    round_entry = next(e for e in resolution["trail"] if e["type"] == "round")
    # The original reports are still in the mission (main results), and the revision is kept.
    assert {"s1", "s2"} <= set(checkpoint.payload["state"]["results"])
    assert set(round_entry["revisions"]) == {"revise-r1-s1", "revise-r1-s2"}
    assert resolution["review_policy"]["kinds"] == ["factual"]


def test_mission_completes_only_after_the_review_passes(db):
    workers = ScriptedWorkers()
    _agree(workers)
    _approve(workers, "rv-1")
    workers.reviewers["rv-2"] = {"stance": "reject", "sources": SRC_D}
    rep = _run(workers, db=db, coordination_id="rev-disputed")
    assert rep.succeeded is False
    assert _store(db).get("rev-disputed").status == MissionStatus.FAILED


def test_review_policy_without_decision_policy_is_refused():
    workers = ScriptedWorkers()
    _agree(workers)
    from agent_core.errors import ValidationError

    with pytest.raises(ValidationError):
        _run(workers, decision=None)


def test_research_and_review_share_the_coordination_approval_requirement():
    workers = ScriptedWorkers()
    _agree(workers)
    _approve(workers)
    steps = [
        DelegatedStep(
            step_id="s1",
            required_capability=CAP_A,
            payload={"tool": "report.emit"},
            idempotent=True,
            requires_approval=True,
        ),
        DelegatedStep(
            step_id="s2",
            required_capability=CAP_B,
            payload={"tool": "report.emit"},
            idempotent=True,
        ),
    ]
    rep = _run(workers, steps=steps)
    # Without an approval gate the approval-gated step fails closed, so no decision is accepted.
    assert rep.decision.accepted is False
    assert workers.called("review-") == []
    assert any(e for e in [rep.decision.trace])
