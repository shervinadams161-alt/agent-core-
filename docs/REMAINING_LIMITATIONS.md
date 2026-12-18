# Remaining Limitations & Honest Scope

1. **Branch / delivery scope**: Mission 2 is delivered on `arena/6b47cc6e-agent-core` against fetched `main` `8f562777e666932b0fa767eb1294b0f31734aebd`. The pre-existing dirty Mission 2 checkout was preserved. Live PR state and head SHA are authoritative; no merge is claimed by this document.
2. **Live Provider Verification**: `AnthropicProvider` and `GeminiProvider` live API calls were **NOT EXECUTED** (`SKIPPED` in offline CI) because outbound network and real API credentials are unavailable in this environment.
3. **Process/Container Sandboxing**: Tool and extension execution runs in-process with `ToolIdempotencyStore` and `ToolHealthMonitor`, not inside OS-level containers/seccomp/cgroups.
4. **Distributed Multi-Node Workers**: `WorkflowEngine` and `TaskWorker` use bounded local concurrency (`ThreadPoolExecutor` + SQLite), not a multi-node distributed broker.
   - Mission steps can be delivered to bound worker nodes on one host through the durable transport (`docs/DISTRIBUTED_TRANSPORT.md`). Not built: HTTP node endpoints, a remote artifact store, a production broker or shared database, and multi-host tests.
5. **Encryption at Rest**: SQLite persistence relies on OS filesystem protections rather than application-level database encryption.
6. **Multi-agent: remaining limitations** (see [`MULTI_AGENT_ARCHITECTURE.md`](MULTI_AGENT_ARCHITECTURE.md)):
   - model-assisted quality judgement in review (review kinds are labels; reviewer agents judge, and the engine does not use a model for that judgement);
   - dynamic agent creation and a distributed reviewer pool (reviewers are selected from the local registry by capability);
   - conflict resolution beyond bounded review rounds (`max_resolution_rounds`, at most 3): a claim still disputed after them is escalated, not resolved; see [`MULTI_AGENT_DECISIONS.md`](MULTI_AGENT_DECISIONS.md);
   - model-assisted agent selection remains optional; per-step model routing is implemented only when a `ModelRouter` is configured and fails closed otherwise;
   - arbitrary custom worker executors do not report trustworthy token/cost usage to the generic supervisor budget. Canonical runtime model calls use `BudgetLedger`; DAG original and generated tasks use `PlanBudget`;
   - capability-only steps may share a worker. Distinct capabilities or explicit `agent_id` targets are required when independent specialist votes are intended;
   - persisted participant conversations support peer messages and handoffs, but there is no agent-to-agent push, streaming transcript, or cross-host conversation;
   - automatic attachment of artifacts or shared-memory entries to worker payloads is not a general feature.
7. **Multi-agent: implemented paths and their boundaries**:
   - durable missions with checkpoints and resume, supervisor budgets, approval gates, clarification and handoff, shared memory, artifacts, consensus, independent review, and metrics have library and integration coverage;
   - `POST /v1/supervisor/coordinate` supports decision/review policies, explicit `requires_approval` gating, and durable resume by repeating the same `coordination_id`. It does not expose separate operator controls to answer or hand off a coordination-runtime step; external-worker clarification/handoff uses the durable mission routes, and canonical tool decisions use `/v1/approvals*`;
   - review-enabled DAG plans enter `MissionService.run` through `DagReviewCoordinator`; original DAG tasks are checkpointed and preloaded, while generated review/revision/research work uses the canonical runtime and scheduler;
   - a worker that raises a clarification or handoff signal must do so before any external side effect. The supervisor cannot verify this;
   - durable resume has both constructed crash-state tests and process coverage on the all-delegated mission path. The DAG-review restart test rebuilds a container on the same database; it is not a SIGKILL test of that specific adapter;
   - missions and checkpoints are pruned only when terminal. The CLI scheduler is enabled by default and prunes every 30 ticks when retention is configured (30 days by default); library-only configurations can disable retention, and there is no HTTP prune route. **Disposition:** Mission 2 preserves this pre-existing configurable default for backward compatibility rather than introducing a new retention policy; deployment must explicitly review or override it if undesired. Pruning does not preserve an audit trail beyond metrics;
   - `MemoryService` enforces namespace membership for namespaced `SHARED` records on `get` and `search`, but only when the gate is injected. A `SHARED` record with no namespace binding is readable by any agent;
   - approval gates consume an approval at the invocation/dispatch commit point. An in-process pre-worker failure can release it with the original one-time token; a durable assignment keeps the consumed approval as its authorization and clears that token. Attempt termination retires any remaining release token in memory and SQLite. A worker that started and then failed leaves it consumed, and a release refused after expiry also leaves it consumed. Expiry and atomic-release races have direct tests.
8. **Multi-agent: limits of the guarantees**: a worker thread cannot be killed, so an expired step may complete in the background (reported as unknown outcome); the bus is default-deny in bootstrap, but the internal, unfiltered `history()` view must not be exposed without caller authorization (use `history_for` for agent-scoped reads; no HTTP route calls the raw view); a bare bus built outside bootstrap is default-permissive unless `default_deny=True`; the in-process capacity model covers one process only; the artifact store is local-filesystem only and is not shared across nodes.

## Mission-backed plan limitations (Mission 1)

Scope: the all-delegated `execution_mode = "mission"` bridge. Review-enabled DAG plans use the
separate adapter and the boundaries in [`LIMITATIONS.md`](LIMITATIONS.md#review-enabled-dag-plans).
Full detail is in [`LIMITATIONS.md`](LIMITATIONS.md#mission-backed-plan-limitations-mission-1).

1. **Opt-in, all-delegated.** Mixed plans are refused. Use `dag` for mixed plans.
2. **No replan or revise of a mission plan** while it is executing. Dynamic replanning
   refuses mission plans.
3. **Plan token and cost budgets are not enforced** on the mission path. Only the time
   limit maps to the mission deadline.
4. **At-least-once dispatch.** Exactly-once external effects need a worker-side
   idempotency key that the external system enforces. The platform does not provide one.
5. **Approval expiry is covered on the mission path**, including approved-row expiry before dispatch and expired consumed-approval release refusal; it is not a background expiry scheduler.
6. **DAG review restart boundary.** The DAG-review test rebuilds a container on the same SQLite
   database and covers explicit/scheduler resume; it does not claim a SIGKILL test of that
   adapter. Original-step exactly-once external effects still depend on canonical task
   identity and worker idempotency.
7. **Intermittent decision/DAG test failure, not root-caused.** An earlier full-suite run and
   an import-order probe failed intermittently (including duplicate specialist ids, missing
   reviewers, and `decision_not_accepted/no_quorum`). Repeated focused runs and fresh-container
   probes have not reproduced it; shared selector/capacity state remains only a hypothesis.

## Reasoning and planning limitations (PR #7)

**Reviewed:** 2026-12-17. This file describes current technical gaps, not a roadmap promise. The reasoning upgrade reuses the existing planning/runtime systems; it does not claim general autonomy.

1. **No per-tool autonomous model feedback loop.** A normal `ModelTaskRunner` task makes one model call, then persists any tool proposals behind the normal permission/approval gates. Tool results are not sent back to the model in that same task. The reasoning `GoalRunner` supports bounded plan → execute → evaluate → revise, and a model-backed planner can receive structured prior outcomes on a later revision, but this is not a durable multi-turn conversational tool loop.
2. **Coarse intent assessment only.** `GoalSpec.assessment` uses lexical rules for intent, approximate complexity, likely tool need, and delegation language. It can miss context, negation, nuance, missing requirements, and implicit constraints. It is advisory only and does not route tasks, select agents, or authorize tools.
3. **No calibrated confidence.** `ConfidenceTracker`, `DecisionEngine`, and `SelfEvaluator` return heuristic completion ratios, criterion coverage, or option-ranking margins. There is no labeled calibration corpus, reliability diagram, or held-out calibration test. These values are not correctness probabilities.
4. **Model candidate comparison is heuristic.** `ModelBackedPlanningStrategy` requests up to three schema-constrained candidates. The deterministic selector ranks feasible plans by estimated critical-path duration, task count, resource demand, then task priority. It does not establish semantic quality or prove that an alternate is better. Estimates are supplied or implied by the candidate, and require appropriate context to be useful.
5. **Goal hierarchy is not autonomously discovered.** `HierarchicalGoalPlanner` creates bounded children from caller-supplied subgoal specs. Model-based dynamic subgoal discovery, cross-agent consensus, conflict adjudication, and automatic specialist selection are not implemented as a general service.
6. **Deterministic text evaluation is limited.** `SelfEvaluator` checks explicit string criteria; it does not assess factual correctness, evidence quality, or semantic completeness. The persisted planning evaluator can enforce structured step/output acceptance criteria, but cannot prove that a tool's well-typed output is true.
7. **Live provider schema behavior is not guaranteed by offline tests.** Anthropic and Gemini adapters implement structured response formats and offline tests cover request construction and response parsing. Provider-specific schema support can vary by model/version; live requests were not part of the offline verification. Malformed responses still fail into an explicitly identified configured/deterministic fallback where applicable.
8. **Research access was constrained.** Google Search and direct access to provider/paper websites were unavailable in the sandbox. The research synthesis records primary project GitHub sources and revisions, and notes when a paper is cited but not fetched.
9. **No quality benchmark suite for reasoning.** Tests cover deterministic contracts, execution integration, persistence/recovery, and provider mocks. There is no representative labeled workload measuring completion accuracy, tool-selection quality, unnecessary calls, token/cost/latency tradeoffs, or calibration across model versions.
10. **Runtime deployment limitations remain.** Tool and extension execution runs in-process; worker concurrency uses one process and SQLite rather than distributed leases/brokers. Persistence is not encrypted at the application layer. See [`LIMITATIONS.md`](LIMITATIONS.md) for detail.

## Verification boundary

The local full test suite, lint, formatting, and type check are offline checks. Optional real-provider tests require explicit credentials and opt-in flags; they must remain reported as skipped unless executed. Remote GitHub CI results belong to the pull request check run and may change as commits are added; do not infer CI status from a previous commit's checks.
