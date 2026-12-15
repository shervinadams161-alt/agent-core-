# Integration strategy

The active session can work only on `arena/9a0b2d66-agent-core`; F at `ceddf1a…` is architectural authority but not an ancestor or import of this branch. No branch creation, merge, main changes, force-push or replacement of F is permitted in this cycle. This is a staged target; no adapter exists yet.

1. Inventory and protect all tracked and uncommitted work; pin source SHAs. Resolve packaging, F/R `agent_core` collision and F/S docs casing with an explicit reviewed file-level plan. Never silently overwrite existing code or data.
2. Preserve F public API, SQLite migrations, lifecycle, tasks, provider runtime, per-agent permission and exact-argument single-use approvals. Establish reproducible F and S test baselines and import/install regression.
3. Add identity, policy, task/workflow, memory, model and event ports incrementally, always delegating side effects through F authority; reject unsupported semantics rather than creating parallel privileged paths. Cross-process isolation and an authenticated tenant model are prerequisites, not assumed properties.
4. For actual records: obtain authorization, inventory F SQLite, R JSON and S stores; backup and test restoration; dry-run owner/scope/ID/expiry/version/provenance mapping; migrate idempotently with verification and reconciliation; never delete source without a separately approved retention decision. A cross-store transaction is not available.
5. Test existing suites plus adversarial impersonation, revoked grants, approval binding/replay, cross-owner/session access, workflow cancellation/retry/crash, provider behavior, source injection, trace correlation, performance and install compatibility. Use offline deterministic mocks; live provider tests require explicit authorization and remain unverified.

[Safe integration plan](SAFE_INTEGRATION_PLAN.md) contains detailed gates. This cycle's numerical fix is local to S and deliberately does not claim canonical integration.
