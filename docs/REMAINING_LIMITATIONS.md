# Remaining Limitations & Honest Scope

**Mission 4 review date:** 2026-12-18 (UTC). This file describes the candidate under PR #12; it does
not claim that PR #12 has merged or that the repository is production-ready. Exact SHAs, check names,
and test counts are in [`MISSION4_FINAL_REPORT.md`](MISSION4_FINAL_REPORT.md).

## 1. Local implementation gaps

- **Bounded autonomy, not general agent autonomy.** A normal model task makes one model call and
  persists tool proposals; it does not feed tool results back into an autonomous multi-turn loop in
  that same task. Planning and replanning are bounded, and goal assessment, candidate comparison,
  confidence, and deterministic evaluation are heuristic rather than calibrated intelligence.
- **Mission-plan boundaries.** The all-delegated mission execution mode is opt-in and refuses mixed
  plans. It does not replan or revise an executing mission plan, and its plan token/cost budgets are
  not enforced; only the time limit maps to the mission deadline.
- **Recovery is not exactly-once external execution.** A worker thread cannot be killed. An expired
  or crashed step can have an unknown external outcome, and a crash between an external effect and
  its local idempotency/result record can require provider-side idempotency or operator reconciliation.
  Arbitrary caller-supplied Python callbacks are outside the governed canonical tool adapter.
- **Process-local controls.** Token revocation is in-memory only and has no HTTP route, so a revoked
  token can be valid again after restart. Tool enable state is process-local and is not persisted.
  The internal raw bus `history()` view must not be exposed without caller authorization; use scoped
  reads such as `history_for`.
- **Memory and collaboration boundaries.** `MemoryService` enforces namespace membership for
  namespaced `SHARED` records only when the gate is injected. A `SHARED` record with no namespace
  binding is readable by any agent. Peer conversations do not provide agent-to-agent push, streaming
  transcripts, or cross-host conversation, and automatic artifact/shared-memory attachment to worker
  payloads is not a general feature.
- **Observability gaps.** Metrics and traces are process-local unless persisted domain statistics are
  explicitly used. There is no external collector shipping, per-step trace export, SLO burn-rate
  calculation, dashboard artifact, or production quality benchmark.
- **Unresolved historical test signal.** An earlier decision/DAG integration failure was not
  root-caused. Repeated focused runs and the Mission 4 full offline suites passed, but that historical
  intermittent signal remains a limitation rather than proof that the underlying race is impossible.
- **Dedicated-worker boundary.** `python -m agent_core worker` is the task-only executor and does not
  start the mission scheduler. Use `serve` for the HTTP mission lifecycle (which starts the scheduler
  by default), or explicitly start a `MissionScheduler` in an embedding application. Multi-process
  task workers still need lease/heartbeat support.

## 2. Live-provider verification gaps

- The offline runs skipped **19 opt-in live-provider tests**: 18 real-Gemini tests and one optional
  live-provider test. They were not executed because the required credentials and explicit opt-in
  flags were not supplied. No live Anthropic or Gemini request is claimed by this audit.
- Offline adapter tests cover request construction, response parsing, retries, and failure mapping
  with fake transports/mock providers. Provider-specific structured-schema behavior can vary by
  model/version and remains unverified live.
- Real external side-effect tools, provider-side idempotency, and production credential rotation were
  not exercised.

## 3. Multi-host and distributed gaps

- The distributed mission transport is a local SQLite adapter. It has unit and independent-process
  fencing coverage, but **no HTTP node registration/heartbeat/lease/complete/fail surface**, no
  production broker, no production shared-database adapter, no remote artifact store, and no multi-host
  test.
- Mission delivery is at-least-once, not exactly-once. Worker-side idempotency is required for external
  effects. In-process capacity and artifact storage do not provide a distributed transaction or a
  shared remote blob backend.
- The task worker and supervisor capacity model are per process. Multi-process task workers require a
  lease/heartbeat design that is not implemented.

## 4. Production-deployment gaps

- There is no production deployment automation, OS-level tool/extension sandbox (seccomp/cgroups),
  application-level SQLite encryption, production backup/HA design, or verified production rollout.
- SQLite and the local filesystem are the only supplied persistence/blob implementations. A
  production deployment must address credentials, secrets, network exposure, backup/restore, retention,
  monitoring, and failure recovery operationally.
- No live production load, soak, failover, or multi-host test was performed. Passing offline tests and
  GitHub CI are not production-readiness evidence.

## Delivery and cleanup scope

- Mission 4 did not merge or close PR #12, delete a branch, force-push, or rewrite `main`. The dirty
  checkout was preserved; all 152 original dirty/untracked files matched their SHA-256 manifest after
  the audit.
- The earlier deleted heads `15621d960d6385c70b3ea758827fc4d41bcdd57a` and
  `48a0317aa6e6403b650342406d4cdca1a3adeb69` remain reachable from preserved branches. This proves
  commit reachability, not complete historical behavioral parity for every closed branch. No uncertain
  deletion was performed in Mission 4.

## Detailed mission boundaries retained from earlier audits

### Mission-backed plan limitations

1. Opt-in, all-delegated execution only; mixed plans are refused.
2. No replan or revise while a mission plan is executing.
3. Plan token and cost budgets are not enforced on that path.
4. External effects require worker-side idempotency for exactly-once behavior.
5. Approval expiry is lazy/atomic at the invocation/dispatch boundary, not a background expiry scheduler.
6. The DAG-review restart test rebuilds a container on the same SQLite database; it is not a SIGKILL
   test of that specific adapter.
7. The historical intermittent decision/DAG failure remains not root-caused as described above.

### Reasoning and planning limitations

1. No per-tool autonomous model feedback loop in an ordinary model task.
2. Coarse lexical intent assessment can miss context, negation, nuance, and implicit constraints.
3. No calibrated confidence or labeled calibration corpus.
4. Model candidate comparison is a transparent heuristic, not a semantic quality proof.
5. Goal hierarchy is caller-supplied; autonomous discovery, general cross-agent consensus, and
   automatic specialist selection are not implemented.
6. Deterministic text evaluation cannot prove factual correctness or semantic completeness.
7. Live-provider schema behavior is not guaranteed by offline tests.
8. Research access was constrained; cited research is not represented as a fresh live-provider audit.
9. No representative labeled quality benchmark measures completion accuracy, tool-selection quality,
   unnecessary calls, token/cost/latency tradeoffs, or calibration.
10. Tool/extension execution is in-process and persistence is not application-layer encrypted.

## Verification boundary

The full unit and integration suites, vertical slice, focused migration/restart checks, formatting,
lint, mypy, and dependency/secret checks are offline checks. Optional real-provider tests must remain
reported as skipped unless explicitly executed. Remote GitHub CI belongs to the exact commit/check run;
do not infer the status of a later commit from an earlier run.
