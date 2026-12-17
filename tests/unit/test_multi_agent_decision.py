"""Deterministic decision layer: evidence validation, correlation, consensus, verdicts."""

from __future__ import annotations

import json

import pytest

from agent_core.errors import ValidationError
from agent_core.multi_agent.contracts import (
    EvidenceItem,
    EvidenceKind,
    SpecialistReport,
    Stance,
)
from agent_core.multi_agent.decision import (
    DecisionPolicy,
    SpecialistOutcome,
    Verdict,
    evaluate_decision,
)


def fact(key, value, *sources, age=None, confidence=1.0):
    return EvidenceItem(
        claim_key=key,
        value=value,
        kind=EvidenceKind.FACT,
        sources=tuple(sources),
        age_days=age,
        confidence=confidence,
    )


def agree(conclusion, *items):
    return SpecialistReport(stance=Stance.AGREE, conclusion=conclusion, evidence=tuple(items))


def out(agent, report, *, step="s", expertise=1.0, missing=None, round_index=0):
    return SpecialistOutcome(
        step_id=step,
        agent_id=agent,
        expertise=expertise,
        report=report,
        missing_reason=missing,
        round=round_index,
    )


POLICY = DecisionPolicy(min_specialists=2, min_voters=2, min_sources_per_key=2)


# ----------------------------------------------------------- evidence validation


def test_unsupported_facts_never_become_accepted_conclusions():
    outcomes = [
        out("a", agree("approve", fact("rate", "4%"))),  # no sources at all
        out("b", agree("approve", fact("rate", "4%"))),
    ]
    rec = evaluate_decision(outcomes, POLICY)
    assert rec.accepted is False
    assert rec.verdict is not Verdict.ACCEPTED
    assert {agent for agent, _ in rec.unsupported} == {"a", "b"}
    assert {agent for agent, _ in rec.abstentions} == {"a", "b"}


def test_assumptions_are_reported_and_not_compared_as_facts():
    assumption = EvidenceItem(
        claim_key="rate", value="4%", kind=EvidenceKind.ASSUMPTION, sources=("doc-1",)
    )
    rec = evaluate_decision(
        [
            out("a", agree("x", assumption, fact("cpi", "2%", "src-1", "src-2"))),
            out("b", agree("x", fact("cpi", "2%", "src-3", "src-4"))),
        ],
        POLICY,
    )
    assert "rate" not in {f.key for f in rec.findings}
    assert ("a", "rate", "4%") in rec.assumptions
    assert "cpi" in {f.key for f in rec.findings}


def test_stale_evidence_is_down_weighted_below_fresh_evidence():
    fresh = evaluate_decision(
        [
            out("a", agree("x", fact("k", "v", "s1", "s2", age=1))),
            out("b", agree("x", fact("k", "v", "s3", "s4", age=1))),
        ],
        POLICY,
    )
    stale = evaluate_decision(
        [
            out("a", agree("x", fact("k", "v", "s1", "s2", age=900))),
            out("b", agree("x", fact("k", "v", "s3", "s4", age=900))),
        ],
        DecisionPolicy(min_specialists=2, min_voters=2, max_age_days=365),
    )
    assert fresh.accepted and stale.accepted
    assert stale.support["x"] < fresh.support["x"]


def test_weak_evidence_below_min_quality_abstains_as_weak():
    weak = EvidenceItem(
        claim_key="k", value="v", kind=EvidenceKind.FACT, sources=("s",), confidence=0.1
    )
    rec = evaluate_decision(
        [out("a", agree("x", weak)), out("b", agree("x", fact("k", "v", "s1", "s2")))],
        DecisionPolicy(min_specialists=2, min_voters=1, min_quality=0.2),
    )
    assert ("a", "weak_evidence") in rec.abstentions


# ----------------------------------------------------------- duplicate sources


def test_specialists_citing_the_same_sources_vote_once():
    shared = fact("rate", "4%", "doc-1", "doc-2")
    single = evaluate_decision(
        [
            out("a", agree("approve", shared)),
            out("c", agree("reject", fact("rate", "3%", "doc-9", "doc-10"))),
        ],
        DecisionPolicy(min_specialists=1, min_voters=1),
    )
    doubled = evaluate_decision(
        [
            out("a", agree("approve", shared)),
            out("b", agree("approve", shared)),
            out("c", agree("reject", fact("rate", "3%", "doc-9", "doc-10"))),
        ],
        POLICY,
    )
    # b repeats a's sources, so it adds no weight: "approve" is still one vote.
    assert doubled.support["approve"] == single.support["approve"]
    assert ("a", "b") in doubled.voter_clusters


def test_duplicate_sources_do_not_create_corroboration_for_a_key():
    same = fact("rate", "4%", "doc-1")
    rec = evaluate_decision(
        [out("a", agree("x", same)), out("b", agree("x", same))],
        DecisionPolicy(min_specialists=2, min_voters=1, min_sources_per_key=2),
    )
    finding = next(f for f in rec.findings if f.key == "rate")
    assert finding.distinct_sources == 1  # one underlying source, however many agents cite it


def test_correlated_members_that_disagree_do_not_vote():
    shared = ("doc-1", "doc-2")
    rec = evaluate_decision(
        [
            out("a", agree("approve", fact("k", "v", *shared))),
            out("b", agree("reject", fact("k", "v", *shared))),
            out("c", agree("approve", fact("q", "w", "doc-9", "doc-8"))),
            out("d", agree("approve", fact("q", "w", "doc-7", "doc-6"))),
        ],
        DecisionPolicy(min_specialists=2, min_voters=2, min_sources_per_key=2),
    )
    # a and b share sources but disagree: their cluster cannot vote for either option.
    assert ("a", "correlated_disagreement") in rec.abstentions
    assert ("b", "correlated_disagreement") in rec.abstentions
    assert "reject" not in rec.support


# ------------------------------------------------------------- conflicts


def test_conflicting_sources_block_acceptance_and_require_research():
    outcomes = [
        out("a", agree("approve", fact("rate", "4%", "doc-1", "doc-2"))),
        out("b", agree("approve", fact("rate", "4%", "doc-3", "doc-4"))),
        out("c", agree("approve", fact("rate", "3%", "doc-5", "doc-6"))),
    ]
    rec = evaluate_decision(outcomes, POLICY)
    assert "rate" in rec.conflicts
    assert rec.verdict is Verdict.NEEDS_RESEARCH
    assert rec.accepted is False
    # Majority agreement is not treated as proof: the minority finding is preserved.
    finding = next(f for f in rec.findings if f.key == "rate")
    assert set(finding.sources_by_value) == {"3%", "4%"}


def test_missing_required_key_needs_research():
    rec = evaluate_decision(
        [
            out("a", agree("x", fact("k", "v", "s1", "s2"))),
            out("b", agree("x", fact("k", "v", "s3", "s4"))),
        ],
        DecisionPolicy(min_specialists=2, min_voters=2, required_keys=("needed",)),
    )
    assert "needed" in rec.missing_evidence
    assert rec.verdict is Verdict.NEEDS_RESEARCH


# ------------------------------------------------------- consensus and verdicts


def test_agreement_of_independent_corroborated_specialists_is_accepted():
    rec = evaluate_decision(
        [
            out("a", agree("approve", fact("k", "v", "s1", "s2"))),
            out("b", agree("approve", fact("k", "v", "s3", "s4"))),
            out("c", agree("approve", fact("k", "v", "s5", "s6"))),
        ],
        POLICY,
    )
    assert rec.accepted is True
    assert rec.verdict is Verdict.ACCEPTED
    assert rec.conclusion == "approve"
    assert rec.dissent == {}
    assert rec.reasons  # the acceptance reason is recorded


def test_abstention_and_insufficient_evidence_are_recorded_not_voted():
    rec = evaluate_decision(
        [
            out("a", agree("approve", fact("k", "v", "s1", "s2"))),
            out("b", agree("approve", fact("k", "v", "s3", "s4"))),
            out("c", SpecialistReport(stance=Stance.ABSTAIN)),
            out("d", SpecialistReport(stance=Stance.INSUFFICIENT)),
        ],
        POLICY,
    )
    assert ("c", "abstain") in rec.abstentions
    assert ("d", "insufficient") in rec.abstentions
    assert rec.accepted is True


def test_failed_specialists_are_missing_and_never_corrupt_consensus():
    rec = evaluate_decision(
        [
            out("a", agree("approve", fact("k", "v", "s1", "s2"))),
            out("b", agree("approve", fact("k", "v", "s3", "s4"))),
            out("c", None, missing="timeout"),
            out("d", None, missing="worker_unavailable"),
        ],
        POLICY,
    )
    assert ("c", "timeout") in rec.missing_specialists
    assert ("d", "worker_unavailable") in rec.missing_specialists
    assert rec.accepted is True
    assert rec.partial is True


def test_partial_responses_below_quorum_yield_no_quorum():
    rec = evaluate_decision(
        [
            out("a", agree("approve", fact("k", "v", "s1", "s2"))),
            out("b", None, missing="failed"),
        ],
        POLICY,
    )
    assert rec.verdict is Verdict.NO_QUORUM
    assert rec.accepted is False


def test_require_all_specialists_rejects_a_partial_run():
    rec = evaluate_decision(
        [
            out("a", agree("approve", fact("k", "v", "s1", "s2"))),
            out("b", agree("approve", fact("k", "v", "s3", "s4"))),
            out("c", None, missing="timeout"),
        ],
        DecisionPolicy(min_specialists=2, min_voters=2, require_all_specialists=True),
    )
    assert rec.verdict is Verdict.NO_QUORUM


def test_a_tie_is_no_consensus_not_a_winner():
    rec = evaluate_decision(
        [
            out("a", agree("approve", fact("k", "v", "s1", "s2"))),
            out("b", agree("reject", fact("k", "v", "s3", "s4"))),
        ],
        POLICY,
    )
    assert rec.verdict is Verdict.NO_CONSENSUS
    assert rec.conclusion is None
    assert rec.accepted is False


# ------------------------------------------------------------ thresholds


def test_threshold_boundary_is_inclusive_at_two_thirds():
    # approve share = 2 / (2 + 1) == 2/3 exactly: meets a 2/3 threshold.
    at = evaluate_decision(
        [
            out("a", agree("approve", fact("k", "v", "s1", "s2")), expertise=2.0),
            out("c", agree("reject", fact("k", "v", "s5", "s6")), expertise=1.0),
        ],
        DecisionPolicy(min_specialists=2, min_voters=2, threshold=2.0 / 3.0),
    )
    assert at.accepted is True


def test_threshold_boundary_just_below_is_not_accepted():
    below = evaluate_decision(
        [
            out("a", agree("approve", fact("k", "v", "s1", "s2")), expertise=1.9),
            out("c", agree("reject", fact("k", "v", "s5", "s6")), expertise=1.1),
        ],
        DecisionPolicy(min_specialists=2, min_voters=2, threshold=2.0 / 3.0),
    )
    assert below.accepted is False
    assert below.verdict is Verdict.NO_CONSENSUS


def test_quorum_boundary_min_voters():
    base = [
        out("a", agree("x", fact("k", "v", "s1", "s2"))),
        out("b", agree("x", fact("k", "v", "s3", "s4"))),
    ]
    assert evaluate_decision(base, DecisionPolicy(min_specialists=2, min_voters=2)).accepted
    assert not evaluate_decision(base, DecisionPolicy(min_specialists=2, min_voters=3)).accepted


def test_one_vote_per_agent_latest_round_wins_and_is_traced():
    first = out("a", agree("reject", fact("k", "v", "s1", "s2")), round_index=0)
    revised = out("a", agree("approve", fact("k", "v", "s9", "s8")), round_index=1)
    other = out("b", agree("approve", fact("k", "v", "s3", "s4")))
    rec = evaluate_decision([first, revised, other], POLICY)
    assert rec.conclusion == "approve"
    assert any("revised" in line for line in rec.trace)


def test_invalid_policy_values_are_rejected():
    with pytest.raises(ValidationError):
        DecisionPolicy(threshold=0.4)
    with pytest.raises(ValidationError):
        DecisionPolicy(min_specialists=0)
    with pytest.raises(ValidationError):
        DecisionPolicy(min_quality=1.5)


def test_decision_is_deterministic_and_order_independent():
    outcomes = [
        out("a", agree("approve", fact("k", "v", "s1", "s2"))),
        out("b", agree("approve", fact("k", "v", "s3", "s4"))),
        out("c", agree("reject", fact("k", "v", "s5", "s6"))),
    ]
    assert (
        evaluate_decision(outcomes, POLICY).to_dict()
        == evaluate_decision(list(reversed(outcomes)), POLICY).to_dict()
    )


def test_decision_record_serialises_to_plain_json_types():
    rec = evaluate_decision(
        [
            out("a", agree("x", fact("k", "v", "s1", "s2"))),
            out("b", agree("x", fact("k", "v", "s3", "s4"))),
        ],
        DecisionPolicy(min_specialists=2, min_voters=2),
    )
    json.dumps(rec.to_dict())


def test_opinion_or_assumption_only_reports_cannot_vote_on_a_fact():
    """Sourced opinions are reported, never compared, so they must not decide a conclusion."""

    def opinion(*sources):
        return EvidenceItem(
            claim_key="x",
            value="y",
            kind=EvidenceKind.OPINION,
            sources=sources,
            age_days=1.0,
        )

    rec = evaluate_decision(
        [
            out("a", agree("approve", opinion("d1", "d2"))),
            out("b", agree("approve", opinion("d3", "d4"))),
        ],
        DecisionPolicy(min_specialists=2, min_voters=2),
    )
    assert rec.accepted is False
    assert rec.verdict is Verdict.NO_QUORUM
    assert {reason for _, reason in rec.abstentions} == {"no_comparable_evidence"}
    assert len(rec.opinions) == 2  # still preserved for the reader
