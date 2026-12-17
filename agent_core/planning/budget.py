"""BudgetLedger-backed plan budget guard.

The provider :class:`~agent_core.providers.intelligence.BudgetLedger` remains
the single global source of truth for token/cost accounting.  Plans add a
*scope*: a bounded token/cost allowance recorded on the plan.  The guard

1. reads the live ledger snapshot before each unit of work;
2. records actual usage from canonical model-invocation metadata, plus the
   planner's own model calls, so the plan-scoped allowance is visible;
3. stops admitting new steps once the allowance is exhausted.

The guard deliberately does **not** reserve the plan allowance in the global
ledger.  The model router already performs an atomic reservation for the
actual provider call; a second, overlapping plan-sized reservation would
make that call fail against its own hold and would make concurrent steps
compete for the same tokens.  The canonical router reservation is therefore
the admission authority; this class is the plan-scoped accounting/guard
layer over the same ledger.

A single step can still cross a plan ceiling because provider usage is only
known after the call.  ``exceeded()`` lets the executor fail the plan instead
of silently reporting success with an over-budget result.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from ..errors import BudgetExceededError


@dataclass(frozen=True, slots=True)
class BudgetUsage:
    tokens: int = 0
    cost_usd: float = 0.0

    def to_dict(self) -> dict[str, float | int]:
        return {"tokens": self.tokens, "cost_usd": round(self.cost_usd, 8)}


def usage_from_invocations(invocations: Any) -> BudgetUsage:
    """Sum canonical model-invocation usage dictionaries."""
    tokens = 0
    cost = 0.0
    for invocation in invocations:
        usage = getattr(invocation, "usage", None)
        if not isinstance(usage, Mapping):
            continue
        total = usage.get("total_tokens")
        if not isinstance(total, int):
            total = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
        tokens += max(0, int(total))
        actual = usage.get("actual_cost_usd")
        estimated = usage.get("estimated_cost_usd")
        value = actual if isinstance(actual, int | float) else estimated
        if isinstance(value, int | float):
            cost += max(0.0, float(value))
    return BudgetUsage(tokens=tokens, cost_usd=cost)


def usage_from_model_usage(usage: Any) -> BudgetUsage:
    """Convert a provider ``ModelUsage`` (or its dict) to plan budget usage."""
    if usage is None:
        return BudgetUsage()
    if isinstance(usage, Mapping):
        total = usage.get("total_tokens")
        if not isinstance(total, int):
            total = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
        actual = usage.get("actual_cost_usd")
        estimated = usage.get("estimated_cost_usd")
    else:
        total = getattr(usage, "total_tokens", 0)
        actual = getattr(usage, "actual_cost_usd", None)
        estimated = getattr(usage, "estimated_cost_usd", None)
    cost = actual if isinstance(actual, int | float) else estimated
    return BudgetUsage(
        tokens=max(0, int(total or 0)),
        cost_usd=max(0.0, float(cost)) if isinstance(cost, int | float) else 0.0,
    )


class PlanBudget:
    """Bounded plan-scoped budget backed by the global BudgetLedger."""

    def __init__(
        self,
        ledger: Any | None,
        *,
        plan_id: str,
        revision: int,
        max_tokens: int = 0,
        max_cost_usd: float | None = None,
        usage_so_far: BudgetUsage | None = None,
        revision_base_usage: BudgetUsage | None = None,
    ) -> None:
        self._ledger = ledger
        self._plan_id = plan_id
        self._revision = revision
        self._max_tokens = max(0, int(max_tokens))
        self._max_cost = max_cost_usd
        self._usage = usage_so_far or BudgetUsage()
        # Baseline at the start of this revision.  It is persisted on the plan
        # so a crash between provider accounting and the next plan write can
        # neither lose the baseline nor double-count this revision's tasks.
        self._baseline_usage = (
            revision_base_usage if revision_base_usage is not None else self._usage
        )
        self._has_explicit_base = revision_base_usage is not None

    @property
    def usage(self) -> BudgetUsage:
        return self._usage

    @property
    def revision_base_usage(self) -> BudgetUsage:
        """Durable usage baseline that current-revision invocations add to."""
        return self._baseline_usage

    def record(self, usage: BudgetUsage) -> None:
        self._usage = BudgetUsage(
            tokens=self._usage.tokens + max(0, int(usage.tokens)),
            cost_usd=self._usage.cost_usd + max(0.0, float(usage.cost_usd)),
        )

    def sync(self, current_revision: BudgetUsage) -> None:
        """Set total plan usage to prior revisions plus this revision.

        Model invocation records are cumulative, so adding a fresh snapshot
        after every step would double-count earlier steps.  ``sync`` is
        idempotent for the same persisted invocation set.
        """
        self._usage = BudgetUsage(
            tokens=self._baseline_usage.tokens + max(0, int(current_revision.tokens)),
            cost_usd=self._baseline_usage.cost_usd + max(0.0, float(current_revision.cost_usd)),
        )

    def start_revision(self, current_revision: BudgetUsage) -> None:
        """Rebase ``sync`` when resuming a partially executed revision.

        The persisted total already contains this revision's earlier task
        usage.  Subtract that snapshot from the baseline so the next ``sync``
        (which re-reads the same cumulative invocation rows) does not count it
        twice.
        """
        if self._has_explicit_base:
            return
        self._baseline_usage = BudgetUsage(
            tokens=max(0, self._usage.tokens - max(0, int(current_revision.tokens))),
            cost_usd=max(0.0, self._usage.cost_usd - max(0.0, float(current_revision.cost_usd))),
        )

    def remaining_tokens(self) -> int | None:
        if self._max_tokens <= 0:
            return None
        return max(0, self._max_tokens - self._usage.tokens)

    def check(self) -> None:
        remaining_tokens = self.remaining_tokens()
        if remaining_tokens is not None and remaining_tokens <= 0:
            raise BudgetExceededError(
                "plan token budget exhausted",
                details={
                    "reason": "plan_token_budget",
                    "plan_id": self._plan_id,
                    "max_tokens": self._max_tokens,
                    "used_tokens": self._usage.tokens,
                },
            )
        if self._max_cost is not None and self._usage.cost_usd >= self._max_cost:
            raise BudgetExceededError(
                "plan cost budget exhausted",
                details={
                    "reason": "plan_cost_budget",
                    "plan_id": self._plan_id,
                    "max_cost_usd": self._max_cost,
                    "used_cost_usd": round(self._usage.cost_usd, 8),
                },
            )
        if self._ledger is not None:
            snapshot = self._ledger.snapshot()
            if snapshot.remaining_tokens <= 0:
                raise BudgetExceededError(
                    "global token budget exhausted",
                    details={"reason": "token_budget", "plan_id": self._plan_id},
                )
            if snapshot.remaining_cost_usd <= 0:
                raise BudgetExceededError(
                    "global cost budget exhausted",
                    details={"reason": "cost_budget", "plan_id": self._plan_id},
                )

    def exceeded(self) -> BudgetExceededError | None:
        """Return the overrun error when recorded usage is above a ceiling.

        Unlike :meth:`check` (which refuses work at the boundary), this is used
        after a unit of work to decide whether an already-produced result may
        be reported as successful.  Exactly reaching a ceiling is allowed;
        crossing it is not.
        """
        if self._max_tokens > 0 and self._usage.tokens > self._max_tokens:
            return BudgetExceededError(
                "plan token budget exceeded",
                details={
                    "reason": "plan_token_budget",
                    "plan_id": self._plan_id,
                    "max_tokens": self._max_tokens,
                    "used_tokens": self._usage.tokens,
                },
            )
        if self._max_cost is not None and self._usage.cost_usd > self._max_cost:
            return BudgetExceededError(
                "plan cost budget exceeded",
                details={
                    "reason": "plan_cost_budget",
                    "plan_id": self._plan_id,
                    "max_cost_usd": self._max_cost,
                    "used_cost_usd": round(self._usage.cost_usd, 8),
                },
            )
        return None

    @contextmanager
    def hold(self, scope: str) -> Any:
        """Admit one unit of work against the live global ledger.

        ``scope`` is retained for diagnostics/compatibility.  The actual
        provider reservation belongs to the router; see the module docstring
        for why the plan must not reserve the same capacity a second time.
        """
        del scope
        self.check()
        yield

    def release_all(self) -> None:
        """Compatibility no-op: this guard no longer owns reservations."""


def _usage_value(record: Mapping[str, Any], key: str) -> BudgetUsage | None:
    raw = record.get(key)
    if not isinstance(raw, Mapping):
        return None
    return BudgetUsage(
        tokens=int(raw.get("tokens") or 0),
        cost_usd=float(raw.get("cost_usd") or 0.0),
    )


def budget_from_record(
    record: Mapping[str, Any], *, ledger: Any | None, plan_id: str, revision: int
) -> PlanBudget:
    usage = _usage_value(record, "usage") or BudgetUsage()
    return PlanBudget(
        ledger,
        plan_id=plan_id,
        revision=revision,
        max_tokens=int(record.get("max_tokens") or 0),
        max_cost_usd=(
            float(record["max_cost_usd"])
            if isinstance(record.get("max_cost_usd"), int | float)
            else None
        ),
        usage_so_far=usage,
        revision_base_usage=_usage_value(record, "revision_base_usage"),
    )


__all__ = [
    "BudgetUsage",
    "PlanBudget",
    "budget_from_record",
    "usage_from_invocations",
    "usage_from_model_usage",
]
