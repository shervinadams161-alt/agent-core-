# Integration Status

All core subsystems of `agent-core` are integrated in the unified canonical architecture (`agent_core/bootstrap.py`):

| Subsystem | Canonical Implementation | Integration Status | Notes |
| --- | --- | --- | --- |
| Authorization & Ownership | `AuthorizationPolicy`, `TokenAuthority`, `enforce_agent_ownership` | Hardened | Strict per-route scopes, token revocation, cross-agent isolation |
| Workflow Engine | `WorkflowEngine`, `SqliteWorkflowStore`, `WorkflowStepContext` | Hardened | Honest timeout/uncertainty, cooperative cancel, crash recovery |
| Provider Runtime | `ModelRouter`, `PricingCatalog`, `BudgetLedger` | Hardened | Token/cached/cost accounting, `None` vs `$0.0`, request dedup |
| Reasoning Bridge | `ReasoningOrchestrationBridge` | Hardened | Strict `ToolSpec.input_schema` validation, no echo fallback |
| Hybrid Memory | `HybridMemoryRetriever`, `MemoryConsolidator` | Hardened | Lexical fallback, embedding mode tracking, consolidation rollback |
| Observability & Eval | `SystemEvaluator.evaluate_execution`, `GET /v1/evaluation/report` | Hardened | Separates `operational_health_score` from `quality_score` |
