# Integration Status

**Mission 4 audit:** 2026-12-18 (UTC)
**Implementation baseline:** fetched `origin/main` at `8f562777e666932b0fa767eb1294b0f31734aebd`
**Candidate under review:** PR #12 on `arena/6b47cc6e-agent-core`; its exact head and checks are recorded in the [Mission 4 final report](MISSION4_FINAL_REPORT.md).

This document no longer makes a blanket “all subsystems are hardened” claim. Integration means that a canonical service is constructed, connected to a documented entry point, and covered by the applicable offline checks. It does **not** mean production readiness, live-provider verification, multi-host operation, or exactly-once external execution.

Status vocabulary:

- **Offline-integrated:** the canonical local path is wired and has applicable offline regression coverage.
- **Partial:** one or more required local paths remain library-only, partial, or unverified.
- **Library-only:** the implementation is callable from Python but has no complete public/deployment surface.
- **Not verified:** the required external or production evidence was not available; this is not a failure claim.

The numerical estimates in the final report use the audit checklist described there. They are engineering estimates, not test-coverage percentages.

| Subsystem | Canonical implementation and entry point | Offline integration status | Verified local boundary | Remaining boundary |
| --- | --- | --- | --- | --- |
| API, OpenAPI, and authorization | `agent_core/bootstrap.py`, `api/{routes,server,openapi}.py`, `permissions/` | Offline-integrated | 124 router/OpenAPI operations; 121 explicit non-public scope entries; operator/public checks | Token revocation is process-local; scoped-token and resource-ownership limits remain documented |
| Agents, sessions, tasks, and runtime | `AgentService`, `SessionService`, `TaskService`, `SequentialRuntime`, `TaskWorker` | Offline-integrated | Agent → session → task → tool → history vertical slice and restart recovery | Dedicated task workers are in-process; multi-process worker leases/heartbeats are not implemented |
| Persistence and migrations | `SqliteDatabase`, `apply_migrations`, repositories and stores | Offline-integrated | Fresh schema and migrations 1–23, upgrade, rollback/retry, and restart tests | SQLite/local filesystem only; no application-level encryption or production backup/HA claim |
| Memory, artifacts, and shared data | `MemoryService`, `HybridMemoryRetriever`, `SharedMemoryHub`, `ArtifactStore` | Partial | Scoped memory, namespace/artifact grants, and local persistence tests | Generic unbound `SHARED` records are readable by any agent; artifacts use a local filesystem; embeddings are deterministic hash features |
| Providers and budget | `ModelRouter`, provider adapters, `BudgetLedger`, `CircuitBreaker` | Partial | Offline mock/provider construction, routing, retries, pricing and budget tests | Live Anthropic/Gemini calls were not run; unknown pricing is advisory for cost by default |
| Reasoning and planning | `ReasoningOrchestrationBridge`, `GoalRunner`, `PlanningService`, DAG/mission adapters | Partial | Persisted plans, DAG review, mission bridge, gates and restart coverage | No general autonomous loop; mission-plan budget/replan limits and an unresolved historical intermittent decision/DAG failure remain |
| Multi-agent coordination and missions | `SupervisorAgent`, `MissionService`, `MissionScheduler`, `MissionRequestStore` | Offline-integrated for the canonical local path | Durable missions, HTTP worker reports, approvals, scheduler, recovery and restart process tests | No exactly-once external-side-effect guarantee; custom callbacks are outside the canonical approval boundary; attribution/SLO gaps remain |
| Knowledge ingestion and research | `KnowledgeService`, scoped SQLite index, retrieval and research stores | Offline-integrated | Scoped ingestion, search, evidence and research HTTP/library tests | Local parsers/research are heuristic; live web/provider research was not verified |
| Workflow engine | `WorkflowEngine`, `SqliteWorkflowStore`, canonical task integration | Offline-integrated for local execution | Checkpoints, cancellation, timeout uncertainty and restart recovery tests | Threads are cooperative, not process isolation; an external effect can precede a local crash record |
| Observability and evaluation | events, metrics, persisted statistics, diagnostics, `SystemEvaluator` | Partial | Metrics/Prometheus, diagnostics, audit and evaluation report tests | No external collector, production SLO burn-rate reporting, dashboard, or per-step trace export |
| Distributed mission transport | `distributed/transport.py`, `mission_dispatch.py`, optional bootstrap injection | Library-only / partial | Local SQLite transport, fencing, and independent-process tests | No HTTP node surface, production broker/shared DB adapter, remote artifact store, or multi-host verification |
| Tool governance and extensions | `ToolRegistry`, `ToolGovernanceService`, `ExtensionHost`, runtime idempotency/health | Offline-integrated for built-in/local tools | Permission/approval, schema validation, enable state and extension-admission tests | Execution is in-process; no OS sandbox or real external side-effect tool is supplied |

See [Remaining Limitations](REMAINING_LIMITATIONS.md) for the separated local-implementation, live-provider, multi-host/distributed, and production-deployment gaps, and [Architecture](ARCHITECTURE.md) for the canonical data flow.
