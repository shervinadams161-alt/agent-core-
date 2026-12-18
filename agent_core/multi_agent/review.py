"""Independent review and conflict resolution (Mission 2).

This module is pure and deterministic. It decides *what counts*: which reviewer reports
are independent, how they cluster, what the review verdict is, and which specialists a
disputed claim points at. It does not decide consensus. Consensus stays in
:func:`decision.evaluate_decision`, which the Supervisor re-runs after every resolution
round. The Supervisor dispatches the reviewer and revision steps (see
``SupervisorAgent._decide``), so they use the same executor, budget, deadline, and
approval controls as every other step.

Independence rules (applied to every reviewer report before it can count):

* ``self_review``: the reviewer is one of the agents whose work is being reviewed.
* ``duplicate_reviewer``: the same agent submitted two reviews of the same kind.
* ``wrong_subject``: the report does not review the conclusion that was submitted.
* ``copied_conclusion``: an approval cites only sources the subject already cites, or its
  sources overlap the subject's above ``max_source_overlap``. Repeating a conclusion is
  not a review.
* ``unsupported_approval``: an approval cites no sources at all.

Reviewers whose sources overlap each other above ``max_source_overlap`` form one cluster
and cast one vote, the same correlation rule the decision layer uses for specialists.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..errors import ValidationError
from .contracts import MAX_RATIONALE_CHARS, EvidenceItem
from .decision import DecisionRecord, SpecialistOutcome

REVIEW_POLICY_VERSION = 1
MAX_RESOLUTION_ROUNDS_CAP = 3
MAX_REVIEWERS_PER_KIND = 5
MAX_REVIEW_FINDINGS = 20
MAX_REVIEW_RECOMMENDATIONS = 10
MAX_REVIEW_TEXT = 500
MAX_REVIEW_EVIDENCE = 20
MAX_REVIEW_KINDS = 6
_REVIEW_TYPE = "review"


class ReviewKind(StrEnum):
    CODE = "code"
    RESEARCH = "research"
    REASONING = "reasoning"
    SECURITY = "security"
    FACTUAL = "factual"
    OUTPUT_QUALITY = "output_quality"


class ReviewStance(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    ABSTAIN = "abstain"


class Severity(StrEnum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class ReviewStatus(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"
    DISPUTED = "disputed"
    NO_QUORUM = "no_quorum"
    NOT_REVIEWED = "not_reviewed"


# Reasons a review report is excluded before it can count.
EXCLUDE_SELF_REVIEW = "self_review"
EXCLUDE_DUPLICATE = "duplicate_reviewer"
EXCLUDE_WRONG_SUBJECT = "wrong_subject"
EXCLUDE_COPIED = "copied_conclusion"
EXCLUDE_UNSUPPORTED = "unsupported_approval"
EXCLUDE_NO_REPORT = "no_report"
ABSTAINED = "abstained"
CORRELATED_DISAGREEMENT = "correlated_disagreement"


def _text(value: Any, name: str, limit: int = MAX_REVIEW_TEXT) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be a string")
    if len(value) > limit:
        raise ValidationError(f"{name} is too long")
    return value


@dataclass(frozen=True, slots=True)
class ReviewFinding:
    """One problem a reviewer found. ``key`` names the disputed claim when there is one."""

    severity: Severity
    message: str
    key: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.severity, Severity):
            object.__setattr__(self, "severity", Severity(self.severity))
        _text(self.message, "finding message")
        _text(self.key, "finding key", 120)

    def to_dict(self) -> dict[str, Any]:
        return {"key": self.key, "severity": self.severity.value, "message": self.message}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ReviewFinding:
        return cls(
            severity=Severity(str(raw.get("severity", "info"))),
            message=_text(raw.get("message", ""), "finding message"),
            key=_text(raw.get("key", ""), "finding key", 120),
        )


@dataclass(frozen=True, slots=True)
class ReviewReport:
    """A reviewer's structured judgement of one proposed conclusion."""

    kind: ReviewKind
    stance: ReviewStance
    #: The conclusion the reviewer says it reviewed. Must match the submitted conclusion.
    reviewed_conclusion: str | None
    confidence: float = 1.0
    findings: tuple[ReviewFinding, ...] = ()
    evidence: tuple[EvidenceItem, ...] = ()
    recommendations: tuple[str, ...] = ()
    rationale: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ReviewKind):
            object.__setattr__(self, "kind", ReviewKind(self.kind))
        if not isinstance(self.stance, ReviewStance):
            object.__setattr__(self, "stance", ReviewStance(self.stance))
        if not (math.isfinite(self.confidence) and 0.0 <= self.confidence <= 1.0):
            raise ValidationError("review confidence must be within [0, 1]")
        if len(self.findings) > MAX_REVIEW_FINDINGS:
            raise ValidationError("too many review findings")
        if len(self.evidence) > MAX_REVIEW_EVIDENCE:
            raise ValidationError("too many review evidence items")
        if len(self.recommendations) > MAX_REVIEW_RECOMMENDATIONS:
            raise ValidationError("too many review recommendations")
        for rec in self.recommendations:
            _text(rec, "recommendation")
        if len(self.rationale) > MAX_RATIONALE_CHARS:
            raise ValidationError("review rationale is too long")
        conclusion = self.reviewed_conclusion
        if conclusion is not None:
            conclusion = conclusion.strip() or None
        object.__setattr__(self, "reviewed_conclusion", conclusion)
        object.__setattr__(self, "findings", tuple(self.findings))
        object.__setattr__(self, "evidence", tuple(self.evidence))
        object.__setattr__(self, "recommendations", tuple(self.recommendations))

    def source_set(self) -> frozenset[str]:
        return frozenset(s for item in self.evidence for s in item.sources)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": _REVIEW_TYPE,
            "kind": self.kind.value,
            "stance": self.stance.value,
            "reviewed_conclusion": self.reviewed_conclusion,
            "confidence": self.confidence,
            "findings": [f.to_dict() for f in self.findings],
            "evidence": [e.to_dict() for e in self.evidence],
            "recommendations": list(self.recommendations),
            "rationale": self.rationale,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ReviewReport:
        if raw.get("type") != _REVIEW_TYPE:
            raise ValidationError("not a review report")
        conclusion = raw.get("reviewed_conclusion")
        return cls(
            kind=ReviewKind(str(raw.get("kind", ""))),
            stance=ReviewStance(str(raw.get("stance", ""))),
            reviewed_conclusion=None if conclusion is None else str(conclusion),
            confidence=float(raw.get("confidence", 1.0)),
            findings=tuple(ReviewFinding.from_dict(f) for f in raw.get("findings", [])),
            evidence=tuple(EvidenceItem.from_dict(e) for e in raw.get("evidence", [])),
            recommendations=tuple(str(r) for r in raw.get("recommendations", [])),
            rationale=str(raw.get("rationale", "")),
        )


def parse_review(value: Any) -> ReviewReport | None:
    """Recognise a review report in worker output (a mapping or its JSON text), or None.

    Anything else is not a review: it never counts as one, and the reviewer is recorded
    as ``no_report``.
    """
    if isinstance(value, ReviewReport):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text.startswith("{"):
            return None
        try:
            value = json.loads(text)
        except ValueError:
            return None
    if isinstance(value, Mapping) and value.get("type") == _REVIEW_TYPE:
        try:
            return ReviewReport.from_dict(value)
        except (ValidationError, ValueError, TypeError, KeyError):
            return None
    return None


@dataclass(frozen=True, slots=True)
class ReviewPolicy:
    """How independent review runs. Validated when built; round-trips through a dict."""

    kinds: tuple[ReviewKind, ...] = (ReviewKind.FACTUAL,)
    #: Reviewers dispatched for each kind.
    reviewers_per_kind: int = 2
    #: Independent, non-abstaining clusters needed before a kind can be approved or rejected.
    quorum: int = 2
    #: Strict share of counted weight an approval (or rejection) needs. Must be in (0.5, 1].
    approval_threshold: float = 2.0 / 3.0
    #: Jaccard source overlap at which reviews are correlated and at which an approval
    #: counts as copied from the subject.
    max_source_overlap: float = 0.8
    #: Capability reviewers are selected by. Reviewers are never the subject's agents.
    reviewer_capability: str = "reviewer"
    #: Tool a reviewer runs. Required on runtime coordination.
    review_tool: str | None = None
    #: Revision, research and re-consensus rounds allowed (0..3).
    max_resolution_rounds: int = 2
    #: Optional per-agent voting weights, as sorted (agent_id, weight) pairs.
    reviewer_weights: tuple[tuple[str, float], ...] = ()

    def __post_init__(self) -> None:
        kinds = tuple(ReviewKind(k) for k in self.kinds)
        if not kinds or len(set(kinds)) != len(kinds) or len(kinds) > MAX_REVIEW_KINDS:
            raise ValidationError("review kinds must be non-empty, unique and bounded")
        object.__setattr__(self, "kinds", kinds)
        if not (1 <= self.reviewers_per_kind <= MAX_REVIEWERS_PER_KIND):
            raise ValidationError(f"reviewers_per_kind must be in 1..{MAX_REVIEWERS_PER_KIND}")
        if not (1 <= self.quorum <= self.reviewers_per_kind):
            raise ValidationError("quorum must be in 1..reviewers_per_kind")
        if not (0.5 < self.approval_threshold <= 1.0):
            raise ValidationError("approval_threshold must be in (0.5, 1.0]")
        if not (0.0 < self.max_source_overlap <= 1.0):
            raise ValidationError("max_source_overlap must be in (0, 1]")
        if not self.reviewer_capability.strip():
            raise ValidationError("reviewer_capability must be non-empty")
        if not (0 <= self.max_resolution_rounds <= MAX_RESOLUTION_ROUNDS_CAP):
            raise ValidationError(
                f"max_resolution_rounds must be in 0..{MAX_RESOLUTION_ROUNDS_CAP}"
            )
        weights: list[tuple[str, float]] = []
        for agent, weight in self.reviewer_weights:
            if not agent or not (math.isfinite(weight) and weight > 0):
                raise ValidationError("reviewer weights must be positive finite numbers")
            weights.append((str(agent), float(weight)))
        object.__setattr__(self, "reviewer_weights", tuple(sorted(weights)))

    def weight_of(self, agent_id: str) -> float:
        return dict(self.reviewer_weights).get(agent_id, 1.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": REVIEW_POLICY_VERSION,
            "kinds": [k.value for k in self.kinds],
            "reviewers_per_kind": self.reviewers_per_kind,
            "quorum": self.quorum,
            "approval_threshold": self.approval_threshold,
            "max_source_overlap": self.max_source_overlap,
            "reviewer_capability": self.reviewer_capability,
            "review_tool": self.review_tool,
            "max_resolution_rounds": self.max_resolution_rounds,
            "reviewer_weights": {agent: weight for agent, weight in self.reviewer_weights},
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ReviewPolicy:
        if not isinstance(raw, Mapping):
            raise ValidationError("review_policy must be an object")
        allowed = {
            "version",
            "kinds",
            "reviewers_per_kind",
            "quorum",
            "approval_threshold",
            "max_source_overlap",
            "reviewer_capability",
            "review_tool",
            "max_resolution_rounds",
            "reviewer_weights",
        }
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise ValidationError(f"unknown review_policy field(s): {', '.join(unknown)}")
        if raw.get("version", REVIEW_POLICY_VERSION) != REVIEW_POLICY_VERSION:
            raise ValidationError("unsupported review_policy version")
        kwargs: dict[str, Any] = {}
        for name in ("reviewers_per_kind", "quorum", "max_resolution_rounds"):
            if name in raw:
                value = raw[name]
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValidationError(f"review_policy.{name} must be an integer")
                kwargs[name] = value
        for name in ("approval_threshold", "max_source_overlap"):
            if name in raw:
                value = raw[name]
                if isinstance(value, bool) or not isinstance(value, int | float):
                    raise ValidationError(f"review_policy.{name} must be a number")
                kwargs[name] = float(value)
        if "kinds" in raw:
            if not isinstance(raw["kinds"], list):
                raise ValidationError("review_policy.kinds must be a list")
            try:
                kwargs["kinds"] = tuple(ReviewKind(str(k)) for k in raw["kinds"])
            except ValueError as exc:
                raise ValidationError(f"unknown review kind: {exc}") from exc
        if "reviewer_capability" in raw:
            kwargs["reviewer_capability"] = _text(raw["reviewer_capability"], "reviewer_capability")
        if raw.get("review_tool") is not None:
            kwargs["review_tool"] = _text(raw["review_tool"], "review_tool", 120)
        if "reviewer_weights" in raw:
            weights = raw["reviewer_weights"]
            if not isinstance(weights, Mapping):
                raise ValidationError("review_policy.reviewer_weights must be an object")
            kwargs["reviewer_weights"] = tuple(
                (str(agent), float(weight)) for agent, weight in weights.items()
            )
        return cls(**kwargs)


@dataclass(frozen=True, slots=True)
class ReviewSubmission:
    """One reviewer step result as the evaluator sees it."""

    kind: ReviewKind
    step_id: str
    reviewer_agent_id: str
    report: ReviewReport | None
    missing_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ReviewOutcome:
    status: ReviewStatus
    #: kind -> status for that kind.
    kinds: Mapping[str, ReviewStatus]
    approve_weight: float
    reject_weight: float
    #: Independent clusters; a cluster is the unit of voting.
    clusters: tuple[tuple[str, ...], ...]
    #: (step_id, agent, reason) for every submission that could not count.
    excluded: tuple[tuple[str, str, str], ...]
    #: Reviewers whose clusters voted against the review outcome.
    dissent: tuple[tuple[str, ...], ...]
    #: Claim keys named by counted rejections. These drive revision.
    disputed_keys: tuple[str, ...]
    findings: tuple[Mapping[str, Any], ...]
    reasons: tuple[str, ...]
    reviewed_conclusion: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "kinds": {k: v.value for k, v in self.kinds.items()},
            "approve_weight": self.approve_weight,
            "reject_weight": self.reject_weight,
            "clusters": [list(c) for c in self.clusters],
            "excluded": [list(e) for e in self.excluded],
            "dissent": [list(c) for c in self.dissent],
            "disputed_keys": list(self.disputed_keys),
            "findings": [dict(f) for f in self.findings],
            "reasons": list(self.reasons),
            "reviewed_conclusion": self.reviewed_conclusion,
        }


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a and not b:
        return 0.0
    return len(a & b) / len(a | b)


def _find(parent: dict[str, str], x: str) -> str:
    while parent[x] != x:
        parent[x] = parent[parent[x]]
        x = parent[x]
    return x


def evaluate_reviews(
    submissions: Sequence[ReviewSubmission],
    *,
    policy: ReviewPolicy,
    subject_agents: Iterable[str],
    subject_sources: frozenset[str],
    subject_conclusion: str | None,
) -> ReviewOutcome:
    """Decide the review verdict. Pure, deterministic and independent of submission order."""
    subjects = frozenset(subject_agents)
    excluded: list[tuple[str, str, str]] = []
    reasons: list[str] = []
    findings: list[Mapping[str, Any]] = []
    disputed: set[str] = set()
    kind_status: dict[str, ReviewStatus] = {}
    approve_total = 0.0
    reject_total = 0.0
    clusters_out: list[tuple[str, ...]] = []
    dissent: list[tuple[str, ...]] = []

    if subject_conclusion is None:
        return ReviewOutcome(
            status=ReviewStatus.NOT_REVIEWED,
            kinds={k.value: ReviewStatus.NOT_REVIEWED for k in policy.kinds},
            approve_weight=0.0,
            reject_weight=0.0,
            clusters=(),
            excluded=(),
            dissent=(),
            disputed_keys=(),
            findings=(),
            reasons=("no conclusion to review",),
            reviewed_conclusion=None,
        )

    for kind in policy.kinds:
        counted: list[ReviewSubmission] = []
        seen: set[str] = set()
        for sub in sorted(
            (s for s in submissions if s.kind is kind),
            key=lambda s: (s.step_id, s.reviewer_agent_id),
        ):
            reason = _independence_reason(sub, subjects, subject_sources, subject_conclusion, seen)
            seen.add(sub.reviewer_agent_id)
            if reason is not None:
                excluded.append((sub.step_id, sub.reviewer_agent_id, reason))
                continue
            assert sub.report is not None
            if sub.report.stance is ReviewStance.ABSTAIN:
                excluded.append((sub.step_id, sub.reviewer_agent_id, ABSTAINED))
                continue
            counted.append(sub)
            for finding in sub.report.findings:
                findings.append(
                    {"reviewer": sub.reviewer_agent_id, "kind": kind.value, **finding.to_dict()}
                )

        # Correlated reviewers (overlapping sources) form one cluster and cast one vote.
        parent = {s.reviewer_agent_id: s.reviewer_agent_id for s in counted}
        sources = {s.reviewer_agent_id: s.report.source_set() for s in counted if s.report}
        agents = sorted(parent)
        for i, a in enumerate(agents):
            for b in agents[i + 1 :]:
                if _jaccard(sources[a], sources[b]) >= policy.max_source_overlap:
                    parent[_find(parent, b)] = _find(parent, a)
        groups: dict[str, list[ReviewSubmission]] = {}
        for sub in counted:
            groups.setdefault(_find(parent, sub.reviewer_agent_id), []).append(sub)

        votes: list[tuple[str, float, tuple[str, ...]]] = []  # (stance, weight, members)
        for root in sorted(groups, key=lambda r: min(s.reviewer_agent_id for s in groups[r])):
            members = sorted(groups[root], key=lambda s: s.reviewer_agent_id)
            names = tuple(m.reviewer_agent_id for m in members)
            clusters_out.append(names)
            stances = {m.report.stance for m in members if m.report is not None}
            if len(stances) > 1:
                for m in members:
                    excluded.append((m.step_id, m.reviewer_agent_id, CORRELATED_DISAGREEMENT))
                continue
            stance = next(iter(stances))
            weight = max(policy.weight_of(m.reviewer_agent_id) for m in members)
            votes.append((stance.value, weight, names))
            for m in members:
                if m.report is None:
                    continue
                for finding in m.report.findings:
                    severe = finding.severity in (Severity.MEDIUM, Severity.HIGH, Severity.CRITICAL)
                    if finding.key and severe and stance is ReviewStance.REJECT:
                        disputed.add(finding.key)

        approve = sum(w for s, w, _ in votes if s == ReviewStance.APPROVE.value)
        reject = sum(w for s, w, _ in votes if s == ReviewStance.REJECT.value)
        approve_total += approve
        reject_total += reject
        total = approve + reject
        veto = any(
            m.report is not None
            and m.report.stance is ReviewStance.REJECT
            and any(f.severity is Severity.CRITICAL for f in m.report.findings)
            for members in groups.values()
            for m in members
        )
        if len(votes) < policy.quorum or total <= 0:
            status = ReviewStatus.NO_QUORUM
            reasons.append(
                f"{kind.value}: {len(votes)} independent reviewer cluster(s); "
                f"{policy.quorum} required"
            )
        elif veto:
            status = ReviewStatus.REJECTED
            reasons.append(f"{kind.value}: rejected with a critical finding")
        elif approve / total >= policy.approval_threshold:
            status = ReviewStatus.APPROVED
        elif reject / total >= policy.approval_threshold:
            status = ReviewStatus.REJECTED
            reasons.append(f"{kind.value}: rejected by independent reviewers")
        else:
            status = ReviewStatus.DISPUTED
            reasons.append(f"{kind.value}: independent reviewers disagree")
        kind_status[kind.value] = status
        # Dissent is recorded against a decided kind: the clusters that voted the other way.
        opposed = {
            ReviewStatus.APPROVED: ReviewStance.REJECT.value,
            ReviewStatus.REJECTED: ReviewStance.APPROVE.value,
        }.get(status)
        if opposed is not None:
            dissent.extend(names for stance_value, _, names in votes if stance_value == opposed)

    statuses = list(kind_status.values())
    if statuses and all(s is ReviewStatus.APPROVED for s in statuses):
        overall = ReviewStatus.APPROVED
    elif ReviewStatus.REJECTED in statuses:
        overall = ReviewStatus.REJECTED
    elif not statuses or ReviewStatus.NO_QUORUM in statuses:
        overall = ReviewStatus.NO_QUORUM
    else:
        overall = ReviewStatus.DISPUTED
    if not submissions:
        reasons.append("no reviewer reports were received")
    return ReviewOutcome(
        status=overall,
        kinds=kind_status,
        approve_weight=approve_total,
        reject_weight=reject_total,
        clusters=tuple(clusters_out),
        excluded=tuple(excluded),
        dissent=tuple(dissent),
        disputed_keys=tuple(sorted(disputed)),
        findings=tuple(findings),
        reasons=tuple(reasons),
        reviewed_conclusion=subject_conclusion,
    )


def _independence_reason(
    sub: ReviewSubmission,
    subjects: frozenset[str],
    subject_sources: frozenset[str],
    subject_conclusion: str,
    seen: set[str],
) -> str | None:
    if sub.report is None:
        return sub.missing_reason or EXCLUDE_NO_REPORT
    if sub.reviewer_agent_id in subjects:
        return EXCLUDE_SELF_REVIEW
    if sub.reviewer_agent_id in seen:
        return EXCLUDE_DUPLICATE
    if sub.report.reviewed_conclusion != subject_conclusion:
        return EXCLUDE_WRONG_SUBJECT
    if sub.report.stance is ReviewStance.APPROVE:
        cited = sub.report.source_set()
        if not cited:
            return EXCLUDE_UNSUPPORTED
        if cited <= subject_sources or _jaccard(cited, subject_sources) >= 0.8:
            return EXCLUDE_COPIED
    return None


@dataclass(frozen=True, slots=True)
class RevisionTarget:
    """A specialist asked to revise its report on disputed claim keys."""

    agent_id: str
    step_id: str
    keys: tuple[str, ...]


def disputed_claim_keys(decision: DecisionRecord, review: ReviewOutcome | None) -> tuple[str, ...]:
    keys = set(decision.conflicts)
    if review is not None:
        keys.update(review.disputed_keys)
    return tuple(sorted(keys))


def revision_targets(
    keys: Sequence[str], outcomes: Sequence[SpecialistOutcome]
) -> tuple[RevisionTarget, ...]:
    """The specialists whose latest usable report names a disputed key. One target each."""
    wanted = set(keys)
    if not wanted:
        return ()
    latest: dict[str, SpecialistOutcome] = {}
    for outcome in sorted(outcomes, key=lambda o: (o.round, o.step_id)):
        if outcome.report is not None:
            latest[outcome.agent_id] = outcome
    targets: list[RevisionTarget] = []
    for agent, outcome in sorted(latest.items()):
        assert outcome.report is not None
        named = sorted({i.claim_key for i in outcome.report.evidence} & wanted)
        if named:
            targets.append(
                RevisionTarget(agent_id=agent, step_id=outcome.step_id, keys=tuple(named))
            )
    return tuple(targets)


__all__ = [
    "ABSTAINED",
    "CORRELATED_DISAGREEMENT",
    "EXCLUDE_COPIED",
    "EXCLUDE_DUPLICATE",
    "EXCLUDE_NO_REPORT",
    "EXCLUDE_SELF_REVIEW",
    "EXCLUDE_UNSUPPORTED",
    "EXCLUDE_WRONG_SUBJECT",
    "MAX_RESOLUTION_ROUNDS_CAP",
    "ReviewFinding",
    "ReviewKind",
    "ReviewOutcome",
    "ReviewPolicy",
    "ReviewReport",
    "ReviewStance",
    "ReviewStatus",
    "ReviewSubmission",
    "RevisionTarget",
    "Severity",
    "disputed_claim_keys",
    "evaluate_reviews",
    "parse_review",
    "revision_targets",
]
