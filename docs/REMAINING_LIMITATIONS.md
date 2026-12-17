# Remaining Limitations & Honest Scope

1. **GitHub Branch / Push**: Work was performed on extracted branch archives in an offline sandbox without outbound internet or `git push` access; changes are packaged for review and push to a new branch (never `main`).
2. **Live Provider Verification**: `AnthropicProvider` and `GeminiProvider` live API calls were **NOT EXECUTED** (`SKIPPED` in offline CI) because outbound network and real API credentials are unavailable in this environment.
3. **Process/Container Sandboxing**: Tool and extension execution runs in-process with `ToolIdempotencyStore` and `ToolHealthMonitor`, not inside OS-level containers/seccomp/cgroups.
4. **Distributed Multi-Node Workers**: `WorkflowEngine` and `TaskWorker` use bounded local concurrency (`ThreadPoolExecutor` + SQLite), not a multi-node distributed broker.
5. **Encryption at Rest**: SQLite persistence relies on OS filesystem protections rather than application-level database encryption.
6. **Multi-agent: not implemented** (see [`MULTI_AGENT_ARCHITECTURE.md`](MULTI_AGENT_ARCHITECTURE.md)):
   - independent reviewer agents and model-assisted quality judgement;
   - model-assisted agent selection and per-step model routing;
   - conflict resolution between specialists, evidence comparison, and consensus;
   - token and cost budgets enforced at the supervisor (planning runs have `PlanBudget`);
   - persistent coordination state: runs and delegation records are in memory (`recent_reports()` is bounded, and events are persisted through the EventBus);
   - checkpoint-and-resume of an in-flight coordination run (planning-level step runs are persisted);
   - peer-to-peer clarification and handoff round-trips (message types exist, no flow);
   - a memory and artifact-reference store for delegated context;
   - metrics counters and histograms for delegation success, latency, and saturation;
   - approval gates inside a coordination run (approvals apply to the canonical tasks they create).
7. **Multi-agent: limits of the guarantees**: a worker thread cannot be killed, so an expired step may complete in the background (reported as unknown outcome); the bus is default-permissive unless `default_deny=True`, which the container does not set; the in-process capacity model covers one process only.
