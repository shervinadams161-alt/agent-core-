"""Specialist selection: scoring, explanation, and validated model assistance.

The registry decides *eligibility* (granted capability and tool, role, health, capacity). This
module decides *order* among the eligible agents, and records why. It is a pure layer on top of
:class:`~agent_core.multi_agent.registry.CapabilityRegistry`; it does not keep state of its own.

Scoring
-------
Each eligible agent gets one score in ``[0, 1]``, the weighted sum of six components:

* ``expertise``    ``e / (e + 1)`` from ``metadata["expertise"]`` (positive; default 1.0);
* ``quality``      smoothed verifier pass rate ``(2 * prior + passes) / (2 + verifications)``,
                   where the prior is ``metadata["quality"]`` (``[0, 1]``, default 0.5);
* ``reliability``  ``1 - failure_rate`` from attempts recorded by the registry;
* ``availability`` free slots over ``max_concurrent``;
* ``latency``      ``1 / (1 + mean_latency_seconds)``; unknown latency scores 0.5;
* ``cost``         ``1 / (1 + cost_per_call_usd)`` from ``metadata["cost_per_call_usd"]``;
                   an undeclared cost scores 0.5 and is reported as ``cost=unknown``.

Two penalties multiply the score: a *degraded* agent (recent failures) is halved, and an
*overloaded* agent (no free slot) is halved. Penalties reorder agents but never remove them, so
a saturated but healthy specialist can still be used when nobody else can take the step.

Ties break on ``agent_id``, so the same registry state always gives the same order.

Model assistance
----------------
With ``mode="model_assisted"`` a model may propose one agent from the top of the deterministic
ranking. The proposal is accepted only when it names an agent in that shortlist; anything else
(no reply, malformed reply, an id outside the shortlist, an error) falls back to the
deterministic order and the reason is recorded. A model can narrow the choice; it cannot add an
agent or bypass eligibility.
"""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from ..errors import ValidationError
from .contracts import AgentHealth
from .registry import SelectionCandidate

if TYPE_CHECKING:
    from ..providers.router import ModelRouter

SELECTION_SCHEMA_VERSION = 1
MAX_TEAM_SIZE = 5
MAX_ASSIST_SHORTLIST = 5
#: Score multiplier for an agent that failed recently (kept eligible, ranked lower).
DEGRADED_FACTOR = 0.5
#: Score multiplier for an agent with no free slot (kept eligible, ranked lower).
OVERLOADED_FACTOR = 0.5
UNKNOWN_SCORE = 0.5
SELECTION_MODES = ("deterministic", "model_assisted")
COMPONENTS: tuple[str, ...] = (
    "expertise",
    "quality",
    "reliability",
    "availability",
    "latency",
    "cost",
)
_POLICY_KEYS = frozenset({"weights", "team_size", "mode", "assist_shortlist"})
_DEFAULT_QUALITY_PRIOR = 0.5


def _finite_non_negative(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValidationError(f"{field_name} must be a number", details={"field": field_name})
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValidationError(
            f"{field_name} must be a non-negative finite number", details={"field": field_name}
        )
    return number


def _bounded_int(value: object, field_name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field_name} must be an integer", details={"field": field_name})
    if not low <= value <= high:
        raise ValidationError(
            f"{field_name} must be between {low} and {high}",
            details={"field": field_name, "allowed": [low, high]},
        )
    return value


@dataclass(frozen=True, slots=True)
class SelectionWeights:
    """Relative importance of each score component. Normalised to sum to one when used."""

    expertise: float = 0.20
    quality: float = 0.20
    reliability: float = 0.20
    availability: float = 0.15
    latency: float = 0.15
    cost: float = 0.10

    def __post_init__(self) -> None:
        total = 0.0
        for name in COMPONENTS:
            total += _finite_non_negative(getattr(self, name), f"weights.{name}")
        if total <= 0:
            raise ValidationError(
                "selection weights must not all be zero", details={"field": "weights"}
            )

    def normalized(self) -> dict[str, float]:
        values = {name: float(getattr(self, name)) for name in COMPONENTS}
        total = sum(values.values())
        return {name: value / total for name, value in values.items()}

    def to_dict(self) -> dict[str, float]:
        return {name: float(getattr(self, name)) for name in COMPONENTS}


@dataclass(frozen=True, slots=True)
class SelectionPolicy:
    """How specialists are ranked for every step of one coordination.

    ``team_size`` is how many ranked specialists the decision names for a step. The first one is
    dispatched; the others are the failover order. Steps are not fanned out to several agents
    in parallel.
    """

    weights: SelectionWeights = field(default_factory=SelectionWeights)
    team_size: int = 1
    mode: str = "deterministic"
    assist_shortlist: int = 3

    def __post_init__(self) -> None:
        _bounded_int(self.team_size, "team_size", 1, MAX_TEAM_SIZE)
        _bounded_int(self.assist_shortlist, "assist_shortlist", 1, MAX_ASSIST_SHORTLIST)
        if self.mode not in SELECTION_MODES:
            raise ValidationError(
                f"mode must be one of {list(SELECTION_MODES)}",
                details={"field": "mode", "allowed": list(SELECTION_MODES)},
            )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> SelectionPolicy:
        """Strict parse of a request policy. Unknown keys and wrong types are refused."""
        if data is None:
            return cls()
        if not isinstance(data, Mapping):
            raise ValidationError(
                "selection_policy must be an object", details={"field": "selection_policy"}
            )
        unknown = sorted(set(data) - _POLICY_KEYS)
        if unknown:
            raise ValidationError(
                f"unknown selection_policy field(s): {unknown}",
                details={"field": "selection_policy", "unknown": unknown},
            )
        weights_raw = data.get("weights")
        weights = SelectionWeights()
        if weights_raw is not None:
            if not isinstance(weights_raw, Mapping):
                raise ValidationError("weights must be an object", details={"field": "weights"})
            bad = sorted(set(weights_raw) - set(COMPONENTS))
            if bad:
                raise ValidationError(
                    f"unknown weight(s): {bad}", details={"field": "weights", "unknown": bad}
                )
            weights = SelectionWeights(**{k: weights_raw[k] for k in weights_raw})
        return cls(
            weights=weights,
            team_size=data.get("team_size", 1),
            mode=data.get("mode", "deterministic"),
            assist_shortlist=data.get("assist_shortlist", 3),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SELECTION_SCHEMA_VERSION,
            "weights": self.weights.to_dict(),
            "team_size": self.team_size,
            "mode": self.mode,
            "assist_shortlist": self.assist_shortlist,
        }


@dataclass(frozen=True, slots=True)
class ScoredCandidate:
    agent_id: str
    score: float
    components: Mapping[str, float]
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "score": self.score,
            "components": dict(self.components),
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True, slots=True)
class SelectionDecision:
    """The structured explanation of one selection for one step."""

    step_id: str
    capability: str
    tool: str | None
    mode: str
    policy: Mapping[str, Any]
    ranked: tuple[ScoredCandidate, ...]
    team: tuple[str, ...]
    excluded: tuple[Mapping[str, str], ...]
    missing_capability: bool
    assist: Mapping[str, Any] | None = None
    operator_action: str | None = None

    @property
    def chosen(self) -> str | None:
        return self.team[0] if self.team else None

    @property
    def ordered_ids(self) -> tuple[str, ...]:
        """Every eligible agent in dispatch order (team first, then the rest)."""
        rest = [c.agent_id for c in self.ranked if c.agent_id not in self.team]
        return tuple(self.team) + tuple(rest)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SELECTION_SCHEMA_VERSION,
            "step_id": self.step_id,
            "capability": self.capability,
            "tool": self.tool,
            "mode": self.mode,
            "policy": dict(self.policy),
            "chosen": self.chosen,
            "team": list(self.team),
            "ranked": [c.to_dict() for c in self.ranked],
            "excluded": [dict(e) for e in self.excluded],
            "missing_capability": self.missing_capability,
            "operator_action": self.operator_action,
            "assist": dict(self.assist) if self.assist is not None else None,
        }


def _metadata_number(
    metadata: Mapping[str, Any], key: str, default: float | None
) -> tuple[float | None, str | None]:
    """Read an optional numeric metadata value. Returns (value, problem)."""
    if key not in metadata:
        return default, None
    raw = metadata[key]
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return default, f"{key}=invalid"
    value = float(raw)
    if not math.isfinite(value) or value < 0:
        return default, f"{key}=invalid"
    return value, None


def _score_one(c: SelectionCandidate, weights: dict[str, float]) -> ScoredCandidate:
    profile = c.profile
    meta = profile.metadata
    reasons: list[str] = []

    expertise, problem = _metadata_number(meta, "expertise", 1.0)
    if problem is not None or expertise is None or expertise <= 0:
        expertise = 1.0
        reasons.append("expertise=invalid_default")
    expertise_score = expertise / (expertise + 1.0)

    prior, problem = _metadata_number(meta, "quality", _DEFAULT_QUALITY_PRIOR)
    if problem is not None or prior is None or prior > 1:
        prior = _DEFAULT_QUALITY_PRIOR
        reasons.append("quality_prior=invalid_default")
    quality_score = (2.0 * prior + c.verified_passes) / (2.0 + c.verifications)
    reasons.append(f"quality={quality_score:.2f} over {c.verifications} verifications")

    reliability_score = 1.0 - c.failure_rate
    availability_score = c.free_slots / profile.max_concurrent
    latency_score = UNKNOWN_SCORE if c.mean_latency is None else 1.0 / (1.0 + c.mean_latency)

    cost, problem = _metadata_number(meta, "cost_per_call_usd", None)
    if problem is not None:
        cost = None
        reasons.append("cost=invalid")
    if cost is None:
        cost_score = UNKNOWN_SCORE
        if problem is None:
            reasons.append("cost=unknown")
    else:
        cost_score = 1.0 / (1.0 + cost)
        reasons.append(f"cost={cost:.4f}usd_per_call (declared)")

    components = {
        "expertise": expertise_score,
        "quality": quality_score,
        "reliability": reliability_score,
        "availability": availability_score,
        "latency": latency_score,
        "cost": cost_score,
    }
    score = sum(weights[name] * components[name] for name in COMPONENTS)
    if profile.health == AgentHealth.DEGRADED:
        score *= DEGRADED_FACTOR
        reasons.append("penalty=recently_failing")
    if c.free_slots == 0:
        score *= OVERLOADED_FACTOR
        reasons.append("penalty=overloaded")
    reasons.insert(0, f"health={profile.health.value}")
    reasons.insert(1, f"free_slots={c.free_slots}/{profile.max_concurrent}")
    return ScoredCandidate(
        agent_id=profile.agent_id,
        score=round(score, 6),
        components={name: round(value, 6) for name, value in components.items()},
        reasons=tuple(reasons),
    )


def score_candidates(
    candidates: Sequence[SelectionCandidate], policy: SelectionPolicy
) -> tuple[ScoredCandidate, ...]:
    """Score eligible candidates and order them, best first. Pure and deterministic."""
    weights = policy.weights.normalized()
    # Ties keep the registry's existing order (the tiebreak), not alphabetical agent id.
    order = {c.profile.agent_id: i for i, c in enumerate(candidates)}
    scored = [_score_one(c, weights) for c in candidates]
    scored.sort(key=lambda row: (-row.score, order[row.agent_id]))
    return tuple(scored)


def _operator_action(capability: str, tool: str | None) -> str:
    wanted = f"capability {capability!r}" + (f" and tool {tool!r}" if tool else "")
    return (
        f"no registered agent holds {wanted}; register an agent with it or grant it to an "
        "existing agent, then retry"
    )


def choose_team(
    *,
    step_id: str,
    capability: str,
    tool: str | None,
    candidates: Sequence[SelectionCandidate],
    inventory: Sequence[tuple[str, str | None]],
    policy: SelectionPolicy,
    assistant: SelectionAssistant | None = None,
    attribution: Mapping[str, str] | None = None,
) -> SelectionDecision:
    """Rank the eligible candidates for one step and explain the result."""
    excluded = tuple(
        {"agent_id": agent_id, "reason": reason}
        for agent_id, reason in inventory
        if reason is not None
    )
    ranked = score_candidates(candidates, policy)
    if not ranked:
        return SelectionDecision(
            step_id=step_id,
            capability=capability,
            tool=tool,
            mode="deterministic",
            policy=policy.to_dict(),
            ranked=(),
            team=(),
            excluded=excluded,
            missing_capability=True,
            operator_action=_operator_action(capability, tool),
        )

    order = [row.agent_id for row in ranked]
    mode = "deterministic"
    assist: dict[str, Any] | None = None
    if policy.mode == "model_assisted":
        assist = {"requested": True}
        if assistant is None:
            assist.update(outcome="fallback", reason="no_assistant_configured")
        else:
            shortlist = ranked[: policy.assist_shortlist]
            proposal: str | None = None
            try:
                proposal = assistant.propose(
                    step_id=step_id,
                    capability=capability,
                    shortlist=shortlist,
                    attribution=attribution,
                )
            except Exception:
                # The reason is generic on purpose: an error text may carry provider detail.
                assist.update(outcome="fallback", reason="assistant_error")
            else:
                agent, reason = validate_proposal(proposal, [c.agent_id for c in shortlist])
                if agent is not None:
                    order = [agent] + [a for a in order if a != agent]
                    mode = "model_assisted"
                    assist.update(outcome="accepted", proposed=agent)
                else:
                    assist.update(outcome="fallback", reason=reason)
                    if proposal is not None:
                        assist["proposed"] = None  # an invalid id is not echoed back
            if assist.get("outcome") == "fallback" and "reason" not in assist:
                assist["reason"] = "unknown"
    team = tuple(order[: policy.team_size])
    return SelectionDecision(
        step_id=step_id,
        capability=capability,
        tool=tool,
        mode=mode,
        policy=policy.to_dict(),
        ranked=ranked,
        team=team,
        excluded=excluded,
        missing_capability=False,
        assist=assist,
    )


class SelectionAssistant(Protocol):
    """Proposes one agent id from a shortlist. The proposal is validated before use."""

    def propose(
        self,
        *,
        step_id: str,
        capability: str,
        shortlist: Sequence[ScoredCandidate],
        attribution: Mapping[str, str] | None = None,
    ) -> str | None: ...


def validate_proposal(proposal: str | None, shortlist_ids: Sequence[str]) -> tuple[str | None, str]:
    """Deterministic check of a proposal: ``(agent_id, "accepted")`` or ``(None, reason)``."""
    if proposal is None:
        return None, "no_proposal"
    if proposal not in shortlist_ids:
        return None, "not_in_shortlist"
    return proposal, "accepted"


def parse_proposal(text: str) -> str | None:
    """Strict reply parse: a JSON object with one string ``agent_id``. Anything else is None."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("agent_id")
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


_ATTRIBUTION_KEYS = frozenset({"mission_id", "supervisor_id", "role"})


class RouterSelectionAssistant:
    """A :class:`SelectionAssistant` backed by the existing :class:`ModelRouter`.

    The prompt contains agent ids, scores and reasons only: no payloads, prompts or credentials.
    Calls go through ``ModelRouter.generate``, so provider budgets and fallbacks apply.
    """

    def __init__(
        self,
        router: ModelRouter,
        *,
        provider: str | None = None,
        model: str | None = None,
    ) -> None:
        self._router = router
        self._provider = provider
        self._model = model

    def propose(
        self,
        *,
        step_id: str,
        capability: str,
        shortlist: Sequence[ScoredCandidate],
        attribution: Mapping[str, str] | None = None,
    ) -> str | None:
        from ..providers.base import ModelMessage, ModelRequest

        lines = [f"- {c.agent_id} (score {c.score}): " + "; ".join(c.reasons) for c in shortlist]
        content = (
            f"Step {step_id} needs capability {capability!r}. Candidates:\n"
            + "\n".join(lines)
            + '\nReply with only JSON of the form {"agent_id": "<one candidate id>"}.'
        )
        request = ModelRequest(
            request_id=f"select_{uuid.uuid4().hex[:12]}",
            messages=(ModelMessage(role="user", content=content),),
            system="You choose one specialist from a shortlist. Never invent an id.",
            provider=self._provider,
            model=self._model,
            max_output_tokens=64,
            # Attribution keys (mission_id, supervisor_id, role) make the router charge this
            # spend to the same ledger scopes the supervisor's admission check gates on.
            metadata={
                **{k: v for k, v in (attribution or {}).items() if k in _ATTRIBUTION_KEYS},
                "purpose": "agent_selection",
                "step_id": step_id,
            },
        )
        result = self._router.generate(request)
        return parse_proposal(result.response.content)


__all__ = [
    "COMPONENTS",
    "DEGRADED_FACTOR",
    "MAX_ASSIST_SHORTLIST",
    "MAX_TEAM_SIZE",
    "OVERLOADED_FACTOR",
    "SELECTION_MODES",
    "SELECTION_SCHEMA_VERSION",
    "RouterSelectionAssistant",
    "ScoredCandidate",
    "SelectionAssistant",
    "SelectionDecision",
    "SelectionPolicy",
    "SelectionWeights",
    "choose_team",
    "parse_proposal",
    "score_candidates",
    "validate_proposal",
]
