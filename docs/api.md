# API overview

These are Python APIs; there is no authenticated HTTP or RPC service. Details, schemas, contracts and failure states are in the subsystem documentation:

- [Memory](memory-architecture.md): `SQLiteMemoryStore`, `HybridRetriever`, owner-scoped operations.
- [Tools](tool-ecosystem.md): `ToolRegistry`, `PolicyGovernance`, `ToolEngine`, runtime, approval and audit interfaces.
- [Workflows](workflows.md): `Workflow`, `Step`, `WorkflowEngine`, task and persistence interfaces.
- [Knowledge](knowledge.md): scoped index, retriever, research and RAG APIs.
- [Models](model-routing.md): registry, capabilities, budgets, router and provider contracts.
- [Observability](observability.md): scope, tracer, stores, wrappers and evaluation.

Identity strings and policy decisions are provided by the host. Existing APIs are unchanged by the Phase 13 audit; a shared authorization context and agent-to-agent message API do not exist.
