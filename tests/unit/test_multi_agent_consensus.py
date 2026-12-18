"""Evidence comparison and specialist consensus (pure, deterministic)."""

from __future__ import annotations

import pytest

from agent_core.errors import ValidationError
from agent_core.multi_agent.consensus import (
    Claim,
    ConsensusOutcome,
    ConsensusPolicy,
    FindingStatus,
    Vote,
    compare_evidence,
    evaluate_consensus,
)

# ------------------------------------------------------------------ evidence


def test_agreement_across_two_distinct_sources():
    findings = compare_evidence([Claim("a", "rate", "4.1%"), Claim("b", "rate", "4.1%")])
    assert findings[0].status is FindingStatus.AGREED
    assert findings[0].distinct_sources == 2


def test_conflicting_values_are_reported_not_resolved():
    findings = compare_evidence(
        [
            Claim("a", "rate", "4.1%", confidence=0.99),
            Claim("b", "rate", "3.9%", confidence=0.10),
        ]
    )
    finding = findings[0]
    assert finding.status is FindingStatus.CONFLICTING
    assert set(finding.sources_by_value) == {"3.9%", "4.1%"}


def test_one_source_repeating_itself_is_not_corroboration():
    findings = compare_evidence(
        [Claim("a", "rate", "4.1%"), Claim("a", "rate", "4.1%"), Claim("a", "rate", "4.1%")],
        min_sources=2,
    )
    assert findings[0].status is FindingStatus.INSUFFICIENT
    assert findings[0].distinct_sources == 1


def test_single_source_is_insufficient_under_default_threshold():
    findings = compare_evidence([Claim("a", "k", "v")])
    assert findings[0].status is FindingStatus.INSUFFICIENT


def test_findings_are_sorted_by_key_for_stable_reports():
    findings = compare_evidence(
        [Claim("a", "z", "1"), Claim("b", "z", "1"), Claim("a", "a", "1"), Claim("b", "a", "1")]
    )
    assert [f.key for f in findings] == ["a", "z"]


def test_claim_validation():
    with pytest.raises(ValidationError):
        Claim("", "k", "v")
    with pytest.raises(ValidationError):
        Claim("a", "k", "v", confidence=1.5)
    with pytest.raises(ValidationError):
        Claim("a", "k", "v", confidence=float("nan"))


# ----------------------------------------------------------------- consensus


def test_unanimous_quorum_decides():
    result = evaluate_consensus(
        [Vote("s1", "approve"), Vote("s2", "approve"), Vote("s3", "approve")]
    )
    assert result.outcome is ConsensusOutcome.DECIDED
    assert result.option == "approve"
    assert result.dissenters == ()


def test_below_quorum_never_decides_even_if_unanimous():
    result = evaluate_consensus([Vote("s1", "approve"), Vote("s2", "approve")])
    assert result.outcome is ConsensusOutcome.NO_QUORUM
    assert result.option is None


def test_tie_is_no_consensus():
    result = evaluate_consensus(
        [Vote("s1", "a"), Vote("s2", "a"), Vote("s3", "b"), Vote("s4", "b")],
        ConsensusPolicy(min_voters=4, threshold=0.5000001),
    )
    assert result.outcome is ConsensusOutcome.NO_CONSENSUS


def test_plurality_below_supermajority_is_no_consensus():
    result = evaluate_consensus(
        [Vote("s1", "a"), Vote("s2", "a"), Vote("s3", "b"), Vote("s4", "c")],
        ConsensusPolicy(min_voters=3, threshold=2 / 3),
    )
    assert result.outcome is ConsensusOutcome.NO_CONSENSUS


def test_weighted_majority_can_decide_and_names_dissenters():
    result = evaluate_consensus(
        [Vote("senior", "a", weight=3.0), Vote("junior1", "b"), Vote("junior2", "b")],
        ConsensusPolicy(min_voters=3, threshold=0.6),
    )
    assert result.outcome is ConsensusOutcome.DECIDED
    assert result.option == "a"
    assert result.dissenters == ("junior1", "junior2")


def test_duplicate_voter_is_rejected():
    with pytest.raises(ValidationError):
        evaluate_consensus([Vote("s1", "a"), Vote("s1", "b"), Vote("s2", "a")])


def test_vote_and_policy_validation():
    with pytest.raises(ValidationError):
        Vote("s1", "a", weight=0)
    with pytest.raises(ValidationError):
        Vote("s1", "a", weight=float("inf"))
    with pytest.raises(ValidationError):
        ConsensusPolicy(threshold=0.5)
    with pytest.raises(ValidationError):
        ConsensusPolicy(min_voters=0)


def test_no_votes_is_no_quorum_not_a_crash():
    result = evaluate_consensus([], ConsensusPolicy(min_voters=1))
    assert result.outcome is ConsensusOutcome.NO_QUORUM


def test_evaluation_is_deterministic_regardless_of_vote_order():
    votes = [Vote("s3", "b"), Vote("s1", "a"), Vote("s2", "a")]
    first = evaluate_consensus(votes, ConsensusPolicy(min_voters=3, threshold=0.6))
    second = evaluate_consensus(list(reversed(votes)), ConsensusPolicy(min_voters=3, threshold=0.6))
    assert first == second
