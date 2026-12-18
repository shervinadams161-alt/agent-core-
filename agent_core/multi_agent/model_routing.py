"""Per-step model routing on top of the existing :class:`~agent_core.providers.router.ModelRouter`.

A step that declares a :class:`StepModelPolicy` is routed at the moment it is dispatched to an
agent, once per attempt. The route therefore reflects provider health at that moment: when a
provider becomes unavailable, the next attempt is routed again instead of reusing a plan made
earlier in the mission.

Precedence of the requested model (the first one the router considers):

1. ``operator_override``: the step's own ``provider`` and/or ``model`` pin;
2. ``agent_preference``: the agent's ``preferred_provider`` / ``preferred_model``;
3. ``router_default``: the router's configured default.

After the requested model, the router tries the configured fallback chain, then the step's own
``fallback`` list, in that order. Nothing else is tried. A candidate that does not declare the
needed capabilities, or whose cost cannot be shown to fit the cap, is recorded and skipped. If
nothing fits, :class:`NoCompatibleProviderError` is raised. No model is substituted silently.

No provider is called here. :func:`route_step` only plans.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from ..errors import NoCompatibleProviderError, ValidationError
from ..providers.base import ModelMessage, ModelRequest, ModelRequirements
from ..providers.router import ModelRouter, RouteConstraints

MAX_STEP_FALLBACK = 5
MAX_STEP_OUTPUT_TOKENS = 8192
_POLICY_KEYS = frozenset(
    {
        "provider",
        "model",
        "fallback",
        "max_output_tokens",
        "max_estimated_cost_usd",
        "require_known_pricing",
        "structured_output",
        "tool_calls",
        "streaming",
    }
)
ORIGINS = ("operator_override", "agent_preference", "router_default")


def _optional_name(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(
            f"{field_name} must be a non-empty string", details={"field": field_name}
        )
    return value.strip()


def _flag(value: object, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ValidationError(f"{field_name} must be a boolean", details={"field": field_name})
    return value


def _parse_cost(value: object) -> Decimal | None:
    """A cap in USD. Accepts a decimal string or a non-negative number; never a float guess."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        raise ValidationError(
            "max_estimated_cost_usd must be a decimal string or number",
            details={"field": "max_estimated_cost_usd"},
        )
    text = repr(value) if isinstance(value, float) else str(value)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValidationError(
            "max_estimated_cost_usd must be finite", details={"field": "max_estimated_cost_usd"}
        )
    try:
        cost = Decimal(text)
    except InvalidOperation as exc:
        raise ValidationError(
            "max_estimated_cost_usd must be a decimal amount",
            details={"field": "max_estimated_cost_usd"},
        ) from exc
    if not cost.is_finite() or cost < 0:
        raise ValidationError(
            "max_estimated_cost_usd must be a non-negative amount",
            details={"field": "max_estimated_cost_usd"},
        )
    return cost


@dataclass(frozen=True, slots=True)
class StepModelPolicy:
    """What a step needs from its model. Validated on construction; JSON-safe via ``to_dict``."""

    provider: str | None = None
    model: str | None = None
    fallback: tuple[tuple[str, str], ...] = ()
    max_output_tokens: int = 512
    max_estimated_cost_usd: Decimal | None = None
    require_known_pricing: bool = False
    structured_output: bool = False
    tool_calls: bool = False
    streaming: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.max_output_tokens, bool) or not isinstance(self.max_output_tokens, int):
            raise ValidationError(
                "max_output_tokens must be an integer", details={"field": "max_output_tokens"}
            )
        if not 1 <= self.max_output_tokens <= MAX_STEP_OUTPUT_TOKENS:
            raise ValidationError(
                f"max_output_tokens must be between 1 and {MAX_STEP_OUTPUT_TOKENS}",
                details={"field": "max_output_tokens"},
            )
        if len(self.fallback) > MAX_STEP_FALLBACK:
            raise ValidationError(
                f"fallback allows at most {MAX_STEP_FALLBACK} entries",
                details={"field": "fallback"},
            )
        for pair in self.fallback:
            if len(pair) != 2 or not all(isinstance(p, str) and p.strip() for p in pair):
                raise ValidationError(
                    "each fallback entry needs a provider and a model",
                    details={"field": "fallback"},
                )
        if self.max_estimated_cost_usd is not None and not isinstance(
            self.max_estimated_cost_usd, Decimal
        ):
            raise ValidationError(
                "max_estimated_cost_usd must be a Decimal",
                details={"field": "max_estimated_cost_usd"},
            )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StepModelPolicy:
        if not isinstance(data, Mapping):
            raise ValidationError(
                "model_policy must be an object", details={"field": "model_policy"}
            )
        unknown = sorted(set(data) - _POLICY_KEYS)
        if unknown:
            raise ValidationError(
                f"unknown model_policy field(s): {unknown}",
                details={"field": "model_policy", "unknown": unknown},
            )
        fallback_raw = data.get("fallback", [])
        if not isinstance(fallback_raw, list):
            raise ValidationError("fallback must be a list", details={"field": "fallback"})
        pairs: list[tuple[str, str]] = []
        for entry in fallback_raw:
            if not isinstance(entry, Mapping) or set(entry) - {"provider", "model"}:
                raise ValidationError(
                    "fallback entries are {provider, model} objects", details={"field": "fallback"}
                )
            provider = _optional_name(entry.get("provider"), "fallback.provider")
            model = _optional_name(entry.get("model"), "fallback.model")
            if provider is None or model is None:
                raise ValidationError(
                    "fallback entries need both provider and model", details={"field": "fallback"}
                )
            pairs.append((provider, model))
        max_tokens = data.get("max_output_tokens", 512)
        return cls(
            provider=_optional_name(data.get("provider"), "provider"),
            model=_optional_name(data.get("model"), "model"),
            fallback=tuple(dict.fromkeys(pairs)),
            max_output_tokens=max_tokens,
            max_estimated_cost_usd=_parse_cost(data.get("max_estimated_cost_usd")),
            require_known_pricing=_flag(
                data.get("require_known_pricing", False), "require_known_pricing"
            ),
            structured_output=_flag(data.get("structured_output", False), "structured_output"),
            tool_calls=_flag(data.get("tool_calls", False), "tool_calls"),
            streaming=_flag(data.get("streaming", False), "streaming"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "fallback": [{"provider": p, "model": m} for p, m in self.fallback],
            "max_output_tokens": self.max_output_tokens,
            "max_estimated_cost_usd": (
                None
                if self.max_estimated_cost_usd is None
                else format(self.max_estimated_cost_usd, "f")
            ),
            "require_known_pricing": self.require_known_pricing,
            "structured_output": self.structured_output,
            "tool_calls": self.tool_calls,
            "streaming": self.streaming,
        }


@dataclass(frozen=True, slots=True)
class StepRoute:
    """The planned model for one step attempt, with every candidate that was considered."""

    step_id: str
    agent_id: str
    attempt: int
    origin: str
    provider: str
    model: str
    source: str
    explanation: str
    candidates: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "agent_id": self.agent_id,
            "attempt": self.attempt,
            "origin": self.origin,
            "provider": self.provider,
            "model": self.model,
            "source": self.source,
            "explanation": self.explanation,
            "candidates": [dict(c) for c in self.candidates],
        }


def route_step(
    router: ModelRouter,
    *,
    step_id: str,
    agent_id: str,
    attempt: int,
    policy: StepModelPolicy,
    agent_provider: str | None,
    agent_model: str | None,
    content: str,
) -> StepRoute:
    """Plan the model for one attempt. Raises ``NoCompatibleProviderError`` when none fits."""
    if policy.provider is not None or policy.model is not None:
        origin = "operator_override"
        provider, model = policy.provider, policy.model
    elif agent_provider is not None or agent_model is not None:
        origin = "agent_preference"
        provider, model = agent_provider, agent_model
    else:
        origin = "router_default"
        provider, model = None, None
    request = ModelRequest(
        request_id=f"route_{step_id}_{attempt}",
        messages=(ModelMessage(role="user", content=content),),
        provider=provider,
        model=model,
        max_output_tokens=policy.max_output_tokens,
        requirements=ModelRequirements(
            streaming=policy.streaming,
            structured_output=policy.structured_output,
            tool_calls=policy.tool_calls,
            min_output_tokens=policy.max_output_tokens,
        ),
        metadata={"agent_id": agent_id, "step_id": step_id, "purpose": "step_routing"},
    )
    decision = router.plan(
        request,
        fallback=policy.fallback,
        constraints=RouteConstraints(
            max_estimated_cost_usd=policy.max_estimated_cost_usd,
            require_known_pricing=policy.require_known_pricing,
        ),
    )
    if origin == "operator_override" and decision.source == "default":
        # An operator pin is never silently replaced by the router default. (An explicit
        # ``fallback`` chain is operator-sanctioned and is allowed.)
        raise NoCompatibleProviderError(
            "the pinned provider/model is unavailable; not substituting the router default"
        )
    return StepRoute(
        step_id=step_id,
        agent_id=agent_id,
        attempt=attempt,
        origin=origin,
        provider=decision.provider,
        model=decision.model,
        source=decision.source,
        explanation=decision.explanation,
        candidates=tuple(c.to_dict() for c in decision.candidates),
    )


__all__ = [
    "MAX_STEP_FALLBACK",
    "MAX_STEP_OUTPUT_TOKENS",
    "ORIGINS",
    "StepModelPolicy",
    "StepRoute",
    "route_step",
]
