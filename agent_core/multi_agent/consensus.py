"""Evidence comparison and specialist consensus over worker outputs.

Both functions are pure and deterministic: the same inputs always give the same
result. They never guess. When sources disagree, or no option clears the
threshold, the result says so instead of picking a winner.

* :func:`compare_evidence` groups claims by key. Claims from the same source
  count once, so one agent repeating itself is not corroboration.
* :func:`evaluate_consensus` tallies weighted votes. It needs a quorum of
  distinct voters, and a winner needs a strict supermajority of total weight.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from ..errors import ValidationError


class FindingStatus(StrEnum):
    AGREED = "agreed"
    CONFLICTING = "conflicting"
    INSUFFICIENT = "insufficient"


@dataclass(frozen=True, slots=True)
class Claim:
    """One source's assertion about a key, e.g. ``("rate", "4.1%")``."""

    source_id: str
    key: str
    value: str
    confidence: float = 1.0

    def __post_init__(self) -> None:
        if not self.source_id.strip() or not self.key.strip() or not self.value.strip():
            raise ValidationError("claim source_id, key and value must be non-empty")
        if not (0.0 <= self.confidence <= 1.0) or math.isnan(self.confidence):
            raise ValidationError("claim confidence must be within [0, 1]")


@dataclass(frozen=True, slots=True)
class EvidenceFinding:
    key: str
    status: FindingStatus
    #: value -> sorted distinct sources asserting it
    sources_by_value: Mapping[str, tuple[str, ...]]
    distinct_sources: int


def compare_evidence(
    claims: Iterable[Claim], *, min_sources: int = 2
) -> tuple[EvidenceFinding, ...]:
    """Compare claims per key. Output is sorted by key for stable reports."""
    if min_sources < 1:
        raise ValidationError("min_sources must be >= 1")
    grouped: dict[str, dict[str, set[str]]] = {}
    for claim in claims:
        grouped.setdefault(claim.key, {}).setdefault(claim.value, set()).add(claim.source_id)

    findings: list[EvidenceFinding] = []
    for key in sorted(grouped):
        by_value = grouped[key]
        all_sources = set().union(*by_value.values())
        if len(all_sources) < min_sources:
            status = FindingStatus.INSUFFICIENT
        elif len(by_value) > 1:
            status = FindingStatus.CONFLICTING
        else:
            status = FindingStatus.AGREED
        findings.append(
            EvidenceFinding(
                key=key,
                status=status,
                sources_by_value={v: tuple(sorted(s)) for v, s in sorted(by_value.items())},
                distinct_sources=len(all_sources),
            )
        )
    return tuple(findings)


class ConsensusOutcome(StrEnum):
    DECIDED = "decided"
    NO_QUORUM = "no_quorum"
    NO_CONSENSUS = "no_consensus"


@dataclass(frozen=True, slots=True)
class Vote:
    voter_id: str
    option: str
    weight: float = 1.0

    def __post_init__(self) -> None:
        if not self.voter_id.strip() or not self.option.strip():
            raise ValidationError("vote voter_id and option must be non-empty")
        if not math.isfinite(self.weight) or self.weight <= 0:
            raise ValidationError("vote weight must be a positive finite number")


@dataclass(frozen=True, slots=True)
class ConsensusPolicy:
    #: Distinct voters required before any decision is considered.
    min_voters: int = 3
    #: Strict supermajority of total weight needed to decide. Must be > 0.5, so a
    #: decided option is always unique.
    threshold: float = 2.0 / 3.0

    def __post_init__(self) -> None:
        if self.min_voters < 1:
            raise ValidationError("min_voters must be >= 1")
        if not (0.5 < self.threshold <= 1.0):
            raise ValidationError("threshold must be in (0.5, 1.0]")


@dataclass(frozen=True, slots=True)
class ConsensusResult:
    outcome: ConsensusOutcome
    option: str | None
    support: Mapping[str, float]
    total_weight: float
    voters: tuple[str, ...]
    dissenters: tuple[str, ...] = field(default=())


def evaluate_consensus(
    votes: Sequence[Vote], policy: ConsensusPolicy | None = None
) -> ConsensusResult:
    policy = policy or ConsensusPolicy()
    voter_ids = [v.voter_id for v in votes]
    if len(set(voter_ids)) != len(voter_ids):
        raise ValidationError("each voter may cast at most one vote")
    voters = tuple(sorted(voter_ids))
    total = float(sum(v.weight for v in votes))
    support: dict[str, float] = {}
    for vote in votes:
        support[vote.option] = support.get(vote.option, 0.0) + vote.weight
    ordered_support = dict(sorted(support.items()))

    if len(votes) < policy.min_voters:
        return ConsensusResult(ConsensusOutcome.NO_QUORUM, None, ordered_support, total, voters)

    best_option = max(support, key=lambda o: (support[o], o)) if support else None
    best_weight = support.get(best_option, 0.0) if best_option is not None else 0.0
    tied = sum(1 for w in support.values() if w == best_weight) > 1
    if best_option is not None and not tied and best_weight / total >= policy.threshold:
        dissenters = tuple(sorted(v.voter_id for v in votes if v.option != best_option))
        return ConsensusResult(
            ConsensusOutcome.DECIDED, best_option, ordered_support, total, voters, dissenters
        )
    return ConsensusResult(ConsensusOutcome.NO_CONSENSUS, None, ordered_support, total, voters)
