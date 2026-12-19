# Architecture Audit, Integration & Consolidation Report

**Date:** 2026-12-19  
**Source Archive:** `agent-core--main.zip` (`shervinadams161-alt/agent-core-`)  
**Git Environment:** No `.git` metadata or GitHub credentials were present in the archive. A local git repository was initialized on `main` (baseline commit `1be8b59`) and changes were committed on branch `audit/architecture-consolidation`. No GitHub remote or PR exists from this environment.

## 1. Repository Architecture Map

`agent_core` contains **161 Python files / 64,581 lines** organized into layered, dependency-injected modules wired in the composition root (`agent_core/bootstrap.py`):

| Layer / Package | Files | Lines | Canonical Responsibility |
| --- | ---: | ---: | --- |
| `bootstrap.py`, `config.py`, `models.py`, `errors.py`, `clock.py`, `ids.py` | 8 | 2,400 | Composition root (`build_container`, `Container`), config, domain models, typed errors, clock & IDs |
| `api/` | 8 | 5,892 | Stdlib `ThreadingHTTPServer`, router, 114 route registrations, OpenAPI 3.1 schema, pagination, CLI |
| `agents/` | 4 | 945 | `AgentService`, `AgentLifecycleService`, lifecycle event helpers |
| `sessions/` | 3 | 399 | `SessionService` (expiry, TTL), `ConversationService` (transcripts) |
| `tasks/` | 8 | 3,430 | `TaskService`, `TaskQueue`, `ApprovalService`, `ProposalService`, `StepService`, plans & gates |
| `runtime/` | 6 | 2,860 | `SequentialRuntime`, `ModelTaskRunner`, `TaskWorker`, timeout & idempotency support |
| `lifecycle/` | 2 | 181 | Finite-state transition tables for agents, sessions, and tasks |
| `events/` | 3 | 411 | `EventBus`, `Event`, `EventType` contracts (persist + fan-out) |
| `permissions/` | 4 | 667 | `AuthorizationPolicy`, `TokenAuthority` (HMAC-SHA256 scoped tokens), default-deny policy |
| `persistence/` | 5 | 3,290 | `SqliteDatabase`, `apply_migrations` (v1–v23), `SqliteUnitOfWork`, `SqliteMemoryStore` |
| `memory/` | 7 | 1,822 | `MemoryService`, `MemoryStore`, `HybridMemoryRetriever`, `MemoryConsolidator`, embeddings |
| `knowledge/` | 10 | 2,115 | `KnowledgeService`, `SqliteKnowledgeIndex`, `HybridKnowledgeRetriever`, `ResearchOrchestrator` |
| `context/` | 4 | 448 | `ModelContextBuilder`, `ContextBudget`, `TruncationStrategy`, `SecretRedactor` |
| `providers/` | 11 | 6,293 | `ProviderRegistry`, `ModelRouter`, `MockProvider`, `AnthropicProvider`, `GeminiProvider`, `BudgetLedger`, `CircuitBreaker` |
| `reasoning/` | 14 | 3,902 | `GoalManager`, `GoalRunner`, `PlanningEngine`, `ReasoningOrchestrationBridge`, `ThreadPoolPlanOrchestrator` |
| `planning/` | 16 | 9,028 | `PlanningService`, `PlanExecutor`, `DagPlanExecutor`, `DagReviewCoordinator`, `MissionPlanBridge` |
| `multi_agent/` | 22 | 13,634 | `SupervisorAgent`, `MissionService`, `MissionScheduler`, `MissionRequestStore`, `SharedMemoryHub`, `ArtifactStore`, `AgentMessageBus`, approval gates & recovery |
| `workflow/` | 3 | 1,706 | `WorkflowEngine`, `SqliteWorkflowStore`, checkpointed execution specs |
| `distributed/` | 3 | 890 | `SqlTransport`, `DistributedMissionDispatch` (fencing, leases, local SQLite transport) |
| `tools/` | 9 | 1,588 | `ToolRegistry`, `ToolGovernanceService`, `ExtensionHost`, `SqliteToolIdempotencyStore`, `ToolHealthMonitor` |
| `observability/` | 11 | 2,285 | `JsonLogger`, `MetricsRegistry`, `PersistedStatistics`, `Diagnostics`, `SystemEvaluator`, `Tracer`, rate limiting, redaction |

### Structural Notes
- **Only package-level direct cycle:** `agents <-> tasks` (`agents/lifecycle.py` imports `tasks.service.TaskService`; `tasks/service.py` imports `agents.events.emit_agent_status_changed`). Kept as-is to avoid unnecessary churn across stable event/lifecycle contracts.
- **Unreferenced `Container` fields in `agent_core/api/` (library/internal):** `uow`, `extensions`, `memory_store`, `proposals`, `model_context_builder`, `model_runner`, `goal_runner`, `plan_orchestrator`, `hybrid_memory`, `memory_consolidator`, `knowledge_index`, `knowledge_retriever`, `knowledge_research`, `capability_registry`, `mission_requests`, `mission_store`, `plan_store`, `plan_executor`, `circuit_breaker`, `provider_performance`, `tool_idempotency`, `tool_health`.
- **Nested archive:** `agent-core-hardened-v2.zip` (699 KB, 229 files) sits in the repo root; preserved untouched as baseline history.
- **TODO/FIXME/HACK/NotImplementedError:** None found across `agent_core/`.

## 2. Subsystem Integration Table (Before vs. After)

| Subsystem | Before | After | Key Change |
| --- | --- | --- | --- |
| Reasoning & Orchestration Bridge | Offline-integrated / Partial (duplicate `TASK_CREATED` event; post-hoc timeout; static `attempts=1`) | Offline-integrated (local) | Deduplicated event emission; enforced active thread-joined timeout; tracked retry attempt count |
| Memory Consolidation | Partial (snapshot appended before `delete()`, silent `except Exception: pass`) | Offline-integrated (local) | Snapshot only appended after successful delete; structured warning logs on delete/rollback errors |
| Planning Service Cancellation | Offline-integrated (silent `except Exception: pass` on linked task cancel) | Offline-integrated (local) | Structured `planning.cancel_task_error` warning log preserved resilience |
| Provider HTTP Streaming | Offline-integrated (`_ErrorStream.__exit__` did not close `HTTPError.fp`) | Offline-integrated (local) | `_ErrorStream.__exit__` now delegates to `self.close()` |
| Persistence & Migrations | Offline-integrated (v1–v23 SQLite) | Offline-integrated (v1–v23 SQLite) | Schema compatibility preserved at v23 (no unnecessary churn) |
| API, Auth, Approvals, Governance | Offline-integrated (114 route definitions, 121 scope entries) | Offline-integrated (local) | Audited; in-memory token revocation & tool enable persistence remain documented limitations |
| Multi-Agent, Missions, Scheduler | Offline-integrated (local) | Offline-integrated (local) | Verified via existing unit & process integration suites |
| Workflow Engine & Knowledge | Offline-integrated (local) | Offline-integrated (local) | Verified offline |
| Distributed Transport | Library-only / Partial (SQLite transport) | Library-only / Partial | Unchanged; requires HTTP node surface / remote broker for multi-host |

## 3. Discovered Defects & Fixes

1. **Duplicate `EventType.TASK_CREATED` emission (`agent_core/reasoning/bridge.py`)**  
   `ReasoningOrchestrationBridge.materialize_task()` emitted `TASK_CREATED` even though `TaskService.create()` already emits it atomically inside the database transaction. Removed the redundant emit.
2. **Non-enforced timeout & stale retry counter (`agent_core/reasoning/bridge.py`)**  
   `ThreadPoolPlanOrchestrator.submit()` checked elapsed time only *after* `fn()` returned (allowing hung callables to block indefinitely) and never updated `TaskHandle.attempts` on retries. Implemented daemon-thread execution joined with `effective_timeout` and updated `handle.attempts` per attempt.
3. **Phantom rollback snapshots on failed delete & silent swallowing (`agent_core/memory/hybrid.py`)**  
   `MemoryConsolidator.consolidate()` appended rollback snapshots *before* `self._service.delete()` succeeded, so a failed delete polluted `_audit_log` and could duplicate live records on rollback. Moved snapshot append after successful delete and added `logger.warning(...)` for both delete and rollback failures.
4. **Silent exception swallowing on plan cancellation (`agent_core/planning/service.py`)**  
   `PlanningService.cancel()` caught `Exception` and passed silently when cancelling a linked task failed. Replaced with `self._log.warning("planning.cancel_task_error", ...)`.
5. **Resource leak in HTTP error stream context manager (`agent_core/providers/http.py`)**  
   `_ErrorStream.__exit__()` returned `None` instead of calling `self.close()`, leaking `HTTPError.fp` when exited via `with`. Updated to call `self.close()`.

## 4. Duplicated or Consolidated Items

- **Event emission:** Consolidated `TASK_CREATED` emission solely in `TaskService.create()` (removed duplicate emit in `ReasoningOrchestrationBridge.materialize_task()`).
- **Duplicate enum retained for compatibility:** `agent_core/reasoning/bridge.py::TaskStatus` mirrors `agent_core/models.py::TaskStatus` (aliased as `CanonicalTaskStatus`). Kept intact to preserve backward compatibility with existing callers/tests.

## 5. End-to-End Lifecycle Integration Map

`User Request -> api/server.py (Auth, Rate Limit, Request ID) -> api/routes.py -> SupervisorAgent / PlanningService / ReasoningOrchestrationBridge -> Goal / Plan Validation -> MissionService & MissionPlanBridge -> ApprovalGate & ToolGovernance -> MissionScheduler / DistributedMissionDispatch -> TaskService & SequentialRuntime / ModelTaskRunner -> ToolRegistry / IdempotencyStore -> MemoryService / SharedMemoryHub / ArtifactStore / KnowledgeService -> PersistedStatistics & EventBus -> SystemEvaluator / Diagnostics -> HTTP JSON Response`

## 6. Verification Evidence

Environment tools available: `python3` (3.11.2), `git`.  
Tools **not installed** in this offline sandbox: `pytest`, `ruff`, `mypy`.

| Command | Result | Notes |
| --- | --- | --- |
| `python3 scripts/run_pytest_compat.py` (baseline) | `PASSED=2752 FAILED=0 SKIPPED=1` | Baseline snapshot (`main`, `1be8b59`) |
| `python3 scripts/run_pytest_compat.py` (post-fix) | `PASSED=2757 FAILED=0 SKIPPED=1` | Includes `tests/unit/test_audit_consolidation_fixes.py` (5 new regression tests) |

## 7. Remaining Limitations

- **Schema-bound process-local state:** `TokenAuthority` revocation (`_revoked_jtis`) and `ToolRegistry` enable/disable state remain in-memory to avoid breaking v23 schema assertions. Persisting both requires a future v24 migration + `POST /v1/tokens/revoke` endpoint.
- **Live providers:** Anthropic and Gemini live API calls were not run (offline environment, no credentials).
- **Multi-host distributed transport:** `distributed/` provides a local SQLite transport adapter with fencing; no HTTP node API, remote broker, or multi-host test exists.
- **Production deployment:** No OS-level tool sandbox, application-level DB encryption, external telemetry collector, or HA/backup automation is included.
- **Package cycle:** `agents <-> tasks` remains a benign type/event import cycle.
