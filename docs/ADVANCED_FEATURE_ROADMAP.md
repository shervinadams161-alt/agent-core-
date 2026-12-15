# Advanced feature roadmap

Priorities are gates, not completion claims. All proposed integrations are **PLANNED** unless specified otherwise.

1. Preserve F foundation and existing S source/test history; resolve Python support, namespace and case-only path conflicts; demonstrate install/API regression. The checkout is fixed to S and F is not its ancestor.
2. Specify authenticated tenant/project/agent/session context, delegation and memory ownership; preserve F grant and exact-argument single-use approval; add hostile-boundary tests and safe isolated runtime.
3. Define F task ↔ S workflow state, idempotency, timeout/cancellation and durable reconciliation; do not promise exactly-once. Test crash/partial failure and resource exhaustion.
4. Port R's structured goal graph/validation/evaluation through F contracts with bounded replanning and persisted checkpoints. Its text splitting is not general reasoning; validate every proposed plan. Add typed, authenticated and bounded delegation/messaging only after identity is ready.
5. Introduce no-loss, reversible memory/knowledge integration; test tenant/session/shared scopes, provenance, retention, injection resistance, migrations and backup restoration. Measure retrieval quality and performance.
6. Unify provider capabilities, explicit fallback, optional verified pricing, durable budgets and context; retain F proposal gate and provider-specific adapters. Use deterministic mocks and mark live tests separately.
7. Correlate lifecycle events, provider/task/workflow spans, audit and privacy controls; verify cross-thread/restart propagation and dropped-record behavior.
8. Explore task verification, calibrated uncertainty, offline strategy evaluation, event-driven work and multi-host coordination only after the security, durability and measurement foundations exist. No unvalidated self-modification.

**Current narrow S work (implemented and tested):** fixed a reproduced floating-point cosine correctness defect, added unit and host-composed workflow integration regression tests, and documented limits. It is not cross-branch foundation consolidation or a substitute for the above gates.
