"""Evidence and consensus wired into real SupervisorAgent.coordinate runs.

Every test here drives ``coordinate`` end to end with deterministic fake workers. The
assertions are on what the Supervisor did: which specialists ran, whether research ran,
and whether ``succeeded`` follows the verdict. Pure decision logic is covered in
``test_multi_agent_decision.py``.
"""

from __future__ import annotations

import threading

import pytest

from agent_core.multi_agent import (
    AgentMessageBus,
    AgentProfile,
    AgentRole,
    CapabilityRegistry,
    DelegatedStep,
    DelegationPolicy,
    EvidenceItem,
    EvidenceKind,
    SpecialistReport,
    Stance,
    SupervisorAgent,
)
from agent_core.multi_agent.contracts import DelegationState
from agent_core.multi_agent.decision import DecisionPolicy, Verdict

POLICY = DecisionPolicy(min_specialists=2, min_voters=2, min_sources_per_key=2)


def _registry(*agents: tuple[str, float | None]) -> CapabilityRegistry:
    """Each agent also gets a private capability, so a step can target exactly one agent."""
    reg = CapabilityRegistry()
    for agent_id, expertise in agents:
        metadata = {} if expertise is None else {"expertise": expertise}
        reg.register(
            AgentProfile(
                agent_id=agent_id,
                role=AgentRole.RESEARCHER,
                capabilities=frozenset({"research", f"only-{agent_id}"}),
                metadata=metadata,
            )
        )
    return reg


def _fact(key, value, *sources, kind=EvidenceKind.FACT, age=1.0, confidence=1.0):
    return EvidenceItem(
        claim_key=key,
        value=value,
        kind=kind,
        sources=tuple(sources),
        age_days=age,
        confidence=confidence,
    )


def _supervisor(reg: CapabilityRegistry) -> SupervisorAgent:
    return SupervisorAgent(
        "supervisor",
        reg,
        AgentMessageBus(),
        policy=DelegationPolicy(require_result_verification=False),
    )


def _step(step_id: str, agent: str | None = None, **payload) -> DelegatedStep:
    """A step pinned to one agent (via its private capability) or open to any researcher."""
    capability = f"only-{agent}" if agent else "research"
    return DelegatedStep(step_id=step_id, required_capability=capability, payload=payload)


def _reports(by_agent: dict[str, SpecialistReport]):
    """Executor returning a fixed report per agent. Records which agents ran."""
    calls: list[tuple[str, str]] = []

    def executor(agent: AgentProfile, step_id: str, payload) -> SpecialistReport:
        calls.append((agent.agent_id, step_id))
        return by_agent[agent.agent_id]

    return executor, calls


def _agree(conclusion, *items) -> SpecialistReport:
    return SpecialistReport(stance=Stance.AGREE, conclusion=conclusion, evidence=tuple(items))


def test_corroborated_specialists_are_accepted_and_the_supervisor_succeeds():
    reg = _registry(("a", None), ("b", None), ("c", None))
    executor, calls = _reports(
        {
            "a": _agree("approve", _fact("rate", "4%", "doc-1", "doc-2")),
            "b": _agree("approve", _fact("rate", "4%", "doc-3", "doc-4")),
            "c": _agree("approve", _fact("rate", "4%", "doc-5", "doc-6")),
        }
    )
    report = _supervisor(reg).coordinate(
        [_step("s1", "a"), _step("s2", "b"), _step("s3", "c")], executor, decision_policy=POLICY
    )

    assert report.decision is not None
    assert report.decision.verdict is Verdict.ACCEPTED
    assert report.decision.conclusion == "approve"
    assert report.succeeded is True
    # Each specialist's structured report is kept on its result.
    assert report.results["s1"].report is not None
    assert report.results["s1"].report.conclusion == "approve"
    assert report.research_results == ()


def test_concurrent_decision_steps_cannot_collapse_into_one_agent(monkeypatch):
    """A fast worker must not be reused for two independent specialist votes."""
    reg = CapabilityRegistry()
    for agent_id in ("a", "b"):
        reg.register(
            AgentProfile(
                agent_id=agent_id,
                role=AgentRole.RESEARCHER,
                capabilities=frozenset({"research"}),
                max_concurrent=2,
            )
        )
    # Make the lexical candidate win even when capacity scores differ.  The
    # registry still enforces max_concurrent=2, so the unfixed code can put both
    # steps on a; the decision claims must instead move the second step to b.
    original_select = reg.select

    def lexical_select(*args, **kwargs):
        return sorted(original_select(*args, **kwargs), key=lambda c: c.profile.agent_id)

    monkeypatch.setattr(reg, "select", lexical_select)
    second_started = threading.Event()
    calls: list[tuple[str, str]] = []

    def executor(agent, step_id, payload):
        calls.append((step_id, agent.agent_id))
        if step_id == "s1":
            # Keep the first selection in flight until the other step has selected.
            assert second_started.wait(timeout=2)
        else:
            second_started.set()
        return _agree(
            "approve",
            _fact("rate", "4%", f"doc-{agent.agent_id}-1", f"doc-{agent.agent_id}-2"),
        )

    report = _supervisor(reg).coordinate(
        [_step("s1"), _step("s2")], executor, decision_policy=POLICY
    )

    assert report.succeeded is True
    assert report.decision is not None and report.decision.accepted is True
    assert len({result.agent_id for result in report.results.values()}) == 2
    assert len(calls) == 2


def test_research_round_runs_but_source_count_does_not_resolve_a_conflict():
    executor, calls = _reports(
        {
            # a and b share no sources with c; the value for "rate" conflicts.
            "a": _agree("approve", _fact("rate", "4%", "doc-1", "doc-2")),
            "b": _agree("approve", _fact("rate", "4%", "doc-3", "doc-4")),
            "c": _agree("reject", _fact("rate", "3%", "doc-5", "doc-6")),
            # The research agent confirms "rate" with two sources: the conflict resolves
            # only if the new evidence is consistent with the original 4% claim.
            "r1": _agree("approve", _fact("rate", "4%", "doc-7", "doc-8")),
        }
    )
    # Research is a separate capability: only r1 matches it.
    reg2 = CapabilityRegistry()
    for agent_id in ("a", "b", "c"):
        reg2.register(
            AgentProfile(
                agent_id=agent_id,
                role=AgentRole.RESEARCHER,
                capabilities=frozenset({"research", f"only-{agent_id}"}),
            )
        )
    reg2.register(
        AgentProfile(
            agent_id="r1",
            role=AgentRole.RESEARCHER,
            capabilities=frozenset({"deep_research"}),
        )
    )
    policy = DecisionPolicy(
        min_specialists=2,
        min_voters=2,
        min_sources_per_key=2,
        research_capability="deep_research",
        max_research_rounds=1,
    )
    report = _supervisor(reg2).coordinate(
        [_step("s1", "a"), _step("s2", "b"), _step("s3", "c")], executor, decision_policy=policy
    )

    # The first pass found a conflict, so the Supervisor really ran a research round.
    assert ("r1", "research-r1-0") in calls
    assert report.research_results, "research round must run"
    assert report.decision is not None
    # Source majority is not proof: four sources for "4%" do not erase the disputed
    # "3%" claim, so the conflict stays, the decision escalates and the run fails.
    assert report.decision.verdict is Verdict.NEEDS_RESEARCH
    assert report.decision.escalated is True
    assert "rate" in report.decision.conflicts
    assert report.succeeded is False


def test_unresolved_conflict_after_research_escalates_and_fails_the_run():
    reg = CapabilityRegistry()
    for agent_id in ("a", "b", "c"):
        reg.register(
            AgentProfile(
                agent_id=agent_id,
                role=AgentRole.RESEARCHER,
                capabilities=frozenset({"research", f"only-{agent_id}"}),
            )
        )
    reg.register(
        AgentProfile(
            agent_id="r1", role=AgentRole.RESEARCHER, capabilities=frozenset({"deep_research"})
        )
    )
    executor, calls = _reports(
        {
            "a": _agree("approve", _fact("rate", "4%", "doc-1", "doc-2")),
            "b": _agree("approve", _fact("rate", "4%", "doc-3", "doc-4")),
            "c": _agree("reject", _fact("rate", "3%", "doc-5", "doc-6")),
            # The research round finds nothing new: the conflict stays.
            "r1": _agree("reject", _fact("rate", "3%", "doc-5", "doc-6")),
        }
    )
    policy = DecisionPolicy(
        min_specialists=2,
        min_voters=2,
        min_sources_per_key=2,
        research_capability="deep_research",
        max_research_rounds=1,
    )
    report = _supervisor(reg).coordinate(
        [_step("s1", "a"), _step("s2", "b"), _step("s3", "c")], executor, decision_policy=policy
    )

    assert report.decision is not None
    assert report.decision.escalated is True
    assert report.decision.accepted is False
    assert report.decision.verdict is Verdict.NEEDS_RESEARCH
    assert report.succeeded is False
    assert report.decision.conflicts  # the disagreement is preserved, not hidden
    assert len(report.research_results) == 1


def test_no_research_capability_means_conflicts_are_reported_not_researched():
    reg = _registry(("a", None), ("b", None), ("c", None))
    executor, calls = _reports(
        {
            "a": _agree("approve", _fact("rate", "4%", "doc-1", "doc-2")),
            "b": _agree("approve", _fact("rate", "4%", "doc-3", "doc-4")),
            "c": _agree("reject", _fact("rate", "3%", "doc-5", "doc-6")),
        }
    )
    report = _supervisor(reg).coordinate(
        [_step("s1", "a"), _step("s2", "b"), _step("s3", "c")], executor, decision_policy=POLICY
    )
    assert report.decision.verdict is Verdict.NEEDS_RESEARCH
    assert report.research_results == ()
    assert report.succeeded is False
    assert len(calls) == 3  # no extra worker ran


def test_duplicate_sources_across_specialists_do_not_inflate_consensus():
    reg = _registry(("a", None), ("b", None), ("c", None))
    shared = (_fact("rate", "4%", "doc-1", "doc-2"),)
    executor, _ = _reports(
        {
            "a": _agree("approve", *shared),
            "b": _agree("approve", *shared),  # cites exactly a's sources
            "c": _agree("reject", _fact("risk", "high", "doc-9", "doc-10")),
        }
    )
    report = _supervisor(reg).coordinate(
        [_step("s1", "a"), _step("s2", "b"), _step("s3", "c")], executor, decision_policy=POLICY
    )
    # Two agents for "approve" are one correlated cluster: one vote against one vote.
    assert report.decision.verdict is Verdict.NO_CONSENSUS
    assert report.succeeded is False
    assert ("a", "b") in report.decision.voter_clusters


def test_failed_specialist_is_missing_and_does_not_corrupt_consensus():
    reg = _registry(("a", None), ("b", None), ("c", None))

    def executor(agent, step_id, payload):
        if agent.agent_id == "c":
            raise RuntimeError("worker crashed")  # generic failure: no failover, no report
        return _agree(
            "approve",
            _fact("rate", "4%", f"doc-{agent.agent_id}-1", f"doc-{agent.agent_id}-2"),
        )

    report = _supervisor(reg).coordinate(
        [_step("s1", "a"), _step("s2", "b"), _step("s3", "c")], executor, decision_policy=POLICY
    )
    failed = report.results["s3"]
    assert failed.succeeded is False
    assert failed.report is None
    assert report.decision.missing_specialists == (("c", "failed"),) or any(
        agent == "c" for agent, _ in report.decision.missing_specialists
    )
    assert report.decision.partial is True
    assert report.decision.conclusion == "approve"


def test_partial_responses_below_quorum_do_not_succeed():
    reg = _registry(("a", None), ("b", None))

    def executor(agent, step_id, payload):
        if agent.agent_id == "b":
            raise RuntimeError("worker crashed")
        return _agree("approve", _fact("rate", "4%", "doc-1", "doc-2"))

    report = _supervisor(reg).coordinate(
        [_step("s1", "a"), _step("s2", "b")], executor, decision_policy=POLICY
    )
    assert report.decision.verdict is Verdict.NO_QUORUM
    assert report.succeeded is False


def test_plain_text_output_is_not_treated_as_evidence():
    reg = _registry(("a", None), ("b", None))
    report = _supervisor(reg).coordinate(
        [_step("s1", "a"), _step("s2", "b")],
        lambda agent, step_id, payload: "just a sentence, no evidence",
        decision_policy=POLICY,
    )
    assert report.decision.verdict is Verdict.NO_QUORUM
    assert report.succeeded is False
    assert all(reason == "no_report" for _, reason in report.decision.missing_specialists)
    assert report.results["s1"].output == "just a sentence, no evidence"


def test_expertise_from_profile_metadata_weights_the_vote():
    reg = _registry(("expert", 3.0), ("novice", 1.0), ("other", 1.0))
    executor, _ = _reports(
        {
            "expert": _agree("approve", _fact("k", "v", "s1", "s2")),
            "novice": _agree("reject", _fact("k", "v", "s3", "s4")),
            "other": _agree("reject", _fact("k", "v", "s5", "s6")),
        }
    )
    report = _supervisor(reg).coordinate(
        [_step("s1", "expert"), _step("s2", "novice"), _step("s3", "other")],
        executor,
        decision_policy=POLICY,
    )
    # 3.0 against 2.0 is 0.6 of the weight: below the 2/3 threshold, so no winner.
    assert report.decision.verdict is Verdict.NO_CONSENSUS
    assert report.decision.support["approve"] == pytest.approx(3.0)


def test_invalid_expertise_metadata_is_rejected_loudly():
    from agent_core.errors import ValidationError

    reg = _registry(("a", -1.0), ("b", None))
    executor, _ = _reports(
        {
            "a": _agree("approve", _fact("k", "v", "s1", "s2")),
            "b": _agree("approve", _fact("k", "v", "s3", "s4")),
        }
    )
    with pytest.raises(ValidationError):
        _supervisor(reg).coordinate(
            [_step("s1", "a"), _step("s2", "b")], executor, decision_policy=POLICY
        )


def test_without_a_policy_coordination_is_unchanged():
    reg = _registry(("a", None))
    report = _supervisor(reg).coordinate(
        [_step("s1")], lambda agent, step_id, payload: "plain output"
    )
    assert report.decision is None
    assert report.succeeded is True
    assert report.results["s1"].state == DelegationState.SUCCEEDED
    assert report.results["s1"].report is None


def test_decision_is_recorded_in_the_report_dict():
    reg = _registry(("a", None), ("b", None))
    executor, _ = _reports(
        {
            "a": _agree("approve", _fact("k", "v", "s1", "s2")),
            "b": _agree("approve", _fact("k", "v", "s3", "s4")),
        }
    )
    report = _supervisor(reg).coordinate(
        [_step("s1", "a"), _step("s2", "b")], executor, decision_policy=POLICY
    )
    data = report.decision.to_dict()
    assert data["verdict"] == "accepted"
    assert data["trace"]  # every step of the decision is traceable
    assert data["policy"]["min_voters"] == 2


def test_supervisor_really_invokes_evidence_comparison_and_consensus(monkeypatch):
    """Integration evidence: the canonical comparison and consensus functions run in coordinate."""
    import agent_core.multi_agent.decision as decision_module

    calls: dict[str, int] = {"compare": 0, "consensus": 0}
    real_compare = decision_module.compare_evidence
    real_consensus = decision_module.evaluate_consensus

    def spy_compare(*args, **kwargs):
        calls["compare"] += 1
        return real_compare(*args, **kwargs)

    def spy_consensus(*args, **kwargs):
        calls["consensus"] += 1
        return real_consensus(*args, **kwargs)

    monkeypatch.setattr(decision_module, "compare_evidence", spy_compare)
    monkeypatch.setattr(decision_module, "evaluate_consensus", spy_consensus)

    reg = _registry(("a", None), ("b", None))
    executor, _ = _reports(
        {
            "a": _agree("approve", _fact("k", "v", "s1", "s2")),
            "b": _agree("approve", _fact("k", "v", "s3", "s4")),
        }
    )
    report = _supervisor(reg).coordinate(
        [_step("s1", "a"), _step("s2", "b")], executor, decision_policy=POLICY
    )

    assert calls == {"compare": 1, "consensus": 1}
    assert report.decision.verdict is Verdict.ACCEPTED


def test_research_round_shares_the_parent_budget_and_is_refused_when_exhausted():
    """Research spends from the parent's budget tracker: a spent budget refuses research."""
    from agent_core.multi_agent.supervisor import CoordinationBudget

    reg = CapabilityRegistry()
    for agent_id in ("a", "b", "c"):
        reg.register(
            AgentProfile(
                agent_id=agent_id,
                role=AgentRole.RESEARCHER,
                capabilities=frozenset({"research", f"only-{agent_id}"}),
            )
        )
    reg.register(
        AgentProfile(
            agent_id="r1", role=AgentRole.RESEARCHER, capabilities=frozenset({"deep_research"})
        )
    )
    executor, calls = _reports(
        {
            "a": _agree("approve", _fact("rate", "4%", "doc-1", "doc-2")),
            "b": _agree("approve", _fact("rate", "4%", "doc-3", "doc-4")),
            "c": _agree("reject", _fact("rate", "3%", "doc-5", "doc-6")),
            "r1": _agree("approve", _fact("rate", "4%", "doc-7", "doc-8")),
        }
    )
    policy = DecisionPolicy(
        min_specialists=2,
        min_voters=2,
        min_sources_per_key=2,
        research_capability="deep_research",
        max_research_rounds=1,
    )
    # Three specialists use all three attempts; the research round has none left.
    report = _supervisor(reg).coordinate(
        [_step("s1", "a"), _step("s2", "b"), _step("s3", "c")],
        executor,
        decision_policy=policy,
        spend_budget=CoordinationBudget(max_attempts=3),
    )
    assert "r1" not in [agent for agent, _ in calls]  # research never reached the worker
    assert report.research_results
    assert all(not r.succeeded for r in report.research_results)
    assert report.decision.escalated is True
    assert report.succeeded is False


def test_research_round_is_not_stored_as_a_separate_durable_mission(tmp_path):
    """Research is part of its parent's mission; it does not create a second durable mission."""
    import os

    from agent_core.errors import NotFoundError
    from agent_core.multi_agent.durable import MissionStore
    from agent_core.persistence.database import SqliteDatabase
    from agent_core.persistence.migrations import apply_migrations

    database = SqliteDatabase(os.path.join(str(tmp_path), "research.db"))
    apply_migrations(database)
    try:
        counter = iter(range(1, 1000))
        store = MissionStore(
            database,
            clock=lambda: "2026-12-17T00:00:00Z",
            id_factory=lambda: f"{next(counter):06d}",
        )
        reg = CapabilityRegistry()
        for agent_id in ("a", "b", "c"):
            reg.register(
                AgentProfile(
                    agent_id=agent_id,
                    role=AgentRole.RESEARCHER,
                    capabilities=frozenset({"research", f"only-{agent_id}"}),
                )
            )
        reg.register(
            AgentProfile(
                agent_id="r1", role=AgentRole.RESEARCHER, capabilities=frozenset({"deep_research"})
            )
        )
        executor, _ = _reports(
            {
                "a": _agree("approve", _fact("rate", "4%", "doc-1", "doc-2")),
                "b": _agree("approve", _fact("rate", "4%", "doc-3", "doc-4")),
                "c": _agree("reject", _fact("rate", "3%", "doc-5", "doc-6")),
                "r1": _agree("reject", _fact("rate", "3%", "doc-5", "doc-6")),
            }
        )
        sup = SupervisorAgent(
            "supervisor",
            reg,
            AgentMessageBus(),
            policy=DelegationPolicy(require_result_verification=False),
            mission_store=store,
        )
        report = sup.coordinate(
            [_step("s1", "a"), _step("s2", "b"), _step("s3", "c")],
            executor,
            decision_policy=DecisionPolicy(
                min_specialists=2,
                min_voters=2,
                research_capability="deep_research",
                max_research_rounds=1,
            ),
        )
        assert report.research_results, "a research round must have run"
        assert store.get(report.coordination_id).mission_id == report.coordination_id
        with pytest.raises(NotFoundError):
            store.get(f"{report.coordination_id}-research-1")
    finally:
        database.close()
