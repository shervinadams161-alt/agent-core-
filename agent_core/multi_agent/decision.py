"""Evidence validation, correlation, consensus and verdicts for specialist reports.

This module is pure and deterministic. The supervisor calls
:func:`evaluate_decision` on the results of a coordination; the same inputs always
give the same :class:`DecisionRecord`, and the record explains every outcome.

Rules, in the order they are applied:

1. **One vote per agent.** When an agent reports more than once (a research
   round revises its conclusion), the latest usable report counts. A later
   failure does not erase an earlier usable report.
2. **Evidence validation.** An item with no sources is *unsupported*. It never
   contributes weight or comparison. Assumptions and opinions are reported but
   not compared as facts. Facts and inferences with sources are compared.
3. **Quality.** Each item scores by kind, freshness and confidence. A report's
   quality is the mean. A report below ``min_quality`` abstains as weak.
4. **Correlation.** Voters whose supported sources overlap (Jaccard at or above
   ``correlation_threshold``) form one cluster and cast one vote. A cluster
   whose members disagree abstains.
5. **Conflicts block acceptance.** Keys whose sources disagree (see
   :func:`~agent_core.multi_agent.consensus.compare_evidence`) are unresolved.
   Source majority does not resolve them. Missing required keys also block.
6. **Consensus.** Weighted votes need a quorum and a strict threshold
   (:func:`~agent_core.multi_agent.consensus.evaluate_consensus`).

Verdicts: ``accepted``, ``needs_research`` (conflicts or missing evidence),
``no_quorum`` (too few responders), ``no_consensus`` (ties or plurality).
``escalated`` is a flag, set by the supervisor when research rounds ran out.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ..errors import ValidationError
from .consensus import (
    Claim,
    ConsensusOutcome,
    ConsensusPolicy,
    EvidenceFinding,
    FindingStatus,
    Vote,
    compare_evidence,
    evaluate_consensus,
)
from .contracts import EvidenceItem, EvidenceKind, SpecialistReport, Stance

KIND_FACTOR: Mapping[EvidenceKind, float] = {
    EvidenceKind.FACT: 1.0,
    EvidenceKind.INFERENCE: 0.6,
    EvidenceKind.ASSUMPTION: 0.3,
    EvidenceKind.OPINION: 0.2,
}
#: Kinds that enter evidence comparison. Assumptions and opinions do not.
COMPARABLE_KINDS = frozenset({EvidenceKind.FACT, EvidenceKind.INFERENCE})
UNKNOWN_AGE_FACTOR = 0.8
STALE_FACTOR = 0.5


#: Version of the serialized policy schema. Bump it when a field changes meaning.
POLICY_VERSION = 1
#: Hard ceiling on research rounds, whatever the policy asks for.
MAX_RESEARCH_ROUNDS_CAP = 3
_POLICY_FIELDS = (
    "min_specialists",
    "min_voters",
    "threshold",
    "min_sources_per_key",
    "correlation_threshold",
    "max_age_days",
    "min_quality",
    "require_all_specialists",
    "required_keys",
    "research_capability",
    "research_tool",
    "max_research_rounds",
    "research_requires_approval",
)


class Verdict(StrEnum):
    ACCEPTED = "accepted"
    NEEDS_RESEARCH = "needs_research"
    NO_QUORUM = "no_quorum"
    NO_CONSENSUS = "no_consensus"


@dataclass(frozen=True, slots=True)
class DecisionPolicy:
    """Configurable thresholds. Every value is validated when the policy is built."""

    #: Responding specialists (with a report) needed before any decision.
    min_specialists: int = 2
    #: Distinct correlated clusters that must vote before a winner can be decided.
    min_voters: int = 2
    #: Strict supermajority of voting weight needed to decide. Must be in (0.5, 1].
    threshold: float = 2.0 / 3.0
    #: Distinct sources needed for a key to be corroborated (and for conflicts to count).
    min_sources_per_key: int = 2
    #: Jaccard overlap of supported sources at which two specialists are correlated.
    correlation_threshold: float = 0.5
    #: Sources older than this are down-weighted.
    max_age_days: float = 365.0
    #: Reports with lower quality abstain as weak evidence.
    min_quality: float = 0.2
    #: When True, any missing specialist makes the run ``no_quorum``.
    require_all_specialists: bool = False
    #: Keys that must be corroborated before a conclusion can be accepted.
    required_keys: tuple[str, ...] = ()
    #: Capability used for follow-up research. ``None`` disables research rounds.
    research_capability: str | None = None
    #: Tool a research worker runs. Required on runtime coordination when research is on.
    research_tool: str | None = None
    #: Research rounds the supervisor may run before escalating (0..MAX_RESEARCH_ROUNDS_CAP).
    max_research_rounds: int = 1
    #: Research steps require approval even when no original step did.
    research_requires_approval: bool = False

    def __post_init__(self) -> None:
        if self.min_specialists < 1 or self.min_voters < 1:
            raise ValidationError("min_specialists and min_voters must be >= 1")
        if not (0.5 < self.threshold <= 1.0):
            raise ValidationError("threshold must be in (0.5, 1.0]")
        if self.min_sources_per_key < 1:
            raise ValidationError("min_sources_per_key must be >= 1")
        if not (0.0 < self.correlation_threshold <= 1.0):
            raise ValidationError("correlation_threshold must be in (0, 1]")
        if not (self.max_age_days > 0):
            raise ValidationError("max_age_days must be > 0")
        if not (0.0 <= self.min_quality <= 1.0):
            raise ValidationError("min_quality must be in [0, 1]")
        if not (0 <= self.max_research_rounds <= MAX_RESEARCH_ROUNDS_CAP):
            raise ValidationError(f"max_research_rounds must be in [0, {MAX_RESEARCH_ROUNDS_CAP}]")
        if not isinstance(self.require_all_specialists, bool) or not isinstance(
            self.research_requires_approval, bool
        ):
            raise ValidationError(
                "require_all_specialists and research_requires_approval are bools"
            )
        if self.research_capability is not None and not self.research_capability.strip():
            raise ValidationError("research_capability must be non-empty when set")
        if self.research_tool is not None and not self.research_tool.strip():
            raise ValidationError("research_tool must be non-empty when set")
        keys = tuple(self.required_keys)
        if any(not isinstance(k, str) or not k.strip() for k in keys):
            raise ValidationError("required_keys must be non-empty strings")
        object.__setattr__(self, "required_keys", keys)

    def to_dict(self) -> dict[str, Any]:
        """The full policy, JSON-safe, with the schema version. Round-trips via from_dict."""
        return {
            "version": POLICY_VERSION,
            "min_specialists": self.min_specialists,
            "min_voters": self.min_voters,
            "threshold": self.threshold,
            "min_sources_per_key": self.min_sources_per_key,
            "correlation_threshold": self.correlation_threshold,
            "max_age_days": self.max_age_days,
            "min_quality": self.min_quality,
            "require_all_specialists": self.require_all_specialists,
            "required_keys": list(self.required_keys),
            "research_capability": self.research_capability,
            "research_tool": self.research_tool,
            "max_research_rounds": self.max_research_rounds,
            "research_requires_approval": self.research_requires_approval,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DecisionPolicy:
        """Strict parser: unknown keys, wrong types and unsupported versions are rejected."""
        if not isinstance(raw, Mapping):
            raise ValidationError("decision_policy must be an object")
        allowed = set(_POLICY_FIELDS) | {"version"}
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise ValidationError("decision_policy has unknown fields", details={"fields": unknown})
        version = raw.get("version", POLICY_VERSION)
        if isinstance(version, bool) or version != POLICY_VERSION:
            raise ValidationError(
                "unsupported decision_policy version", details={"supported": POLICY_VERSION}
            )
        kwargs: dict[str, Any] = {}
        for name, value in raw.items():
            if name == "version":
                continue
            kwargs[name] = _typed(name, value)
        return cls(**kwargs)


def _typed(name: str, value: Any) -> Any:
    """Type-check one policy field before construction (bool is never a number here)."""
    ints = {"min_specialists", "min_voters", "min_sources_per_key", "max_research_rounds"}
    floats = {"threshold", "correlation_threshold", "max_age_days", "min_quality"}
    bools = {"require_all_specialists", "research_requires_approval"}
    if name in ints:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValidationError(f"{name} must be an integer", details={"field": name})
        return value
    if name in floats:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValidationError(f"{name} must be a number", details={"field": name})
        return float(value)
    if name in bools:
        if not isinstance(value, bool):
            raise ValidationError(f"{name} must be a boolean", details={"field": name})
        return value
    if name == "required_keys":
        if not isinstance(value, list | tuple) or not all(isinstance(k, str) for k in value):
            raise ValidationError("required_keys must be an array of strings")
        return tuple(value)
    if name in {"research_capability", "research_tool"}:
        if value is not None and not isinstance(value, str):
            raise ValidationError(f"{name} must be a string or null")
        return value
    raise ValidationError(f"unknown policy field {name}")  # pragma: no cover


def parse_report(value: Any) -> SpecialistReport | None:
    """Recognise a structured specialist report in worker output, or return None.

    Accepts a ``SpecialistReport``, a mapping with a ``stance`` key, or a JSON string
    of such a mapping. Anything else (plain text, a malformed report) is not a report
    and stays visible as ``no_report``; it never becomes evidence by accident.
    """
    if isinstance(value, SpecialistReport):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text.startswith("{"):
            return None
        try:
            value = json.loads(text)
        except ValueError:
            return None
    if isinstance(value, Mapping) and "stance" in value:
        try:
            return SpecialistReport.from_dict(value)
        except (ValidationError, ValueError, TypeError, KeyError):
            return None
    return None


@dataclass(frozen=True, slots=True)
class SpecialistOutcome:
    """One specialist step result as seen by the decision layer."""

    step_id: str
    agent_id: str
    expertise: float = 1.0
    report: SpecialistReport | None = None
    #: Why there is no report (failed, timeout, worker_unavailable, no_report, ...).
    missing_reason: str | None = None
    #: Research round the outcome came from (0 = the original coordination).
    round: int = 0

    def __post_init__(self) -> None:
        if not (math.isfinite(self.expertise) and self.expertise > 0):
            raise ValidationError("expertise must be a positive finite number")
        if self.report is None and not self.missing_reason:
            object.__setattr__(self, "missing_reason", "no_report")


@dataclass(frozen=True, slots=True)
class DecisionRecord:
    verdict: Verdict
    accepted: bool
    conclusion: str | None
    #: option -> total voting weight for it (all options that were voted for).
    support: Mapping[str, float]
    #: losing option -> voter clusters that backed it.
    dissent: Mapping[str, tuple[tuple[str, ...], ...]]
    #: Correlated groups of responding agents. Each group casts at most one vote.
    voter_clusters: tuple[tuple[str, ...], ...]
    #: (agent, reason) for every responder that did not vote.
    abstentions: tuple[tuple[str, str], ...]
    #: (agent, reason) for every specialist with no usable report.
    missing_specialists: tuple[tuple[str, str], ...]
    #: (agent, key) for every item with no sources.
    unsupported: tuple[tuple[str, str], ...]
    #: (agent, key, value) for assumptions. Reported, not compared.
    assumptions: tuple[tuple[str, str, str], ...]
    #: (agent, key, value) for opinions. Reported, not compared.
    opinions: tuple[tuple[str, str, str], ...]
    findings: tuple[EvidenceFinding, ...]
    conflicts: tuple[str, ...]
    missing_evidence: tuple[str, ...]
    partial: bool
    reasons: tuple[str, ...]
    round: int = 0
    trace: tuple[str, ...] = ()
    #: True when research rounds ran and the decision is still not accepted.
    escalated: bool = False
    #: The thresholds the decision was made with, for reproducibility.
    policy: Mapping[str, Any] = field(default_factory=dict)
    #: Correlation identifiers. Set by the caller that owns the decision.
    decision_id: str | None = None
    coordination_id: str | None = None
    trace_id: str | None = None
    #: Consensus result before independent review. ``accepted`` is the final gate:
    #: consensus accepted *and* the review (when one ran) approved.
    consensus_accepted: bool | None = None
    #: Independent review outcome (see ``review.ReviewOutcome.to_dict``), when one ran.
    review: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "coordination_id": self.coordination_id,
            "trace_id": self.trace_id,
            "verdict": self.verdict.value,
            "accepted": self.accepted,
            "consensus_accepted": self.consensus_accepted,
            "review": dict(self.review) if self.review is not None else None,
            "conclusion": self.conclusion,
            "support": dict(self.support),
            "dissent": {k: [list(c) for c in v] for k, v in self.dissent.items()},
            "voter_clusters": [list(c) for c in self.voter_clusters],
            "abstentions": [list(a) for a in self.abstentions],
            "missing_specialists": [list(m) for m in self.missing_specialists],
            "unsupported": [list(u) for u in self.unsupported],
            "assumptions": [list(a) for a in self.assumptions],
            "opinions": [list(o) for o in self.opinions],
            "findings": [
                {
                    "key": f.key,
                    "status": f.status.value,
                    "sources_by_value": {v: list(s) for v, s in f.sources_by_value.items()},
                    "distinct_sources": f.distinct_sources,
                }
                for f in self.findings
            ],
            "conflicts": list(self.conflicts),
            "missing_evidence": list(self.missing_evidence),
            "partial": self.partial,
            "reasons": list(self.reasons),
            "round": self.round,
            "escalated": self.escalated,
            "trace": list(self.trace),
            "policy": dict(self.policy),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DecisionRecord:
        """Restore a durable decision without re-running evidence or consensus.

        This is the inverse of :meth:`to_dict`; malformed checkpoint data is rejected
        instead of being interpreted as an accepted decision.
        """
        if not isinstance(raw, Mapping):
            raise ValidationError("decision record must be an object")

        def boolean(name: str, default: bool = False) -> bool:
            value = raw.get(name, default)
            if not isinstance(value, bool):
                raise ValidationError(f"decision record {name} must be a boolean")
            return value

        def strings(value: Any) -> tuple[str, ...]:
            if not isinstance(value, list | tuple) or not all(isinstance(v, str) for v in value):
                raise ValidationError("decision record contains a malformed string list")
            return tuple(value)

        def pair(value: Any) -> tuple[str, str]:
            values = strings(value)
            if len(values) != 2:
                raise ValidationError("decision record contains a malformed string pair")
            return values[0], values[1]

        def triple(value: Any) -> tuple[str, str, str]:
            values = strings(value)
            if len(values) != 3:
                raise ValidationError("decision record contains a malformed string triple")
            return values[0], values[1], values[2]

        try:
            consensus = raw.get("consensus_accepted")
            if consensus is not None and not isinstance(consensus, bool):
                raise ValidationError("decision record consensus_accepted must be boolean or null")
            findings = tuple(
                EvidenceFinding(
                    key=str(item["key"]),
                    status=FindingStatus(str(item["status"])),
                    sources_by_value={
                        str(value): tuple(str(source) for source in sources)
                        for value, sources in dict(item["sources_by_value"]).items()
                    },
                    distinct_sources=int(item["distinct_sources"]),
                )
                for item in raw.get("findings", [])
            )
            return cls(
                verdict=Verdict(str(raw["verdict"])),
                accepted=boolean("accepted"),
                conclusion=raw.get("conclusion"),
                support={str(k): float(v) for k, v in dict(raw.get("support", {})).items()},
                dissent={
                    str(key): tuple(strings(cluster) for cluster in clusters)
                    for key, clusters in dict(raw.get("dissent", {})).items()
                },
                voter_clusters=tuple(strings(cluster) for cluster in raw.get("voter_clusters", [])),
                abstentions=tuple(pair(item) for item in raw.get("abstentions", [])),
                missing_specialists=tuple(
                    pair(item) for item in raw.get("missing_specialists", [])
                ),
                unsupported=tuple(pair(item) for item in raw.get("unsupported", [])),
                assumptions=tuple(triple(item) for item in raw.get("assumptions", [])),
                opinions=tuple(triple(item) for item in raw.get("opinions", [])),
                findings=findings,
                conflicts=strings(raw.get("conflicts", [])),
                missing_evidence=strings(raw.get("missing_evidence", [])),
                partial=boolean("partial"),
                reasons=strings(raw.get("reasons", [])),
                round=int(raw.get("round", 0)),
                trace=strings(raw.get("trace", [])),
                escalated=boolean("escalated"),
                policy=dict(raw.get("policy", {})),
                decision_id=raw.get("decision_id"),
                coordination_id=raw.get("coordination_id"),
                trace_id=raw.get("trace_id"),
                consensus_accepted=consensus,
                review=dict(raw["review"]) if isinstance(raw.get("review"), Mapping) else None,
            )
        except ValidationError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationError("decision record is malformed") from exc


# ------------------------------------------------------------------ internals


def _freshness(age_days: float | None, policy: DecisionPolicy) -> float:
    if age_days is None:
        return UNKNOWN_AGE_FACTOR
    return 1.0 if age_days <= policy.max_age_days else STALE_FACTOR


def _item_quality(item: EvidenceItem, policy: DecisionPolicy) -> float:
    if not item.sources:
        return 0.0
    return KIND_FACTOR[item.kind] * _freshness(item.age_days, policy) * item.confidence


def _report_quality(report: SpecialistReport, policy: DecisionPolicy) -> float:
    if not report.evidence:
        return 0.0
    return sum(_item_quality(i, policy) for i in report.evidence) / len(report.evidence)


def _supported_sources(report: SpecialistReport) -> frozenset[str]:
    return frozenset(
        s for item in report.evidence if item.kind in COMPARABLE_KINDS for s in item.sources
    )


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _collapse(
    outcomes: Iterable[SpecialistOutcome], trace: list[str]
) -> dict[str, SpecialistOutcome]:
    """One outcome per agent, and every discarded report is traced.

    Preference order: usable reports over failures, then the latest round, then the
    latest step id. Discarding a usable report is never silent.
    """
    by_agent: dict[str, list[SpecialistOutcome]] = {}
    for outcome in outcomes:
        by_agent.setdefault(outcome.agent_id, []).append(outcome)
    chosen: dict[str, SpecialistOutcome] = {}
    for agent in sorted(by_agent):
        group = sorted(by_agent[agent], key=lambda o: (o.round, o.step_id))
        usable = [o for o in group if o.report is not None]
        pick = usable[-1] if usable else group[-1]
        chosen[agent] = pick
        for other in group:
            if other is pick:
                continue
            if other.report is not None and pick.report is not None:
                if other.round != pick.round:
                    trace.append(
                        f"revised: {agent} round {other.round} superseded by round {pick.round}"
                    )
                else:
                    trace.append(
                        f"discarded: {agent} step {other.step_id} report; {pick.step_id} used"
                    )
            elif other.report is None and pick.report is None:
                continue
            else:
                trace.append(f"discarded: {agent} step {other.step_id} failure; report used")
    return chosen


def _find(parent: dict[str, str], x: str) -> str:
    while parent[x] != x:
        parent[x] = parent[parent[x]]
        x = parent[x]
    return x


# ----------------------------------------------------------------- evaluation


def evaluate_decision(
    outcomes: Sequence[SpecialistOutcome],
    policy: DecisionPolicy | None = None,
    *,
    round_index: int = 0,
) -> DecisionRecord:
    """Decide from specialist outcomes. Pure, deterministic and order-independent."""
    policy = policy or DecisionPolicy()
    trace: list[str] = []
    chosen = _collapse(outcomes, trace)

    responders = [(a, o) for a, o in chosen.items() if o.report is not None]
    missing = [(a, o.missing_reason or "no_report") for a, o in chosen.items() if o.report is None]
    partial = bool(missing)
    trace.append(f"collect: {len(responders)} responded, {len(missing)} missing")

    # --- 1. evidence validation -------------------------------------------
    unsupported: list[tuple[str, str]] = []
    assumptions: list[tuple[str, str, str]] = []
    opinions: list[tuple[str, str, str]] = []
    claims: list[Claim] = []
    quality: dict[str, float] = {}
    supported_items: dict[str, int] = {}
    comparable_items: dict[str, int] = {}
    for agent, outcome in responders:
        report = outcome.report
        assert report is not None
        quality[agent] = _report_quality(report, policy)
        supported_items[agent] = sum(1 for i in report.evidence if i.sources)
        comparable_items[agent] = sum(
            1 for i in report.evidence if i.sources and i.kind in COMPARABLE_KINDS
        )
        for item in report.evidence:
            if not item.sources:
                unsupported.append((agent, item.claim_key))
                continue
            if item.kind is EvidenceKind.ASSUMPTION:
                assumptions.append((agent, item.claim_key, item.value))
                continue
            if item.kind is EvidenceKind.OPINION:
                opinions.append((agent, item.claim_key, item.value))
                continue
            for source in item.sources:
                claims.append(
                    Claim(
                        source_id=source,
                        key=item.claim_key,
                        value=item.value,
                        confidence=item.confidence,
                    )
                )
    trace.append(
        f"validate: {len(unsupported)} unsupported, {len(assumptions)} assumptions, "
        f"{len(opinions)} opinions reported"
    )

    # --- 2. evidence comparison -------------------------------------------
    findings = compare_evidence(claims, min_sources=policy.min_sources_per_key)
    conflicts = tuple(f.key for f in findings if f.status is FindingStatus.CONFLICTING)
    corroborated = {f.key for f in findings if f.status is FindingStatus.AGREED}
    missing_evidence = tuple(k for k in policy.required_keys if k not in corroborated)
    trace.append(
        f"compare: {len(findings)} keys, {len(conflicts)} conflicting, "
        f"{len(missing_evidence)} required missing"
    )

    # --- 3. eligibility, correlation, voting ------------------------------
    abstentions: list[tuple[str, str]] = []
    eligible: list[str] = []
    for agent, outcome in responders:
        report = outcome.report
        assert report is not None
        if report.stance is not Stance.AGREE:
            abstentions.append((agent, report.stance.value))
        elif supported_items[agent] == 0:
            abstentions.append((agent, "unsupported"))  # nothing sourced at all
        elif comparable_items[agent] == 0:
            # Only sourced assumptions or opinions: reported, but never a vote on a fact.
            abstentions.append((agent, "no_comparable_evidence"))
        elif quality[agent] < policy.min_quality or quality[agent] <= 0.0:
            abstentions.append((agent, "weak_evidence"))
        else:
            eligible.append(agent)

    parent = {a: a for a in eligible}
    source_sets = {a: _supported_sources(chosen[a].report) for a in eligible}  # type: ignore[arg-type]
    for i, a in enumerate(eligible):
        for b in eligible[i + 1 :]:
            if _jaccard(source_sets[a], source_sets[b]) >= policy.correlation_threshold:
                parent[_find(parent, b)] = _find(parent, a)

    groups: dict[str, list[str]] = {}
    for a in eligible:
        groups.setdefault(_find(parent, a), []).append(a)

    voter_clusters: list[tuple[str, ...]] = []
    votes: list[Vote] = []
    cluster_option: dict[str, str] = {}
    cluster_members: dict[str, tuple[str, ...]] = {}
    for root in sorted(groups, key=lambda r: min(groups[r])):
        members = tuple(sorted(groups[root]))
        voter_clusters.append(members)
        options = {chosen[m].report.conclusion for m in members}  # type: ignore[union-attr]
        if len(options) > 1:
            for m in members:
                abstentions.append((m, "correlated_disagreement"))
            continue
        option = next(iter(options))
        weight = max(chosen[m].expertise * quality[m] for m in members)
        voter_id = f"cluster:{members[0]}"
        votes.append(Vote(voter_id=voter_id, option=str(option), weight=weight))
        cluster_option[voter_id] = str(option)
        cluster_members[voter_id] = members

    consensus = evaluate_consensus(
        votes, ConsensusPolicy(min_voters=policy.min_voters, threshold=policy.threshold)
    )
    trace.append(
        f"consensus: {consensus.outcome.value} over {len(votes)} clusters; "
        f"support={dict(consensus.support)}"
    )

    # --- 4. verdict ---------------------------------------------------------
    reasons: list[str] = []
    accepted_option: str | None = None
    dissent: dict[str, tuple[tuple[str, ...], ...]] = {}
    if len(responders) < policy.min_specialists:
        verdict = Verdict.NO_QUORUM
        reasons.append(
            f"{len(responders)} of {policy.min_specialists} required specialists responded"
        )
    elif policy.require_all_specialists and missing:
        verdict = Verdict.NO_QUORUM
        reasons.append("required specialists missing: " + ", ".join(a for a, _ in missing))
    elif conflicts:
        verdict = Verdict.NEEDS_RESEARCH
        reasons.append("unresolved conflicting evidence on: " + ", ".join(conflicts))
    elif missing_evidence:
        verdict = Verdict.NEEDS_RESEARCH
        reasons.append("required evidence not corroborated: " + ", ".join(missing_evidence))
    elif consensus.outcome is ConsensusOutcome.DECIDED and consensus.option is not None:
        verdict = Verdict.ACCEPTED
        accepted_option = consensus.option
        reasons.append(
            f"{consensus.option!r} holds {consensus.support[consensus.option]:.4f} of "
            f"{consensus.total_weight:.4f} voting weight "
            f"(threshold {policy.threshold:.4f}, {len(votes)} independent clusters)"
        )
        losing: dict[str, list[tuple[str, ...]]] = {}
        for voter_id, option in cluster_option.items():
            if option != consensus.option:
                losing.setdefault(option, []).append(cluster_members[voter_id])
        dissent = {option: tuple(groups_) for option, groups_ in sorted(losing.items())}
    elif consensus.outcome is ConsensusOutcome.NO_QUORUM:
        verdict = Verdict.NO_QUORUM
        reasons.append(
            f"{len(votes)} independent voter clusters, policy requires {policy.min_voters}"
        )
    else:
        verdict = Verdict.NO_CONSENSUS
        reasons.append("no option reached the threshold (tie or insufficient plurality)")
    trace.append(f"verdict: {verdict.value}; {reasons[0] if reasons else ''}")

    return DecisionRecord(
        verdict=verdict,
        accepted=verdict is Verdict.ACCEPTED,
        conclusion=accepted_option,
        support=dict(consensus.support),
        dissent=dissent,
        voter_clusters=tuple(voter_clusters),
        abstentions=tuple(sorted(abstentions)),
        missing_specialists=tuple(sorted(missing)),
        unsupported=tuple(sorted(unsupported)),
        assumptions=tuple(sorted(assumptions)),
        opinions=tuple(sorted(opinions)),
        findings=findings,
        conflicts=conflicts,
        missing_evidence=missing_evidence,
        partial=partial,
        reasons=tuple(reasons),
        round=round_index,
        trace=tuple(trace),
        policy=_policy_summary(policy),
    )


def research_questions(record: DecisionRecord) -> tuple[str, ...]:
    """What a follow-up research round should investigate, in a stable order."""
    questions: list[str] = [f"conflict:{k}" for k in record.conflicts]
    questions += [f"missing:{k}" for k in record.missing_evidence]
    if record.verdict is Verdict.NO_CONSENSUS:
        questions.append("consensus")
    if record.verdict is Verdict.NO_QUORUM:
        questions.append("quorum")
    return tuple(questions)


def _policy_summary(policy: DecisionPolicy) -> dict[str, Any]:
    return policy.to_dict()
