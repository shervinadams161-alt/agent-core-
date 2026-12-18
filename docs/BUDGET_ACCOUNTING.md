# Token Budget and Cost Accounting

This document describes how Agent Core limits and records model usage and cost
(Mission 2). It extends the existing `BudgetLedger`, `PricingCatalog`,
`ModelPricing`, `UsageRecord`, `BudgetLimits`, `ModelUsage`, and the router
settlement path. It adds no parallel ledger.

## Principles

- **Exact money.** Costs are `Decimal` values rounded half-up to 1e-8 USD and stored
  as decimal text. Float inputs are converted through `repr`, so `0.1` stays `0.1`.
  NaN, infinities, negatives, and booleans are rejected. Legacy `REAL` columns stay
  readable.
- **No fabricated costs.** A cost is either computed from a versioned price, taken
  from a provider's reported actual, or unknown. Unknown is stored as unknown and is
  never turned into zero.
- **Labelled usage.** Every settled call records `usage_source`: `provider`
  (reported by the provider), `estimated` (computed locally because the provider
  reported no counts), or `unknown`. Estimates are never presented as
  provider-confirmed.
- **Hard limits, checked atomically.** Every reservation is checked against every
  applicable limit and written in one `BEGIN IMMEDIATE` transaction. Two processes
  sharing one database cannot oversubscribe a budget.

## Components

| Component | Where | Role |
| --- | --- | --- |
| `ModelPricing` | `providers/intelligence.py` | Per-1k rates as decimals, cached-input rate, `pricing_version`, `effective_from`. |
| `PricingCatalog` | same | Versioned prices. Picks the version in effect at call time. Flags `stale` when older than `max_age_days`. Falls back to model spec (`model_spec`) or reports `unknown`. |
| `PriceQuote` | same | Result of pricing one call: cost (or `None`), version, `pricing_status`, source. |
| `BudgetLimits` | same | Provider-wide limits: `max_tokens`, `max_cost_usd`, `fail_on_unknown_pricing`, `warn_fraction`. |
| `ScopeLimit` | same | Hard limits for one scope: total, input, and output tokens, and cost. Any unset dimension is unlimited. |
| `BudgetLedger` | same | Reserve, commit, release, mark-uncertain, reconcile, limits, reallocation, audit, reports. |
| `UsageRecord` | same | One settled call, with exact decimal cost strings, cached tokens, `usage_source`, `pricing_status`, scopes. |
| `ModelUsage` | `providers/base.py` | Provider response usage. Now carries `usage_source`. |
| `ModelRouter` | `providers/router.py` | Prices and reserves before each call, settles after, and labels usage. |
| `SupervisorAgent.coordinate_runtime` | `multi_agent/supervisor.py` | Blocks delegation when a scope is exhausted and returns a structured explanation. |
| Migration 12 | `persistence/migrations.py` | Additive columns on `provider_budget_ledger`; tables `provider_budget_scopes`, `budget_scope_limits`, `budget_audit`. |

## Lifecycle of one call

```
router.price()          -> quote (cost known? version? status?)
ledger.reserve(id, tokens, input, output, cost, scopes)
        |  raises BudgetExceededError (structured details) BEFORE any provider call
        |  returns warnings for limits at or above warn_fraction
provider call
  ├─ success  -> _settle_usage() -> ledger.commit(id, actual split, cost, source, scopes)
  ├─ failure before any usage  -> ledger.release(id)        (budget returned)
  └─ failure after response    -> ledger.mark_uncertain(id)  (stays charged)
```

Reconciliation: `commit` replaces the reserved estimate with the actual. A cost
settled from a provider's reported actual takes precedence over the estimate. If the
actual exceeds the reservation, the row is flagged `overrun` and an audit entry is
written. The provider has already done the work, so the excess is recorded, not
hidden. The next reservation is what gets refused.

Idempotency: committing the same reservation again with the same values is a no-op.
Committing with different values keeps the first settlement and writes a
`duplicate_settlement_ignored` audit entry.

## Limits

Global limits come from `BudgetLimits`, which is configured from
`AGENT_CORE_BUDGET_MAX_TOKENS`, `AGENT_CORE_BUDGET_MAX_COST_USD`, and
`AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING`.

Scope limits are set with `PUT /v1/budget/scopes/{scope_key}` (operator, audited) or
`BudgetLedger.set_scope_limit`. Scopes are attached to each reservation from request
metadata. The router uses `agent_id`, `task_id`, `role`, `supervisor_id`,
`coordination_id`, and `mission_id`, plus the provider name. Identifiers that are not
valid scope identifiers are skipped, never truncated.

Dimensions are checked independently:

- total tokens (global and per scope)
- input tokens (per scope)
- output tokens (per scope)
- cost in USD (global and per scope; only when cost is known)

A reservation with an unknown split (no input and output given) is charged in full
against both the input and the output limits. That is conservative and never
overspends a split limit.

A reservation whose cost is unknown is not checked against any cost limit. If
`fail_on_unknown_pricing` is set, it is refused outright (`reason: unknown_pricing`).

Warnings are returned from `reserve` and logged as `router.budget_warning` when a
limit reaches `warn_fraction` (default 0.8), before any refusal.

Refusals carry `details`: `reason` (`token_budget`, `scope_total_tokens`,
`scope_input_tokens`, `scope_output_tokens`, `cost_budget`, `scope_cost`,
`unknown_pricing`), `scope_key`, `dimension`, `limit`, `used`, `requested`, and
`remaining`.

## Supervisor gate

`coordinate_runtime(..., budget_ledger=ledger)` does two checks.

1. Before any delegation it checks the `supervisor:` and `coordination:` scopes. If
   one is exhausted, no step runs and no model is called. The returned
   `CoordinationReport` has `succeeded=False`, every step in `failed_steps`, and a
   `budget_exhaustion` object: `reason: "budget_exhausted"`, `scope_key`,
   `dimension`, `limit`, `used`, `remaining`, `checked_scopes`, `blocked_steps`,
   and a human-readable `message`.
2. Before each step's task is handed to the runtime, it checks the same scopes
   again. If the budget ran out mid-coordination, that step fails pre-execution and
   nothing runs.

The check is advisory. The authoritative check is still the atomic `reserve` in the
router, so a race between the Supervisor check and a concurrent call is resolved in
the ledger.

## Reporting

`GET /v1/budget/report` (operator) returns:

- `global`: configured limit and the full snapshot. Money fields are decimal strings.
- `scopes`: used, reserved, and remaining per scope, with `exhausted` and `warning`.
- `by_provider_model`: settled usage grouped by provider, model, and pricing version.
  Each group has provider-reported and estimated costs in separate fields, and
  `usage_sources` counts.
- `usage_sources`: totals of `provider`, `estimated`, and `unknown` usage.
- `warnings`: scopes at or above their warning fraction.
- `failed_or_cancelled`: released and uncertain reservations.

`usage_sources` and the per-group `usage_sources` are how a reader separates real
provider-reported usage from estimates.

## Migration 12

Additive only. Existing rows stay valid. New columns carry defaults or are nullable,
so rows written before this migration read as "split unknown" with legacy `REAL`
costs. Tables added: `provider_budget_scopes`, `budget_scope_limits`, `budget_audit`.
Migrations are append-only.

## Audit

`budget_audit` is append-only and records `limit_set`, `limit_removed`,
`reallocate`, `reset`, `overrun_recorded`, and `duplicate_settlement_ignored`.
Each entry has the actor and the reason. Changing a limit or reallocating budget
requires a non-empty reason.

## Reallocation

`BudgetLedger.reallocate(from, to, tokens=…, cost_usd=…, reason=…)` moves allowance
between two scope limits in one transaction. It refuses to take a scope below what
it has already committed (settled plus reserved), and it is audited. It is available
through the Python API only. There is no HTTP endpoint for it yet.

## Limitations

- Estimates before a call use the request's `max_output_tokens`, or 256 if absent,
  plus a character-based input estimate. These are estimates, labelled as such.
- Streaming settlement uses the final chunk's usage. If the provider reports nothing
  at the end, the usage is estimated and labelled `estimated`.
- Reallocation is not exposed over HTTP.
- Scope limits are enforced only for requests that carry the scope identifiers in
  metadata. A request without an `agent_id` is not counted against any agent limit.
- The Supervisor gate is an advisory pre-check; the router's atomic reservation is
  the authority.
- The tests use the deterministic mock provider and a SQLite file. They do not
  measure any real provider's prices or counts.
