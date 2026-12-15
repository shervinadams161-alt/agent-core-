# Provider Runtime & Cost Accounting

The provider runtime (`agent_core/providers/router.py`, `agent_core/providers/intelligence.py`, `agent_core/providers/base.py`) separates routing intelligence from external provider credentials and enforces accurate offline-verifiable token and cost accounting.

## PricingCatalog & ModelUsage
- `ModelUsage` tracks `input_tokens`, `output_tokens`, `cached_input_tokens`, and optional `actual_cost_usd`.
- `PricingCatalog` maps model names (`ModelPricing(input_per_1k_usd, output_per_1k_usd, cached_input_per_1k_usd, pricing_version)`) to compute deterministic USD cost.
- Unknown model pricing returns `None` rather than silently defaulting to `$0.0` (and increments `unknown_cost_requests` in `BudgetSnapshot`). When `BudgetLimits.fail_on_unknown_pricing=True`, unknown pricing raises `BudgetExceededError`.

## BudgetLedger Enforcement & Reconciliation
- `ModelRouter.generate` reserves estimated tokens and estimated cost keyed by `request.request_id` before invoking the provider, commits actual usage (`UsageRecord`) on success, and releases reservations on provider failure.
- Duplicate `request_id` submissions are deduplicated so retries or replays never double-charge the ledger.
- **Verification Scope**: All provider routing, pricing, and budget tests run offline using deterministic stub/mock providers; no live external API calls are executed.
