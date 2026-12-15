# Unified architecture — target, not implemented

The canonical F foundation (`ceddf1a…`) must remain execution and security authority. This target expands [proposed architecture](PROPOSED_UNIFIED_ARCHITECTURE.md); nothing here implies F is present or S services are connected in the current branch.

```text
verified principal + tenant/project -> F API -> F agent/session/task services
   -> F lifecycle + governed orchestration -> typed plan/workflow bridge [planned]
      -> authorized agent delegation / bounded typed messages [planned]
      -> F tool grant + per-invocation approval -> isolated runtime [planned]
      -> F MemoryActor -> scoped layered/knowledge adapters [planned]
      -> F model runtime -> one provider router/budget authority [planned]
      -> F event audit + correlated scoped telemetry [planned]
```

All named bridges are **PLANNED**, not existing. Context is constructed at an authenticated server boundary; prompts, messages and documents cannot assert principal, tenant, actor or permission. Select one task owner, one authorization/approval gate, one routing/budget authority and an explicit state/event correlation contract. F's shared bearer alone is not multi-tenant authentication. On uncertain side effects, block and reconcile rather than blindly replay. Source material and model proposals remain untrusted. Do not run generated code or assume extension admission is a sandbox.

Layered memory may be adapted behind F `MemoryActor` only after ownership, session/shared/project mapping, provenance, persistence and migration are reviewed. Use scoped retrieval and mock providers until approved. Observability should propagate lifecycle context with minimized sensitive attributes; best-effort traces are not security audit. No new dependency is necessary for the local numerical retrieval fix planned in this cycle. The current branch remains a standalone package collection; target foundation integration is blocked pending source reconciliation, compatibility and security tests.
