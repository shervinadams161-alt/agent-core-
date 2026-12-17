# Remaining Limitations & Honest Scope

1. **GitHub Branch / Push**: Work was performed on extracted branch archives in an offline sandbox without outbound internet or `git push` access; changes are packaged for review and push to a new branch (never `main`).
2. **Live Provider Verification**: `AnthropicProvider` and `GeminiProvider` live API calls were **NOT EXECUTED** (`SKIPPED` in offline CI) because outbound network and real API credentials are unavailable in this environment.
3. **Process/Container Sandboxing**: Tool and extension execution runs in-process with `ToolIdempotencyStore` and `ToolHealthMonitor`, not inside OS-level containers/seccomp/cgroups.
4. **Distributed Multi-Node Workers**: `WorkflowEngine` and `TaskWorker` use bounded local concurrency (`ThreadPoolExecutor` + SQLite), not a multi-node distributed broker.
5. **Encryption at Rest**: SQLite persistence relies on OS filesystem protections rather than application-level database encryption.
6. **Multi-agent: not implemented** (see [`MULTI_AGENT_ARCHITECTURE.md`](MULTI_AGENT_ARCHITECTURE.md)):
   - independent reviewer agents and model-assisted quality judgement;
   - model-assisted agent selection and per-step model routing;
   - automatic conflict resolution between workers (`compare_evidence` reports conflicts and the Supervisor escalates them after a bounded research round; nothing resolves them automatically, and the disputing specialist is not re-run);
   - evidence and consensus decisions over HTTP and in planning runs (the Supervisor decides only when `coordinate` receives a `DecisionPolicy`; the HTTP route and the DAG executor do not pass one; see [`MULTI_AGENT_DECISIONS.md`](MULTI_AGENT_DECISIONS.md));
   - token and cost budgets enforced at the supervisor (planning runs have `PlanBudget`; the supervisor budget counts dispatches and attempts only);
   - peer-to-peer messaging beyond the request and reply pattern (clarification and handoff are worker-signalled, not peer chat);
   - automatic attachment of artifacts or shared-memory entries to worker payloads.
7. **Multi-agent: implemented, but limited to the library API unless stated**:
   - durable missions with checkpoints and resume, supervisor budgets, approval gates, clarification and handoff, shared memory, artifacts, consensus, and metrics are implemented and tested;
   - over HTTP, coordinations are durable, budgeted, and metered, and step fields are validated strictly. Gates, resume, clarification answers, handoff, shared memory, and artifacts are **not** exposed over HTTP;
   - a worker that raises a clarification or handoff signal must do so before any external side effect. The supervisor cannot verify this;
   - the resume path is tested with explicitly constructed crash states. No test kills a real worker process mid-step;
   - missions and checkpoints are removed only by an explicit `MissionStore.prune` call. Nothing schedules it, so growth continues until an operator or job calls it. Pruning is limited to terminal missions and does not preserve an audit trail beyond metrics;
   - `MemoryService` enforces namespace membership for namespaced `SHARED` records on `get` and `search`, but only when the gate is injected. A `SHARED` record with no namespace binding is readable by any agent;
   - approval gates consume an approval at the commit point, just before the worker runs. A failure before the worker starts restores it. A worker that started and then failed leaves it consumed, and a release refused after expiry also leaves it consumed. The expiry branch of the release has no direct test.
8. **Multi-agent: limits of the guarantees**: a worker thread cannot be killed, so an expired step may complete in the background (reported as unknown outcome); the bus is default-deny in bootstrap, but `history()` is not filtered by reader, so any caller can read every message; a bare bus built outside bootstrap is default-permissive unless `default_deny=True`; the in-process capacity model covers one process only; the artifact store is local-filesystem only and is not shared across nodes.
