# Known limitations

- No reasoning/decomposition core, supervisor, typed collaboration bus, authenticated API, shared lifecycle or end-to-end authorization propagation; per-agent isolation is not implemented.
- Host-owned identity strings and trusted Python adapters are not a security boundary by themselves. Scope-bound wrappers are opt-in. No adversarial isolation between untrusted agents inside the process.
- Single-host SQLite workflow coordinator; separate stores have no cross-store transaction, global snapshot, distributed coordination or exactly-once external effects. Recovery needs idempotency and operator reconciliation.
- Deadlines and cancellation are cooperative. Model policy timeouts are separate from workflow deadlines; an uncooperative provider or runtime can outlive the caller and exhaust resources. Reference rate, budget, audit, approval and idempotency state is not all crash-durable.
- Tool subprocess adapter is not a sandbox. Test doubles asserting isolation are not evidence of isolation.
- No real provider connectivity, real prices, live web research, factual verification or production evaluation has been established. Evidence and source text are untrusted.
- Telemetry may drop data, is not a security audit, requires manual retention scheduling, uses unsalted scope pseudonyms and cannot guarantee secure deletion.
- Static cross-package cycle checks do not detect dynamic or internal module cycles. Tests do not establish production scale, adversarial security, process isolation, multi-host recovery or full-stack readiness.
