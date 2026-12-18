# Multi-Agent Evidence and Consensus Decisions

This document describes how the Supervisor decides whether a coordinated mission's
specialist results are acceptable. It covers evidence validation, comparison, conflict
detection, research rounds, consensus, and the final verdict.

Scope: the decision engine is a library, integrated into `SupervisorAgent.coordinate`, the
HTTP coordination route, and durable mission execution. `SupervisorAgent.coordinate` takes an
optional `decision_policy`; the HTTP route accepts one (or configured defaults), and
review-enabled DAG plans persist a `decision_policy` plus an optional `review_policy`.
DAG review missions enter through `MissionService.run`, so their consensus and independent
review gates survive scheduler-driven resume. See "Limits" below for the remaining boundaries.

## Problem

Specialists return answers, and answers disagree, repeat each other, or lack support.
Two failures matter most:

- **Majority is not proof.** Three agents that cite one source are one opinion, not three.
- **Unsupported claims become facts.** A conclusion with no sources must never be
  accepted as a fact.

The decision layer makes the Supervisor check both before it reports success.

## Components and reuse

| Piece | Where | Role |
|---|---|---|
| `EvidenceItem`, `EvidenceKind`, `SpecialistReport`, `Stance` | `multi_agent/contracts.py` | Structured, validated specialist output. |
| `DelegationResult.report` | `multi_agent/contracts.py` | The structured report travels with the result. It is stored and restored by `durable.py`. |
| `compare_evidence`, `evaluate_consensus` | `multi_agent/consensus.py` | Pure comparison and weighted voting. Reused, not duplicated. |
| `evaluate_decision`, `DecisionPolicy`, `DecisionRecord` | `multi_agent/decision.py` | Validation, correlation, verdicts, and the trace. Pure and deterministic. |
| `SupervisorAgent.coordinate(decision_policy=...)` | `multi_agent/supervisor.py` | Runs the decision after results are collected and drives research rounds. |

## Lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant Caller
    participant Sup as SupervisorAgent.coordinate
    participant W as Specialists (AgentService)
    participant Dec as evaluate_decision
    participant Cmp as compare_evidence (consensus.py)
    participant Con as evaluate_consensus (consensus.py)
    participant Res as Research agents
    Caller->>Sup: steps, executor, decision_policy
    Sup->>W: delegate steps (budgets, failover, verification as before)
    W-->>Sup: DelegationResult (structured report or failure)
    Note over Sup: Collect Results
    Sup->>Dec: outcomes (one per agent, failures kept as missing)
    Note over Dec: Validate Evidence (unsupported items dropped)
    Dec->>Cmp: comparable claims (facts and inferences, per source)
    Cmp-->>Dec: agreed / conflicting / insufficient per key
    Note over Dec: Detect Conflicts, Correlate voters (shared sources)
    Dec->>Con: one vote per correlated cluster, weighted
    Con-->>Dec: decided / no_quorum / no_consensus
    alt verdict needs research and a research capability is set
        Dec-->>Sup: research questions (conflict:key, missing:key, consensus, quorum)
        Sup->>Res: bounded research round (max_research_rounds)
        Res-->>Sup: new results (kept apart from specialist results)
        Sup->>Dec: re-evaluate with all outcomes
    end
    Note over Dec: Verdict; escalated if research ran out
    Dec-->>Sup: DecisionRecord (verdict, trace, dissent, abstentions)
    Sup-->>Caller: CoordinationReport (decision, research_results, succeeded)
```

Steps 1–2 are unchanged coordination. The decision happens only when a policy is passed
and no step is waiting on approval or clarification.

## Evidence rules

Each item has a kind. The kind sets its base quality:

| Kind | Base factor | Compared? | Notes |
|---|---|---|---|
| `fact` | 1.0 | yes | Needs at least one source. |
| `inference` | 0.6 | yes | Needs at least one source. |
| `assumption` | 0.3 | no | Reported in `assumptions`. Never compared. |
| `opinion` | 0.2 | no | Reported in `opinions`. Never compared. |

Quality of an item = base factor × freshness × confidence. Freshness is 1.0 when the
item's `age_days` is within `max_age_days`, 0.5 when older, and 0.8 when unknown.

Validation, in order:

1. An item with no sources is **unsupported**. It gets no weight and is not compared.
2. A specialist with sourced items but no comparable (fact or inference) item
   **abstains** as `no_comparable_evidence`. A report of only opinions cannot vote on
   a fact.
3. A specialist whose mean quality is below `min_quality` **abstains** as
   `weak_evidence`.
4. A specialist that answers `abstain` or `insufficient` is recorded and does not vote.

## Correlation and duplicate sources

Two eligible specialists are correlated when the Jaccard overlap of their comparable
sources is at least `correlation_threshold`. Correlation is transitive through union,
so a chain of overlaps forms one cluster.

A cluster casts **one** vote, with weight equal to its best member's
`expertise × quality`. If members of a cluster give different conclusions, all of them
abstain as `correlated_disagreement`, because a shared source cannot support both.

Duplicated sources therefore never increase weight. This is tested directly in
`test_multi_agent_decision.py` and in the lifecycle tests.

Expertise comes from `AgentProfile.metadata["expertise"]` (default `1.0`). A value that
is not a positive finite number raises `ValidationError`. It is not silently replaced.

## Conflicts and missing evidence

`compare_evidence` counts distinct sources for each `(key, value)`. A key with more than
one value is **conflicting**. Source majority does not resolve a conflict: the decision
keeps every value, with its sources, in `findings`. A conflict blocks acceptance.

A key listed in `required_keys` that is not corroborated (at least `min_sources_per_key`
distinct sources, agreeing) is reported as `missing_evidence` and blocks acceptance.

## Consensus

`evaluate_consensus` requires `min_voters` distinct clusters, and a winner needs a
strict supermajority of voting weight (`threshold`, which must be in (0.5, 1.0]).
A tie is `no_consensus`. A winner's dissenters are listed in `dissent`.

Failed or missing specialists are never votes. They are listed in
`missing_specialists` with their reason (`failed`, `timeout`, `unknown_outcome`,
`no_report`, and so on). They count toward `partial`.

## Verdicts

| Verdict | Meaning | `succeeded` |
|---|---|---|
| `accepted` | Enough responders; comparable evidence agrees; a conclusion holds the threshold. | `true` (unless `require_all_specialists` and something is missing) |
| `needs_research` | Unresolved conflicts, or required evidence is missing. | `false` |
| `no_quorum` | Fewer than `min_specialists` responders, or `min_voters` not reached, or a required specialist is missing under `require_all_specialists`. | `false` |
| `no_consensus` | A tie, or no option reaches `threshold`. | `false` |

`escalated` is a separate flag. It is `true` when research rounds ran and the decision is
still not accepted. The underlying verdict stays visible, so the reason is not hidden.

## Research rounds

When the verdict is `needs_research`, `no_consensus` or `no_quorum`, and
`research_capability` is set, the Supervisor runs a **bounded** research round:

- questions come from `research_questions`: `conflict:<key>`, `missing:<key>`,
  `consensus`, `quorum`. At most 5 are sent in one round;
- each question is a step requiring `research_capability` and marked idempotent. It
  runs through the normal coordination path with the parent's **shared budget tracker**
  (delegations and attempts already spent by the parent count) and the parent's
  **approval gate**. An exhausted budget refuses the research step, and it is recorded as
  a failure;
- at most `max_research_rounds` rounds run (default 1, `0` disables them);
- research is **not** a separate durable mission and is **not** checkpointed. On resume it
  runs again, which is why research steps must be safe to repeat;
- research results are kept in `CoordinationReport.research_results` and are not mixed
  into `results`. Their outcomes are added to the decision. A research failure counts as
  a missing specialist.

Research cannot resolve a conflict by adding sources. The conflicting claim stays in the
record, so the run escalates. Automatic re-evaluation of the disputing specialist is not
implemented (see Limits).

## Configuration (library-level)

`DecisionPolicy` fields, with defaults and validation:

| Field | Default | Validation |
|---|---|---|
| `min_specialists` | 2 | ≥ 1 |
| `min_voters` | 2 | ≥ 1 |
| `threshold` | 2/3 | in (0.5, 1.0] |
| `min_sources_per_key` | 2 | ≥ 1 |
| `correlation_threshold` | 0.5 | in (0, 1] |
| `max_age_days` | 365.0 | > 0 |
| `min_quality` | 0.2 | in [0, 1] |
| `require_all_specialists` | False | |
| `required_keys` | () | |
| `research_capability` | None | non-empty when set |
| `max_research_rounds` | 1 | ≥ 0 |

The policy in use is copied into `DecisionRecord.policy`, so a stored decision says which
thresholds produced it. The policy itself is not persisted: a resumed mission must be
given the same policy again.

## Trace and provenance

`DecisionRecord.trace` lists every step: collect, validate, compare, consensus, verdict,
and each discarded or revised report. `to_dict()` serialises the whole record with JSON
types only. The durable mission state stores it under `decision`, and each result's
`report` keeps its sources.

Metrics (counters, bounded labels): `multi_agent_decisions_total{verdict}`,
`multi_agent_evidence_conflicts_total`, `multi_agent_partial_decisions_total`, and the
histogram `multi_agent_consensus_seconds`.

## Feature acceptance matrix

| Capability | Library | Supervisor integration | Persistence | Tests |
|---|---|---|---|---|
| Structured specialist reports and provenance | implemented | integrated (`_split_output` → `DelegationResult.report`) | integrated (`result_to_dict`/`from_dict`) | `test_multi_agent_evidence_persistence.py`, `test_multi_agent_decision.py` |
| Fact / assumption / opinion separation | implemented | integrated | integrated | `test_multi_agent_decision.py` |
| Contradiction and conflict detection | implemented | integrated (`needs_research`) | integrated (in decision record) | `test_multi_agent_decision.py`, `test_multi_agent_decision_lifecycle.py` |
| Duplicate-source and correlated-voter handling | implemented | integrated | integrated | decision and lifecycle tests |
| Freshness and quality weighting | implemented | integrated | integrated | `test_multi_agent_decision.py` |
| Research request for unresolved conflicts | implemented, bounded | integrated (`_decide`; shared budget and approval gate) | durable missions checkpoint and replay the research trail; an uncommitted idempotent interruption may be retried | `test_multi_agent_decision_lifecycle.py`, `test_dag_review.py` |
| Abstention, insufficient evidence, weak evidence | implemented | integrated | integrated | decision tests |
| Configurable threshold and quorum | implemented | integrated | policy copied into the record and persisted in durable mission state / DAG `goal_spec` | threshold-boundary and restart tests |
| Failed and partial specialists | implemented | integrated (`succeeded` follows verdict) | integrated | lifecycle tests |
| Resume keeps reports and re-evaluates decision | implemented | integrated | integrated (restored reports) | `test_multi_agent_evidence_persistence.py` |
| Spy proof that Supervisor calls both systems | verified | integrated | n/a | `test_supervisor_really_invokes_evidence_comparison_and_consensus` |
| HTTP coordination with a decision policy | implemented | integrated (`POST /v1/supervisor/coordinate`) | record in the mission state | `test_decision_integration.py` |
| DAG planning executor with a decision and independent review | implemented | integrated (`result.decision`, `decision_not_accepted`; `DagReviewCoordinator` → `MissionService.run`) | policy, decision, review, and resolution trail survive restart | `test_decision_integration.py`, `test_dag_review.py` |
| Automatic re-evaluation of the disputing specialist | implemented, bounded (`max_resolution_rounds`) | integrated (`_decide` resolution loop) | every round in the trail; replayed on resume | `test_multi_agent_review_lifecycle.py`, `test_review_http.py` |
| Reviewer roles, capability profiles, and assignment | implemented | integrated (`reviewer_capability`, `target_agent_id`) | review steps in the trail | `test_multi_agent_review.py`, `test_multi_agent_review_lifecycle.py` |
| Structured review reports (findings, evidence, severity, confidence) | implemented | integrated | integrated (`decision.review`) | `test_multi_agent_review.py` |
| Reviewer independence: self-review, duplicates, wrong subject, copied conclusion | implemented | integrated | integrated | `test_multi_agent_review.py` |
| Reviewer source overlap and correlated votes | implemented | integrated | integrated | `test_multi_agent_review.py` |
| Weighted reviewer quorum and critical veto | implemented | integrated | integrated | `test_multi_agent_review.py`, `test_review_http.py` |
| Review disagreement stays explicit (no fabricated agreement) | implemented | integrated | integrated | `test_review_http.py` |
| Review restart recovery (SQLite, killed process) | implemented | integrated | integrated | `test_review_process.py` (real `os._exit`) |
| Review budget, deadline, and dispatch limits | implemented | integrated (shared budget tracker) | per-round trail | `test_multi_agent_review_lifecycle.py`, `test_dag_review.py` |
| DAG review acceptance, rejection, waiting, and restart | implemented | integrated through `MissionService.run` | durable review mission and plan mirror | `test_dag_review.py` |
| DAG generated-work budget, deadline, and cancellation cleanup | implemented | integrated with canonical tasks and the mission scheduler | terminal plan/mission state and closed generated work | `test_dag_review.py` |
| Review policies for security or factual accuracy as separate models | **not implemented** (kinds are labels; the reviewer agent decides) | n/a | n/a | none |
| Reviewer quality calibrated from outcomes | **not implemented** | n/a | n/a | none |
| Separate distributed reviewer pool | **not implemented**; reviewers use the mission's configured executor | n/a | n/a | none |
| Probabilistic or model-based quality scoring | **not implemented** (quality is rule-based) | n/a | n/a | none |

## Limits

- **Review kinds are labels.** The `kinds` value names what a reviewer is asked to check. The
  engine does not run a different algorithm for `security` or `factual`; the reviewer agent does
  the checking.
- **Resolution is bounded.** At most `max_resolution_rounds` rounds run. A claim that is still
  disputed is escalated, not resolved. A disputed claim with no revisable specialist is escalated
  at once.
- **Reviewer assignment is static within the supervisor registry.** Reviewers are picked by
  capability (or an explicit target); no dynamic agent creation or separate reviewer pool is
  done. A durable mission with distributed dispatch uses that same executor for reviewer steps.
- **Quality is rule-based.** Kind, age, and confidence are fixed factors. Confidence is
  the value the specialist reports, and it is not calibrated.
- **Correlation uses source identifiers.** Two specialists who cite different sources for
  the same underlying fact are not detected as correlated.
- **Policy persistence depends on the entry point.** A bare library call does not persist a
  policy by itself. Durable missions restore `decision_policy` and `review_policy` from their
  checkpoint; DAG plans also store them in `goal_spec`.
- **Durable research rounds are replayed from the trail.** A recorded round is not dispatched
  again after restart. An interrupted round that never committed may be retried only under the
  existing idempotency and bounded-round rules; a bare, uncheckpointed library call has no such
  durability guarantee.
- **Capability-based steps do not promise distinct workers.** Two independent steps with the
  same capability may select the same agent. When a decision needs independent specialists,
  use distinct capabilities or explicit `agent_id` targets. The decision layer collapses
  multiple outcomes from one agent rather than counting them as independent votes.
- **Expertise is static metadata.** It is not learned from outcomes.
- Sequence and matrix describe the library behaviour verified by the tests above; they do
  not describe a live provider run.

## Related

- [`MULTI_AGENT_ARCHITECTURE.md`](MULTI_AGENT_ARCHITECTURE.md): coordination lifecycle.
- [`MULTI_AGENT_RUNTIME.md`](MULTI_AGENT_RUNTIME.md): how the Supervisor is wired to the runtime.
- [`REMAINING_LIMITATIONS.md`](REMAINING_LIMITATIONS.md): open items.
