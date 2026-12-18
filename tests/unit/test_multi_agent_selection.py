"""Agent selection and per-step model routing (Mission 3).

Selection is deterministic and explained. The model-assisted path can only choose from the
deterministic shortlist; anything else is rejected and the deterministic choice stands.
Routes are planned by ``ModelRouter.plan`` (no provider call) and recorded per attempt.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from agent_core.errors import NoCompatibleProviderError, ValidationError
from agent_core.multi_agent.bus import AgentMessageBus
from agent_core.multi_agent.contracts import AgentProfile, AgentRole, DelegatedStep
from agent_core.multi_agent.durable import result_from_dict, result_to_dict
from agent_core.multi_agent.missions import deserialize_step, serialize_step
from agent_core.multi_agent.model_routing import StepModelPolicy, route_step
from agent_core.multi_agent.registry import CapabilityRegistry, SelectionCandidate
from agent_core.multi_agent.selection import (
    SelectionPolicy,
    choose_team,
    score_candidates,
    validate_proposal,
)
from agent_core.multi_agent.supervisor import SupervisorAgent
from agent_core.providers.config import ProviderConfig
from agent_core.providers.mock import MockProvider
from agent_core.providers.registry import ProviderRegistry
from agent_core.providers.router import ModelRouter


def _candidate(
    agent_id: str, *, free_slots: int = 2, metadata: dict | None = None
) -> SelectionCandidate:
    profile = AgentProfile(
        agent_id=agent_id,
        role=AgentRole.EXECUTOR,
        capabilities=frozenset({"draft"}),
        max_concurrent=2,
        metadata=metadata or {},
    )
    return SelectionCandidate(
        profile=profile,
        rank=0,
        free_slots=free_slots,
        failure_rate=0.0,
        mean_latency=None,
    )


def _router(provider: MockProvider | None = None) -> ModelRouter:
    providers = ProviderRegistry()
    providers.register(
        provider or MockProvider("mock"),
        ProviderConfig(name="mock", kind="mock", default_model="mock-fast"),
    )
    return ModelRouter(providers)


# ----------------------------------------------------------------- scoring and selection


def test_equal_candidates_keep_the_registry_order_as_tiebreak() -> None:
    # Alphabetically "a" < "b", but the registry listed "b" first: that order must win.
    ranked = score_candidates([_candidate("b"), _candidate("a")], SelectionPolicy())
    assert [row.agent_id for row in ranked] == ["b", "a"]


def test_overloaded_agent_ranks_below_one_with_free_slots() -> None:
    ranked = score_candidates(
        [_candidate("busy", free_slots=0), _candidate("free", free_slots=2)],
        SelectionPolicy(),
    )
    assert ranked[0].agent_id == "free"
    assert "penalty=overloaded" in ranked[1].reasons


def test_decision_explains_exclusions_and_the_chosen_agent() -> None:
    decision = choose_team(
        step_id="s1",
        capability="draft",
        tool=None,
        candidates=[_candidate("w1")],
        inventory=[("w1", None), ("w2", "missing_capability:draft")],
        policy=SelectionPolicy(),
    )
    assert decision.chosen == "w1"
    assert decision.excluded == ({"agent_id": "w2", "reason": "missing_capability:draft"},)
    assert decision.assist is None
    payload = decision.to_dict()
    assert payload["team"] == ["w1"]
    assert payload["ranked"][0]["agent_id"] == "w1"


class _FixedAssistant:
    def __init__(self, answer: str | None) -> None:
        self.answer = answer
        self.calls = 0

    def propose(self, *, step_id, capability, shortlist, attribution=None):  # type: ignore[no-untyped-def]
        self.calls += 1
        return self.answer


def test_model_assisted_rejection_keeps_the_deterministic_choice() -> None:
    policy = SelectionPolicy.from_dict({"mode": "model_assisted"})
    candidates = [_candidate("top", free_slots=2), _candidate("second", free_slots=1)]
    baseline = choose_team(
        step_id="s1",
        capability="draft",
        tool=None,
        candidates=candidates,
        inventory=[],
        policy=SelectionPolicy(),
    )
    assistant = _FixedAssistant("ghost-agent")  # not on the shortlist
    decision = choose_team(
        step_id="s1",
        capability="draft",
        tool=None,
        candidates=candidates,
        inventory=[],
        policy=policy,
        assistant=assistant,
    )
    assert assistant.calls == 1
    assert decision.mode == "deterministic"
    assert decision.chosen == baseline.chosen
    # An invalid id is cleared, never echoed back.
    assert decision.assist == {
        "requested": True,
        "outcome": "fallback",
        "reason": "not_in_shortlist",
        "proposed": None,
    }
    assert "ghost-agent" not in str(decision.to_dict())


def test_model_assisted_accepts_only_a_shortlisted_proposal() -> None:
    policy = SelectionPolicy.from_dict({"mode": "model_assisted"})
    candidates = [_candidate("top", free_slots=2), _candidate("second", free_slots=1)]
    decision = choose_team(
        step_id="s1",
        capability="draft",
        tool=None,
        candidates=candidates,
        inventory=[],
        policy=policy,
        assistant=_FixedAssistant("second"),
    )
    assert decision.mode == "model_assisted"
    assert decision.chosen == "second"
    assert decision.assist == {"requested": True, "outcome": "accepted", "proposed": "second"}


def test_validate_proposal_is_strict() -> None:
    assert validate_proposal(None, ["a"]) == (None, "no_proposal")
    assert validate_proposal("z", ["a"]) == (None, "not_in_shortlist")
    assert validate_proposal("a", ["a"]) == ("a", "accepted")


def test_selection_policy_rejects_unknown_keys() -> None:
    with pytest.raises(ValidationError):
        SelectionPolicy.from_dict({"mode": "deterministic", "surprise": 1})


# ----------------------------------------------------------------- model routing


def test_operator_override_wins_over_agent_preference() -> None:
    route = route_step(
        _router(),
        step_id="s1",
        agent_id="w1",
        attempt=0,
        policy=StepModelPolicy.from_dict({"provider": "mock", "model": "mock-large"}),
        agent_provider="mock",
        agent_model="mock-fast",
        content="hello",
    )
    assert route.origin == "operator_override"
    assert route.provider == "mock"
    assert route.model == "mock-large"


def test_agent_preference_is_used_when_the_step_has_no_override() -> None:
    route = route_step(
        _router(),
        step_id="s1",
        agent_id="w1",
        attempt=0,
        policy=StepModelPolicy.from_dict({}),
        agent_provider="mock",
        agent_model="mock-large",
        content="hello",
    )
    assert route.origin == "agent_preference"
    assert route.model == "mock-large"


def test_router_default_applies_when_nothing_is_preferred() -> None:
    route = route_step(
        _router(),
        step_id="s1",
        agent_id="w1",
        attempt=0,
        policy=StepModelPolicy.from_dict({}),
        agent_provider=None,
        agent_model=None,
        content="hello",
    )
    assert route.origin == "router_default"
    assert route.provider == "mock"


def test_route_planning_makes_no_provider_call() -> None:
    provider = MockProvider("mock")
    route_step(
        _router(provider),
        step_id="s1",
        agent_id="w1",
        attempt=0,
        policy=StepModelPolicy.from_dict({"model": "mock-large"}),
        agent_provider=None,
        agent_model=None,
        content="hello",
    )
    assert provider.calls == []


def test_unknown_model_is_refused_when_no_default_exists() -> None:
    with pytest.raises(NoCompatibleProviderError):
        route_step(
            _router(),
            step_id="s1",
            agent_id="w1",
            attempt=0,
            policy=StepModelPolicy.from_dict({"model": "no-such-model"}),
            agent_provider=None,
            agent_model=None,
            content="hello",
        )


def test_operator_pin_is_not_silently_replaced_by_the_router_default() -> None:
    providers = ProviderRegistry()
    providers.register(
        MockProvider("mock"),
        ProviderConfig(name="mock", kind="mock", default_model="mock-fast"),
    )
    router = ModelRouter(providers, default_provider="mock", default_model="mock-fast")
    with pytest.raises(NoCompatibleProviderError):
        route_step(
            router,
            step_id="s1",
            agent_id="w1",
            attempt=0,
            policy=StepModelPolicy.from_dict({"provider": "mock", "model": "no-such-model"}),
            agent_provider=None,
            agent_model=None,
            content="hello",
        )


def test_unavailable_agent_preference_is_refused_not_substituted() -> None:
    # Fail closed: an agent's preferred model that is not available is refused, so the
    # supervisor fails over to another worker instead of silently changing the model.
    providers = ProviderRegistry()
    providers.register(
        MockProvider("mock"),
        ProviderConfig(name="mock", kind="mock", default_model="mock-fast"),
    )
    router = ModelRouter(providers, default_provider="mock", default_model="mock-fast")
    with pytest.raises(NoCompatibleProviderError):
        route_step(
            router,
            step_id="s1",
            agent_id="w1",
            attempt=0,
            policy=StepModelPolicy.from_dict({}),
            agent_provider="mock",
            agent_model="no-such-model",
            content="hello",
        )


def test_cost_cap_parses_as_decimal() -> None:
    policy = StepModelPolicy.from_dict({"max_estimated_cost_usd": "0.02"})
    assert policy.max_estimated_cost_usd == Decimal("0.02")


def test_step_model_policy_rejects_unknown_keys() -> None:
    with pytest.raises(ValidationError):
        StepModelPolicy.from_dict({"model": "mock-large", "temperature": 2})


# ----------------------------------------------------------------- supervisor wiring


class _Recorder:
    def __init__(self) -> None:
        self.payloads: list[dict] = []

    def __call__(self, agent, step_id, payload):  # type: ignore[no-untyped-def]
        self.payloads.append(dict(payload))
        return f"out-{step_id}"


def _supervisor(router: ModelRouter | None) -> SupervisorAgent:
    reg = CapabilityRegistry()
    reg.register(
        AgentProfile(
            agent_id="writer",
            role=AgentRole.EXECUTOR,
            capabilities=frozenset({"draft"}),
            max_concurrent=2,
        )
    )
    return SupervisorAgent("sup-select", reg, AgentMessageBus(), model_router=router)


def test_routed_step_hands_its_model_route_to_the_executor_and_records_it() -> None:
    rec = _Recorder()
    step = DelegatedStep(
        step_id="s1",
        required_capability="draft",
        model_policy={"provider": "mock", "model": "mock-large"},
    )
    report = _supervisor(_router()).coordinate([step], rec)
    assert report.succeeded
    assert rec.payloads[0]["model_route"]["model"] == "mock-large"
    result = report.results["s1"]
    assert result.model_routes[0]["origin"] == "operator_override"
    assert result.selections[0]["chosen"] == "writer"


def test_step_without_a_policy_is_not_routed() -> None:
    rec = _Recorder()
    report = _supervisor(_router()).coordinate(
        [DelegatedStep(step_id="s1", required_capability="draft")], rec
    )
    assert report.succeeded
    assert "model_route" not in rec.payloads[0]
    assert report.results["s1"].model_routes == ()


def test_policy_without_a_router_fails_validation_before_any_work() -> None:
    rec = _Recorder()
    step = DelegatedStep(
        step_id="s1", required_capability="draft", model_policy={"model": "mock-large"}
    )
    with pytest.raises(ValidationError):
        _supervisor(None).coordinate([step], rec)
    assert rec.payloads == []


# ----------------------------------------------------------------- persistence


def test_model_policy_survives_a_mission_step_round_trip() -> None:
    step = DelegatedStep(
        step_id="s1",
        required_capability="draft",
        model_policy={"provider": "mock", "model": "mock-large"},
    )
    restored = deserialize_step(serialize_step(step))
    assert dict(restored.model_policy or {}) == {"provider": "mock", "model": "mock-large"}


def test_selections_and_routes_survive_a_result_round_trip() -> None:
    rec = _Recorder()
    step = DelegatedStep(
        step_id="s1",
        required_capability="draft",
        model_policy={"provider": "mock", "model": "mock-large"},
    )
    result = _supervisor(_router()).coordinate([step], rec).results["s1"]
    restored = result_from_dict(result_to_dict(result))
    assert restored.selections == result.selections
    assert restored.model_routes == result.model_routes
    assert restored.model_routes[0]["model"] == "mock-large"
