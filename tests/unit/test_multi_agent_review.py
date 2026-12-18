"""Pure review rules: policy validation, report parsing, independence, quorum and targeting.

These tests run the decision logic directly, with no Supervisor and no workers.
"""

from __future__ import annotations

import json

import pytest

from agent_core.errors import ValidationError
from agent_core.multi_agent.contracts import EvidenceItem, EvidenceKind, SpecialistReport
from agent_core.multi_agent.decision import SpecialistOutcome
from agent_core.multi_agent.review import (
    EXCLUDE_COPIED,
    EXCLUDE_DUPLICATE,
    EXCLUDE_NO_REPORT,
    EXCLUDE_SELF_REVIEW,
    EXCLUDE_UNSUPPORTED,
    EXCLUDE_WRONG_SUBJECT,
    ReviewFinding,
    ReviewKind,
    ReviewPolicy,
    ReviewReport,
    ReviewStance,
    ReviewStatus,
    ReviewSubmission,
    Severity,
    disputed_claim_keys,
    evaluate_reviews,
    parse_review,
    revision_targets,
)

SUBJECT = frozenset({"https://s/a", "https://s/b"})
POLICY = ReviewPolicy(kinds=(ReviewKind.FACTUAL,), reviewers_per_kind=3, quorum=2)


def _ev(sources, key="market", value="X") -> EvidenceItem:
    return EvidenceItem(claim_key=key, value=value, kind=EvidenceKind.FACT, sources=tuple(sources))


def _review(
    stance="approve",
    sources=("https://r/1", "https://r/2"),
    reviewed="X",
    findings=(),
    kind=ReviewKind.FACTUAL,
) -> ReviewReport:
    return ReviewReport(
        kind=kind,
        stance=ReviewStance(stance),
        reviewed_conclusion=reviewed,
        findings=tuple(findings),
        evidence=(_ev(sources),) if sources else (),
    )


def _sub(agent, report, step=None, kind=ReviewKind.FACTUAL) -> ReviewSubmission:
    return ReviewSubmission(
        kind=kind,
        step_id=step or f"review-{agent}",
        reviewer_agent_id=agent,
        report=report,
    )


def _evaluate(subs, policy=POLICY, subject_agents=("sp-a", "sp-b"), conclusion="X"):
    return evaluate_reviews(
        subs,
        policy=policy,
        subject_agents=subject_agents,
        subject_sources=SUBJECT,
        subject_conclusion=conclusion,
    )


# ----------------------------------------------------------------- policy


class TestReviewPolicy:
    def test_round_trips_through_its_dict_form(self):
        policy = ReviewPolicy(
            kinds=(ReviewKind.CODE, ReviewKind.SECURITY),
            reviewers_per_kind=3,
            quorum=2,
            approval_threshold=0.75,
            max_source_overlap=0.6,
            review_tool="review.emit",
            max_resolution_rounds=2,
            reviewer_weights=(("rv-1", 2.0),),
        )
        assert ReviewPolicy.from_dict(policy.to_dict()) == policy

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"kinds": ()},
            {"kinds": (ReviewKind.CODE, ReviewKind.CODE)},
            {"reviewers_per_kind": 0},
            {"reviewers_per_kind": 6},
            {"quorum": 3, "reviewers_per_kind": 2},
            {"quorum": 0},
            {"approval_threshold": 0.5},
            {"approval_threshold": 1.5},
            {"max_source_overlap": 0.0},
            {"max_resolution_rounds": 4},
            {"reviewer_capability": " "},
            {"reviewer_weights": (("rv-1", 0.0),)},
        ],
    )
    def test_invalid_values_are_refused(self, kwargs):
        with pytest.raises(ValidationError):
            ReviewPolicy(**kwargs)

    def test_unknown_field_and_bad_types_are_refused(self):
        with pytest.raises(ValidationError):
            ReviewPolicy.from_dict({"quorum": 1, "nonsense": True})
        with pytest.raises(ValidationError):
            ReviewPolicy.from_dict({"quorum": True})
        with pytest.raises(ValidationError):
            ReviewPolicy.from_dict({"kinds": ["astrology"]})
        with pytest.raises(ValidationError):
            ReviewPolicy.from_dict({"version": 99})


# ------------------------------------------------------------------ parsing


class TestParseReview:
    def test_parses_a_mapping_and_its_json_text(self):
        data = _review(findings=(ReviewFinding(Severity.LOW, "minor", "market"),)).to_dict()
        assert parse_review(data) == parse_review(json.dumps(data))

    def test_plain_text_and_specialist_reports_are_not_reviews(self):
        assert parse_review("looks fine") is None
        assert parse_review({"stance": "agree", "conclusion": "X"}) is None
        assert parse_review(SpecialistReport(conclusion="X")) is None

    def test_malformed_review_is_not_a_review(self):
        assert parse_review({"type": "review", "kind": "nope", "stance": "approve"}) is None
        assert parse_review("{not json") is None


# ------------------------------------------------------------- independence


class TestIndependence:
    def test_a_reviewer_of_the_subject_is_excluded(self):
        outcome = _evaluate([_sub("sp-a", _review())])
        assert outcome.excluded == (("review-sp-a", "sp-a", EXCLUDE_SELF_REVIEW),)
        assert outcome.status is ReviewStatus.NO_QUORUM

    def test_a_second_review_by_the_same_agent_is_excluded(self):
        outcome = _evaluate(
            [_sub("rv-1", _review(), step="review-a"), _sub("rv-1", _review(), step="review-b")]
        )
        assert [reason for *_, reason in outcome.excluded] == [EXCLUDE_DUPLICATE]

    def test_a_review_of_another_conclusion_is_excluded(self):
        outcome = _evaluate([_sub("rv-1", _review(reviewed="Y"))])
        assert outcome.excluded[0][2] == EXCLUDE_WRONG_SUBJECT

    def test_an_approval_that_cites_only_the_subject_sources_is_a_copy(self):
        copied = _review(sources=tuple(sorted(SUBJECT)))
        outcome = _evaluate([_sub("rv-1", copied)])
        assert outcome.excluded[0][2] == EXCLUDE_COPIED

    def test_an_approval_overlapping_the_subject_above_the_threshold_is_a_copy(self):
        # Ten subject sources; the reviewer cites nine of them plus one new source.
        # Jaccard = 9 / 11 ~ 0.82 >= 0.8, so it is a copy, not a review.
        subject = frozenset(f"https://s/{i}" for i in range(10))
        cited = tuple(sorted(subject))[:9] + ("https://r/new",)
        outcome = evaluate_reviews(
            [_sub("rv-1", _review(sources=cited))],
            policy=POLICY,
            subject_agents=("sp-a",),
            subject_sources=subject,
            subject_conclusion="X",
        )
        assert outcome.excluded[0][2] == EXCLUDE_COPIED

    def test_an_approval_without_sources_is_unsupported(self):
        outcome = _evaluate([_sub("rv-1", _review(sources=()))])
        assert outcome.excluded[0][2] == EXCLUDE_UNSUPPORTED

    def test_a_rejection_may_cite_the_subject_sources(self):
        # A critique grounded in the subject's own sources is allowed. Only approvals copy.
        rejection = _review(stance="reject", sources=tuple(sorted(SUBJECT)))
        outcome = _evaluate([_sub("rv-1", rejection)])
        assert outcome.excluded == ()

    def test_missing_report_is_excluded_with_its_reason(self):
        sub = ReviewSubmission(
            kind=ReviewKind.FACTUAL,
            step_id="review-x",
            reviewer_agent_id="rv-1",
            report=None,
            missing_reason="expired",
        )
        outcome = _evaluate([sub])
        assert outcome.excluded == (("review-x", "rv-1", "expired"),)

    def test_plain_text_without_a_reason_is_no_report(self):
        sub = ReviewSubmission(
            kind=ReviewKind.FACTUAL, step_id="review-x", reviewer_agent_id="rv-1", report=None
        )
        assert _evaluate([sub]).excluded[0][2] == EXCLUDE_NO_REPORT


# ------------------------------------------------------------ quorum and votes


class TestVerdict:
    def test_two_independent_approvals_meet_quorum(self):
        outcome = _evaluate(
            [
                _sub("rv-1", _review(sources=("https://r/1",))),
                _sub("rv-2", _review(sources=("https://r/9",))),
            ]
        )
        assert outcome.status is ReviewStatus.APPROVED
        assert outcome.kinds == {"factual": ReviewStatus.APPROVED}

    def test_correlated_reviewers_are_one_cluster_and_one_vote(self):
        shared = ("https://r/1", "https://r/2")
        outcome = _evaluate(
            [_sub("rv-1", _review(sources=shared)), _sub("rv-2", _review(sources=shared))]
        )
        assert outcome.clusters == (("rv-1", "rv-2"),)
        assert outcome.status is ReviewStatus.NO_QUORUM

    def test_abstentions_do_not_count_toward_quorum(self):
        outcome = _evaluate(
            [
                _sub("rv-1", _review(stance="abstain", sources=())),
                _sub("rv-2", _review(sources=("https://r/9",))),
            ]
        )
        assert outcome.status is ReviewStatus.NO_QUORUM
        assert ("review-rv-1", "rv-1", "abstained") in outcome.excluded

    def test_weighted_approvals_can_decide_against_a_count(self):
        weighted = ReviewPolicy(
            kinds=(ReviewKind.FACTUAL,),
            reviewers_per_kind=2,
            quorum=2,
            reviewer_weights=(("senior", 5.0),),
        )
        outcome = _evaluate(
            [
                _sub("senior", _review(sources=("https://r/1",))),
                _sub("junior", _review(stance="reject", sources=("https://r/9",))),
            ],
            policy=weighted,
        )
        assert outcome.status is ReviewStatus.APPROVED
        assert outcome.approve_weight == 5.0 and outcome.reject_weight == 1.0

    def test_split_votes_are_disputed_not_approved(self):
        outcome = _evaluate(
            [
                _sub("rv-1", _review(sources=("https://r/1",))),
                _sub("rv-2", _review(stance="reject", sources=("https://r/9",))),
            ]
        )
        assert outcome.status is ReviewStatus.DISPUTED
        assert outcome.dissent == ()

    def test_critical_rejection_vetoes_the_approvals(self):
        critical = ReviewFinding(Severity.CRITICAL, "fabricated source", "")
        outcome = _evaluate(
            [
                _sub("rv-1", _review(sources=("https://r/1",))),
                _sub("rv-2", _review(sources=("https://r/9",))),
                _sub(
                    "rv-3", _review(stance="reject", sources=("https://r/8",), findings=(critical,))
                ),
            ]
        )
        assert outcome.status is ReviewStatus.REJECTED

    def test_no_submissions_is_no_quorum_not_approval(self):
        outcome = _evaluate([])
        assert outcome.status is ReviewStatus.NO_QUORUM
        assert "no reviewer reports were received" in outcome.reasons

    def test_no_conclusion_means_nothing_was_reviewed(self):
        outcome = _evaluate([_sub("rv-1", _review())], conclusion=None)
        assert outcome.status is ReviewStatus.NOT_REVIEWED

    def test_result_is_independent_of_submission_order(self):
        subs = [
            _sub("rv-1", _review(sources=("https://r/1",)), step="review-a"),
            _sub("rv-2", _review(stance="reject", sources=("https://r/9",)), step="review-b"),
            _sub("rv-3", _review(sources=("https://r/5",)), step="review-c"),
        ]
        forward = _evaluate(subs).to_dict()
        backward = _evaluate(list(reversed(subs))).to_dict()
        assert forward == backward

    def test_disputed_keys_come_only_from_counted_rejections(self):
        finding = ReviewFinding(Severity.MEDIUM, "weak sourcing", "market")
        outcome = _evaluate(
            [
                _sub("rv-1", _review(sources=("https://r/1",))),
                _sub(
                    "rv-2", _review(stance="reject", sources=("https://r/9",), findings=(finding,))
                ),
                _sub("rv-3", _review(stance="reject", sources=("https://r/8",))),
            ]
        )
        assert outcome.disputed_keys == ("market",)


# ---------------------------------------------------------------- revision


def _outcome(agent, step, conclusion, keys, round_index=0):
    evidence = tuple(_ev(["https://e/1"], key=k, value=conclusion) for k in keys)
    report = SpecialistReport(conclusion=conclusion, evidence=evidence)
    return SpecialistOutcome(step_id=step, agent_id=agent, report=report, round=round_index)


class TestRevisionTargeting:
    def test_only_specialists_naming_a_disputed_key_are_targeted(self):
        outcomes = [
            _outcome("sp-a", "s1", "X", ["market"]),
            _outcome("sp-b", "s2", "Y", ["market"]),
            _outcome("sp-c", "s3", "Z", ["weather"]),
        ]
        targets = revision_targets(["market"], outcomes)
        assert [(t.agent_id, t.step_id) for t in targets] == [("sp-a", "s1"), ("sp-b", "s2")]

    def test_the_latest_usable_report_is_the_one_revised(self):
        outcomes = [
            _outcome("sp-a", "s1", "X", ["market"], round_index=0),
            _outcome("sp-a", "r1", "Y", ["market"], round_index=1),
        ]
        targets = revision_targets(["market"], outcomes)
        assert [(t.agent_id, t.step_id) for t in targets] == [("sp-a", "r1")]

    def test_no_disputed_keys_means_no_revision(self):
        assert revision_targets([], [_outcome("sp-a", "s1", "X", ["market"])]) == ()

    def test_disputed_keys_union_conflicts_and_review_disputes(self):
        from agent_core.multi_agent.decision import DecisionRecord, Verdict

        decision = DecisionRecord(
            verdict=Verdict.NEEDS_RESEARCH,
            accepted=False,
            conclusion=None,
            support={},
            dissent={},
            voter_clusters=(),
            abstentions=(),
            missing_specialists=(),
            unsupported=(),
            assumptions=(),
            opinions=(),
            findings=(),
            conflicts=("market",),
            missing_evidence=(),
            partial=False,
            reasons=(),
        )
        review = evaluate_reviews(
            [],
            policy=POLICY,
            subject_agents=(),
            subject_sources=frozenset(),
            subject_conclusion=None,
        )
        assert disputed_claim_keys(decision, review) == ("market",)
