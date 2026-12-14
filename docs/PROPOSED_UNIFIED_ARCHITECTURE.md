# Proposed unified architecture (not implemented)

## Authority and boundaries

Keep the F foundation as the authoritative control plane: its API, agent/session/task service, lifecycle, tool permissions, argument-bound per-invocation approvals, event history and SQLite schema must remain operational and backward compatible. Extend it in place through small typed ports instead of installing a second competing `agent_core`. Work on the currently designated S branch only, after explicit approval. Do not treat F's existing shared bearer/operator keys as tenant IAM; a separately authenticated principal and tenant/project authorization layer is needed before multi-tenant use.

```text
Authenticated client / operator
    -> F API -> trusted request context (principal, tenant/project, agent, session, task)
    -> F agent lifecycle + task service / durable scheduler
    -> [proposed goal planner port] -> validated plan, never direct side effects
    -> [proposed workflow bridge] -> S workflow coordinator (if adopted)
       -> [proposed delegation port] -> F agent/task service, bounded typed messages
       -> [proposed invocation port] -> F grants + exact-argument approval gate
                                      -> approved isolated S-compatible tool runtime
       -> [proposed memory/knowledge ports] -> F MemoryActor authorization
                                           -> explicitly scoped layered/knowledge stores
       -> [proposed model port] -> one selected router authority -> provider adapter
                               -> proposal -> F permission/approval gate
    -> versioned lifecycle/security events and trace correlation across all boundaries
```

Square-bracketed ports are proposals, not existing APIs. A candidate port would receive immutable server-constructed execution context, deadline/cancellation handle and typed validated input; it must return explicit succeeded/failed/cancelled/unknown outcomes, stable idempotency and correlation identifiers. Serialization never turns claims from an agent, model or document into identity or authority. Fail closed on missing context, policy decision or unsupported conversion.

## Responsibility decisions to validate

- **Planning:** preserve R's goal/graph/strategy/evaluation algorithms and bounded replan where compatible, but refactor their R-specific imports and concrete `isinstance` dependencies to typed ports before connecting F. Planning emits untrusted-to-execution proposals, not grants. Persist or explicitly bound goal history before promising restart.
- **Scheduling:** F owns task and agent lifecycle; S's coordinator is a candidate for richer graph execution, with durable F↔workflow correlation, no duplicated task claims and documented ownership for each state. Alternative: compile the proven subset to F and reject unsupported features. Select after a design spike; do not assume either direction handles parallel/fanout/approval and crash semantics automatically.
- **Delegation/messaging:** use F identities, explicit authorization and per-agent constraints; learn from R bounded message records but do not expose R's caller-asserted inbox API as secure. Add typed/versioned payloads, recipient/sender binding and bounded backpressure; specify durability, ordering, expiry and privacy before selection.
- **Tools:** F remains authority for grants, per-invocation approvals, risk and enabled state. S registry/schema and adapter contracts can enrich execution only through that gate. Resolve version/fingerprint/schema semantics without downgrading risk; use isolated workers for untrusted execution. Denial, timeout and unknown result must be observable and reconciled.
- **Memory/knowledge:** retain F `MemoryService` and `MemoryActor` rules. S/R layered memory/retrieval and S knowledge may be backends or services only behind explicit tenant/project/agent/session mappings and F authorization, including operator-only shared writes. Preserve retention, provenance, versioning, legacy data and audit. Retrieved documents are untrusted, citations don't establish truth.
- **Models:** preserve F model-runtime proposal gate and real/mock provider adapters; consider S budgeting, ranking and evaluation via one agreed routing/budget interface. Choose one authoritative budget and retry policy; translate normalized messages, system text, tool calls, structured output, cancellation and streaming explicitly. No verified live providers in this audit.
- **Events/telemetry:** F lifecycle and persisted events remain authoritative for control-plane actions; adapt S traces/metrics behind one correlation contract and privacy/access policy, not a replacement for durable audit. Propagate trace/parent/task/run IDs across worker, provider and resume boundaries; document sampling, loss and retention.
- **Storage:** F database is authoritative for its existing domain. Decide workflow and knowledge store boundaries and consistency protocol; use transactional outbox or durable reconciliation where appropriate, without promising distributed transactions or exactly-once effects. Design backward-compatible migrations and backups before any write/cutover.

## Reconciliation invariants

1. No action without authenticated context, authorized F agent/session and current tool grant; approvals bind exact invocation and are single-use.
2. A delegated task has explicit initiator and recipient identities and may not gain broader permissions; memory/session/project access is checked server-side.
3. Plans, content and provider responses cannot override system policy. No executing arbitrary generated code in the core process.
4. Unknown external outcome is blocked for reconciliation, not marked safe to retry by guesswork. Resume and cancellation keep durable state consistent.
5. Cross-component spans and audit records minimize content, never include credentials, are access-controlled, and explicitly report loss; event/trace IDs do not act as authorization.
6. Existing F APIs, saved records, task states and approval semantics remain valid unless a reviewed migration explicitly covers them.

See [integration gap analysis](INTEGRATION_GAP_ANALYSIS.md) and [safe integration plan](SAFE_INTEGRATION_PLAN.md) for gates and unresolved design choices.
