# Remaining Limitations & Honest Scope

1. **GitHub Branch / Push**: Work was performed on extracted branch archives in an offline sandbox without outbound internet or `git push` access; changes are packaged for review and push to a new branch (never `main`).
2. **Live Provider Verification**: `AnthropicProvider` and `GeminiProvider` live API calls were **NOT EXECUTED** (`SKIPPED` in offline CI) because outbound network and real API credentials are unavailable in this environment.
3. **Process/Container Sandboxing**: Tool and extension execution runs in-process with `ToolIdempotencyStore` and `ToolHealthMonitor`, not inside OS-level containers/seccomp/cgroups.
4. **Distributed Multi-Node Workers**: `WorkflowEngine` and `TaskWorker` use bounded local concurrency (`ThreadPoolExecutor` + SQLite), not a multi-node distributed broker.
5. **Encryption at Rest**: SQLite persistence relies on OS filesystem protections rather than application-level database encryption.
