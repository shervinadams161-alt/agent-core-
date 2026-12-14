# Architecture and trust boundaries

Agent Core is a collection of local Python packages, not a complete autonomous agent platform. The baseline commit had only a README; there is no prior reasoning core or collaboration system to integrate. The host composes the following components:

- `agent_memory`: owner-keyed SQLite memory and retrieval.
- `agent_tools`: versioned contracts, host governance, approval hooks and runtime adapters.
- `agent_workflow`: typed, validated workflow definitions, local scheduling, checkpointing and host task adapters.
- `agent_knowledge`: owner/project-scoped ingestion, retrieval, evidence and citation checking.
- `agent_models`: capability-aware routing and budgets; a knowledge answer adapter is optional.
- `agent_observability`: opt-in scope-bound wrappers, traces and deterministic evaluations.

The host authenticates identities, binds authorization to each owner/project/principal, configures each adapter and controls storage. No service authenticates callers for these packages. Identically spelled owner strings across packages are a host convention, not a shared identity or delegated authorization protocol. Workflow task adapters are trusted code; `agent:` targets are routing labels, not proof of an agent supervisor. Separate per-agent isolation, objective decomposition, typed peer messaging, and an authenticated API are absent. Knowledge and model outputs are untrusted data, not policy. The workflow engine cannot itself sandbox Python adapters.

`python scripts/audit_imports.py` reports statically declared cross-package imports and cycles. The package graph is acyclic under this limited analysis; this does not establish module-level cycle absence, catch dynamic imports, or prove clean architecture. See [audit](docs/PHASE13_ARCHITECTURE_AUDIT.md) for coupling and missing boundaries.

## Persistence and reliability

Memory, knowledge, workflow, model performance and telemetry use distinct SQLite stores and transactions; there is no cross-store transaction or global snapshot. Workflow checkpoints are local and coordinated on one host. Side effects require idempotency and explicit reconciliation; interrupted uncertain work blocks rather than silently retries unless explicitly marked safe. Cancellation and timeout are cooperative; a thread or external side effect may continue after its caller returns. Model policy deadlines and workflow deadlines are not automatically unified. See [system integration](docs/system-integration.md), [security](docs/security.md), and [limitations](docs/known-limitations.md).
