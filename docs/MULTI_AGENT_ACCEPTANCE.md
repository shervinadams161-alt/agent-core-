# Multi-agent acceptance matrix (historical audit + Mission 1, 2, and 4 addenda)

> **Historical snapshot:** sections 1–9 describe the Mission 7 audit at commit `bfd3c26`.
> They are retained as audit evidence, not as current branch status. The Mission 1 addendum at
> the end records the DAG-review integration completed on 2026-12-18. The Mission 2 addendum
> supersedes the historical coordination-approval and distributed-dispatch gaps, including the
> statement that `/v1/supervisor/coordinate` lacks an approval gate. The Mission 4 addendum below
> supersedes stale row-level statements about planning, collaboration routes, and route counts.
> Current open boundaries are in [`REMAINING_LIMITATIONS.md`](REMAINING_LIMITATIONS.md) and the
> [Mission 4 final report](MISSION4_FINAL_REPORT.md).

This matrix maps each requirement to the code and tests that back it. It separates what is
verified at runtime from what is only a library API. It records what is simulated, what runs
as real processes, and what has never run against a live provider.

**Status keys**

- **Verified (HTTP)**: exercised through the HTTP API in a process-level test.
- **Verified (library)**: exercised by in-process tests against the Python API. No HTTP route.
- **Partial**: some of the requirement is implemented and tested. Gaps are listed.
- **Not built**: no implementation on this branch.
- **Unverified**: implemented or claimed, but no test or evidence in this audit.

**Test kinds**: *simulated* = in-process, manual clock, real SQLite. *process* = separate OS
processes sharing one database file, or a real server process. *live-provider* = real model
API. **No live-provider test has been run for any requirement in this matrix.** All model
calls in tests use the mock provider.

## 1. Lifecycle

| Step | Status | Implementation | Tests | Notes |
|---|---|---|---|---|
| Mission creation | Verified (HTTP) | `multi_agent/missions.py` `MissionService.create`; `POST /v1/missions` | `tests/integration/test_mission_http_process.py` (process) | Durable mission row |
| Task analysis | Historical snapshot only; superseded by Mission 4 | Planning lived in PR #7 at the snapshot; it is now merged and wired through `agent_core/planning/*` | Current planning/DAG/mission tests are listed in the Mission 4 addendum | See the Mission 4 addendum below |
| Specialist selection | Verified (library) | `multi_agent/registry.py` `select`; `multi_agent/selection.py` | `tests/unit/test_multi_agent_selection.py` (21) | Deterministic ordering; optional model assist, validated and shortlisted |
| Model routing | Verified (library) | `multi_agent/model_routing.py` `route_step`; `providers/router.py` `ModelRouter` | `test_multi_agent_selection.py`; mock provider only | Fails closed on unavailable preference |
| Delegation | Verified (HTTP) | `multi_agent/requests.py` assignments; `MissionDispatch` | `test_mission_http_process.py`, `test_mission_external_workers.py` | External worker over HTTP with `mission:work` token |
| Agent collaboration (peer messages) | Historical snapshot: partial; superseded for the persisted conversation HTTP surface | `multi_agent/bus.py`, `multi_agent/conversations.py` | Existing bus security and collaboration HTTP tests | The raw bus `history()` view remains internal; see section 3 and the Mission 4 addendum |
| Independent review | Verified (library) | `multi_agent/review.py`; Mission 2 exclusion rules | `test_multi_agent_review*.py` | Mission 2 reviewer exclusion reasons (self-review, duplicate reviewer, and others) |
| Evidence comparison, consensus | Verified (library) | `multi_agent/consensus.py`, `decision.py` | `test_multi_agent_consensus.py`, `test_multi_agent_decision*.py` | |
| Conflict resolution | Verified (library) | Review and consensus paths | `test_multi_agent_review_lifecycle.py` | |
| Approval where required | Verified (HTTP) | `multi_agent/approval_gate.py`; `/v1/approvals*` | `test_mission_http_process.py` (approval cases), `test_multi_agent_approval_gate.py` | At the historical snapshot, `/v1/supervisor/coordinate` had no approval gate; the Mission 2 addendum below supersedes that gap |
| Artifact and memory exchange | Partial | `multi_agent/artifacts.py`, `shared_memory.py` | `test_multi_agent_artifact_sharing.py`, `test_shared_memory_artifact_security.py` | Grant expiry and scope revocation are in code; handoff context transfer is only partially tested |
| Result validation | Partial | Review verdicts and `result_from_dict` | Review tests | No separate validator for arbitrary worker output |
| Mission completion | Verified (HTTP) | `MissionService.run`, state machine | `test_mission_http_process.py`, `test_mission_recovery_process.py` | |

## 2. Required runtime behaviours

| Requirement | Status | Evidence | Gap |
|---|---|---|---|
| Background execution | Verified (process) | `multi_agent/scheduler.py`; `tests/integration/test_mission_scheduler_process.py` | Mission 4 scheduler runs without an operator calling `run` |
| Process restart recovery | Verified (process) | `tests/integration/test_mission_recovery_process.py`; `test_mission_http_process.py` restart cases | |
| Safe retry and reconciliation | Verified (simulated + process) | Non-idempotent expiry produces `unknown_outcome`; idempotent expiry re-dispatches; `tests/unit/test_mission_scheduler.py` | Reconciliation is a state, not an automated resolver |
| Distributed worker execution | Partial | Durable fenced transport and node registry: `agent_core/distributed/transport.py`, `tests/unit/test_distributed_transport.py`, `tests/integration/test_distributed_transport_process.py` | Durable mission dispatch is integrated; no HTTP node endpoints, broker, or remote blob backend |

| Complete permission enforcement | Partial | All 146 non-public routes have an `_EXACT` scope entry; default is `operator:admin`; bus is `default_deny=True` in bootstrap. Nine collaboration routes are registered (`/v1/conversations*`, `/v1/artifacts/{id}/grants*`, handoffs) | The `_EXACT` scope entries for the operator-gated routes are not the gate: `auth=operator` is checked first and refuses agent tokens. Scope entries for those routes are therefore documentation only |

| Token and cost budget enforcement | Partial | `providers/intelligence.py` `BudgetLedger`; `tests/unit/test_multi_agent_budget.py` | Per-mission/worker/role/model attribution is **not built** (section 4) |
| Traceable decisions and audit history | Partial | Mission events, recovery events, request history (`GET .../history`) | No per-mission trace and no operational report (section 4) |

## 3. Part A: security

| Item | Status | Evidence |
|---|---|---|
| A1 Authorization on every bus history and retrieval path | Verified (library) for agent-facing reads; the unfiltered in-process `history()` is internal and not HTTP-reachable | `bus.history_for` (persisted, participant-only) and `bus.conversation_history` (participant or supervisor). No HTTP route calls `bus.history`, checked by grep |
| A2 Default-deny in production bootstrap | Verified (code inspection) | `bootstrap.py` constructs `AgentMessageBus(events=..., default_deny=True)` |
| A3 Shared-memory namespace membership and artifact grants | Partial | `shared_memory.reference`/`read_reference` re-check membership; `artifacts.py` grants expire and `revoke_scope` exists. Dedicated expiry and revocation tests for Mission 5 are not written |
| A4 Worker identity, mission ownership, assignment fencing | Verified (process) for assignments; Verified (simulated) for transport fencing | Assignment token and owner checks in `test_mission_external_workers.py`; transport fencing in `test_distributed_transport.py` (stale holder cannot commit) |
| A5 Configurable tool-execution isolation interfaces | **Not built** | No isolation interface exists. `agent_core/tools/__init__.py` states the sandbox API is a later phase |
| A6 Separate in-process from OS-level guarantees | Documented here | Tools and workers run in the Agent Core process or as external processes that Agent Core does not isolate. **No OS-level sandbox exists or is claimed** |
| A7 Secret handling, token scopes, operator permissions, approval lifecycle audit | Partial | Scopes checked per route (section 3, A-permission row). Node credentials are stored as SHA-256 digests (`distributed/transport.py`). A full secret-handling audit was **not performed** |
| A8 Rate and resource limits on collaboration and worker endpoints | Partial | API-wide rate limiting (`observability/ratelimit.py`, metric `agent_core_api_rate_limited_total`). Bus has per-sender rate limits; no message-size limit was found in `bus.py`. No worker-endpoint limits beyond the API limiter |
| A9 State-changing operations are auditable | Partial | Mission state, recovery, and request history are recorded. Not every state change has a structured audit event |

## 4. Part C: observability

| Item | Status | Notes |
|---|---|---|
| C1 Per-mission and per-agent execution traces | **Not built** | Only `trace_id` is stored on missions and messages |
| C2 Metrics for scheduling, selection, reviews, retries, conflicts, handoffs, recovery | **Partial** | Existing: `multi_agent_consensus_seconds`, `multi_agent_coordination_seconds`, `agent_core_worker_cycles_total`, `agent_core_api_rate_limited_total`. Missing for most listed categories |
| C3 Cost and token attribution by mission, worker, role, model | **Not built** | `BudgetLedger` tracks spend; attribution dimensions are not reported |
| C4 Structured audit events and operational reports | Partial | `GET /v1/mission-scheduler` gives scheduler state. No consolidated report |
| C5 No unbounded metric labels or sensitive data in metrics | Unverified | Metric labels in the multi-agent code are fixed names; no label audit was run |

## 5. Part B: reliability

| Item | Status | Evidence |
|---|---|---|
| B1 Mission state transitions audited for races | Partial | Fixed in this audit: `cancel()` and deadline enforcement now commit the status change and request cancellations as one unit under the per-mission lock. See section 7 |
| B2 Concurrent approval, cancellation, handoff, retry, resume | Partial | Cancel atomicity: `tests/unit/test_mission_cancel_atomicity.py`. Scheduler versus operator run: `test_mission_http_process.py` (409 race fixed by lock and retry). Approval and handoff races: **not separately tested** |
| B3 Duplicate and delayed messages | Partial | Transport dedupe (`test_distributed_transport.py`); bus dedupe with persisted replay (Mission 5 groundwork). No dedicated delayed-delivery test |
| B4 Storage interruption and recovery | Partial | Failed `apply` rolls back completion (`test_distributed_transport.py`); process crash recovery in Mission 4 tests. Database-outage injection was **not performed** |
| B5 Budget reservations cannot leak or be overspent | Verified (simulated) after fix | Double release fixed in `supervisor.py` `_attempt`; `tests/unit/test_multi_agent_reservation_balance.py` requires reserves and releases to balance. Before the fix this test failed (the capacity slot was released twice on the pre-execution failover path) |
| B6 Scheduler and worker shutdown | Verified (process) | `test_mission_scheduler_process.py` covers graceful shutdown (Mission 4) |
| B7 Unresolved outcomes never marked successful | Verified (simulated) | Non-idempotent expiry produces `unknown_outcome` (`test_mission_scheduler.py`) |
| B8 Deadlines and cancellation propagate | Partial | Deadlines fail the mission, cancel its requests, and revoke its artifact grants, all in one transaction. Cancellation does **not** reach a running external worker; the worker learns only through its next call |

## 6. Part D: final acceptance and PR #7

| Item | Status | Evidence |
|---|---|---|
| D1 Acceptance matrix | This document | |
| D2 Requirement to files and tests | Sections 1 to 5 above | |
| D3 Library-only versus HTTP-integrated | Section 1 "Status" column | |
| D4 Simulated versus process versus live-provider | Section 1 "Test kinds" key | **No live-provider test exists** |
| D5 Full test suite and CI | See section 8 | |
| D6 Intermittent CI failures | See section 8 | |
| D7 Docs, OpenAPI, architecture | This audit added `docs/MULTI_AGENT_ACCEPTANCE.md`; the transport doc and its README link were added earlier. No OpenAPI, `API.md`, or architecture-diagram changes were made in this audit | No collaboration or node routes exist, so none are documented |
| D8 PR #7 review | See below | |
| D9 No duplicate registries, schedulers, routers, ledgers, or buses | Verified (grep) | Each name is one implementation. `EventBus` (`events/bus.py`) and `AgentMessageBus` (`multi_agent/bus.py`) are separate concerns. `BudgetLedger` (`providers/intelligence.py`) and `_BudgetLedger` (`observability/diagnostics.py`) are a protocol and its implementation. `Router` (`api/router.py`) and `ModelRouter` (`providers/router.py`) are HTTP routing and model routing |
| D10 Final report | `docs/MULTI_AGENT_ACCEPTANCE.md` and the summary in the commit message | |

### PR #7 (`arena/41d16634-agent-core`, "Upgrade reasoning plan generation and evaluation")

- Same base as this branch (`d71cb8b`). Its 18 files add planning and reasoning modules and docs.
- `git merge-tree` shows the **code merges cleanly**. The conflicts are in `README.md` and `docs/LIMITATIONS.md` only.
- `agent_core/planning/dag_executor.py` calls `SupervisorAgent` directly through
  `supervisor.registry` and `supervisor.coordinate`. It does not use `MissionService`. As a
  result it gets none of the durable mission guarantees: no persisted state, no restart
  resume, no approval gate at that historical snapshot, and no scheduler.
- **Required integration before reasoning and planning can use the completed lifecycle:**
  route `dag_executor` through `MissionService.create` and `run`, so plan steps become
  durable mission steps; make approval-gated steps use `/v1/missions`, not
  `/v1/supervisor/coordinate`; and keep the single `MissionScheduler` as the only advance
  path.

## 7. Defects found and fixed in this audit

| # | Defect | Fix | Regression test |
|---|---|---|---|
| 1 | `MissionService.cancel` cancelled requests before the mission status compare-and-set. A concurrent run that won the CAS left requests cancelled under a live mission | Whole cancel now runs under the per-mission lock in one transaction | `test_mission_cancel_atomicity.py::test_failed_status_cas_rolls_back_request_cancellations` (fails on the previous code) |
| 2 | Deadline enforcement committed the status change and the request cancellations separately. A crash between them left open requests under a failed mission | Status change, recovery event, request cancellation, and schedule removal now commit together | `test_mission_cancel_atomicity.py::test_deadline_fails_mission_cancels_requests_and_unschedules_together`. This is a behaviour test: it also passes on the earlier code, so it guards the behaviour but does not by itself prove the crash-atomicity fix. Deadline enforcement had no test before this audit |
| 3 | In `SupervisorAgent._attempt`, two early `registry.release` calls ran before the `finally` release for the same reservation. The slot was freed twice, so an agent could exceed capacity | Removed the two early releases; the `finally` is the single release | `test_multi_agent_reservation_balance.py` (fails on the previous code) |

## 8. CI and test evidence

Commits in this branch and their CI workflow results (`ci` workflow: format and lint, type check, unit tests on Python 3.11 and 3.12, integration tests, vertical slice):

| Commit | CI run | Result |
|---|---|---|
| `65456c1` Mission 3 | `50214233132` | success |
| `dce110e` Mission 4 | `50218424160` | success |
| `0919a29` Mission 4 fixes and Mission 5 groundwork | `50221590200` | success |
| `8f7e91f` Mission 6 transport | `50222972267` | **failure** (unit tests on 3.11 and 3.12, integration on 3.11) |
| `5a36553` README link | `50223234787` | success |
| `bfd3c26` Mission 7 audit | `50224707543` | success (all seven jobs: format and lint, type check, unit 3.11 and 3.12, integration 3.11, vertical slice, dependency surface and secrets) |

**Investigation of the `8f7e91f` failure**

- The unit failures are **proven**. The only unit test that fails at `8f7e91f` and passes at `5a36553` is `tests/unit/test_docs_consistency.py::TestLinks::test_the_readme_links_every_document`. `docs/DISTRIBUTED_TRANSPORT.md` was not linked from the README. `5a36553` adds the link.
- The integration (3.11) failure is **unresolved**. Its log could not be retrieved: `gh run view --log-failed`, `--log`, and `gh api .../actions/jobs/<id>/logs` all returned an unavailable-log error, as they did for earlier failures. The same integration suite passed at `5a36553`, so the failure is intermittent or was caused by the unit-test state. Its cause is not proven.
- The integration test `test_crash_while_waiting_for_approval_then_approve_after_restart` failed once in the full local run (`assigned` expected, `awaiting_result` observed). It passed 5 of 5 when run alone. The approval decision wakes the background scheduler, so the step can already be dispatched when the test's explicit run arrives. The inference is from the observed state, not from a captured log. The assertion now accepts either dispatched state. This is a timing race in the test, not a product defect.
- An earlier intermittent integration failure reproduced locally was a real race: an operator `run` and the scheduler both advanced one mission, and the operator's bounded retry was exhausted (HTTP 409 "mission was modified concurrently"). It is fixed by a per-mission in-process lock in `MissionService.run`. The version check still guards across processes.

**Local verification at `bfd3c26`:** ruff format and check, mypy (144 source files), and the full unit and integration suites all pass (exit 0). This document does not restate pass counts; the CI run above is the authoritative record.

## 9. Unresolved limitations (final report)

**Not built**

- HTTP collaboration routes (peer messages, conversations, shared-memory and artifact exchange over HTTP).
- Tool-execution isolation interfaces and any OS-level sandbox.
- Per-mission and per-agent execution traces.
- Metrics for most scheduling, selection, review, retry, conflict, handoff, and recovery events.
- Cost and token attribution by mission, worker, role, and model.
- A structured operational report.
- Mission dispatch through the distributed transport; broker adapter; remote blob backend; shared production database adapter; HTTP node endpoints.
- Agent and provider capacity shared across nodes (only node and global in-flight limits exist in the transport).
- PR #7 integration into `dag_executor` through `MissionService`.

**Partial or unverified**

- Mission 5 Part A and B: dedicated tests for access denial, revocation, expired grants, duplicate delivery, and restart recovery of collaboration state are not written.
- Concurrency tests for approval, handoff, and retry races (only cancellation and scheduler-versus-run were tested).
- Database-outage injection.
- Secret-handling audit.
- Metric label audit.

**Never verified**

- Live model providers. Every model call in every test uses the mock provider.
- Production broker, cloud storage, or cloud database.
- OS-level isolation (not implemented, so not claimed).
- Any behaviour across machines. Multi-process tests share one local filesystem.

**Pre-existing, not changed** (from earlier missions, still true)

- Historical coordination note: `/v1/supervisor/coordinate` ran on the local task runtime without
  an approval gate at the Mission 7 snapshot. Mission 2 now supplies the explicit durable gate.

## Mission 1 DAG-review addendum (2026-12-18)

The following current-branch results supersede the historical gaps above for review-enabled
DAG plans:

| Requirement | Current status | Implementation and evidence |
|---|---|---|
| DAG plans enter the durable mission lifecycle | **Verified (library/integration)** | `DagReviewCoordinator` calls `MissionService.run`; explicit resume and `mission_scheduler.tick(wait=True)` are covered by `tests/integration/test_dag_review.py`. |
| Accepted, rejected, waiting, and restarted reviews | **Verified (simulated + SQLite)** | The DAG review integration file covers all four states, including container reconstruction on the same database. |
| Original-step execution and durable resume | **Verified for checkpoint replay** | Original tasks are preloaded and not replayed; generated review/revision/research work is persisted in the mission trail. This is not a blanket exactly-once external-side-effect guarantee after SIGKILL. |
| Worker binding and distinct approval ownership | **Verified (library/integration)** | Step-run agent bindings are asserted; sensitive tools use canonical `review.emit` approvals, while policy-required reviews use `delegate:reviewer` approvals without double consumption. |
| Budgets, deadlines, cancellation, and persistence | **Verified (simulated)** | Terminal `budget_exhausted` propagation, deadline/cancellation cleanup, expect-gate recheck, and durable policy/trail reads are covered. |
| Review and consensus on durable missions | **Implemented; no longer library-only for the DAG adapter** | `MissionService.run` restores both policies and passes them to `SupervisorAgent.coordinate`; scheduler and operator runs share that path. |

The historical statement that PR #7 integration and durable review gates were absent is closed
for this adapter. The legacy `/v1/supervisor/coordinate` route uses the local canonical task
runtime; Mission 2 now adds its explicit `requires_approval` gate and durable resume context.
Runtime-owned sensitive tools retain their nested task approval and registry execution capability.
Live-provider execution, production multi-host distribution, and SIGKILL coverage of this specific
DAG adapter remain unverified.

## Mission 2 approval-gate addendum (2026-12-18)

The following current-branch results supersede the corresponding historical gaps above:

| Requirement | Current status | Implementation and evidence |
|---|---|---|
| Exact invocation binding with legacy call compatibility | **Verified (library/integration)** | Canonical mission/step/agent/tool/payload/argument and requester/session/task bindings are enforced by `approval_binding.py`, `approval_gate.py`, `tasks/approvals.py`, and `MissionRequestStore`. Legacy delegated row fields remain readable, but an unbound row cannot authorize dispatch. Covered by `test_mission2_approval_lifecycle.py`, `test_multi_agent_approval_gate.py`, and approval-integrity tests. |
| Coordinator pending, decision, rejection, and resume | **Verified (HTTP + library/process)** | `POST /v1/supervisor/coordinate` accepts `requires_approval` and `allowed_handoffs`, creates a durable coordination gate context, and resumes with the same `coordination_id`. Covered by `test_mission_http_process.py`, `test_multi_agent_approval_gate.py`, and `test_mission2_approval_lifecycle.py`. |
| One-time durable dispatch authorization | **Verified (simulated + independent process + restart)** | In-process, durable assignment, distributed delivery, independent SQLite store/node process, container restart, handoff, and expired-assignment re-dispatch tests cover continuation versus a fresh invocation. See `test_distributed_dispatch.py`, `test_distributed_mission_process.py`, and `test_mission_http_process.py`. |
| Expiry, revocation, cancellation, and release | **Verified (library + HTTP)** | Pending and approved rows expire lazily; approved unconsumed rows can be revoked; mission/task cancellation closes unconsumed rows. Release requires the original token and checks token/deadline atomically. Covered by `test_mission2_approval_lifecycle.py`, `test_approval_atomicity.py`, and the operator-revocation HTTP test. |
| Direct dispatch and tamper resistance | **Verified (library/process)** | Missing or changed definitions, recipient/payload mismatches, missing stored definitions, stale leases/fences, unbound nodes, and tampered result/heartbeat/failure deliveries fail closed. The registry still returns `approval_required` without an explicit one-time execution capability. |

No live-provider or production multi-host claim is added. SIGKILL coverage includes pending HTTP
coordination approval and gated distributed assignment restart; it is not a blanket exactly-once
external-side-effect guarantee for every adapter. Arbitrary caller-supplied Python callbacks remain
outside the governed canonical tool adapter and are not claimed to be approval-safe.

## Mission 4 final consolidation addendum (2026-12-18)

The following rows are the current audit disposition and supersede conflicting historical row text:

| Historical row / claim | Current status | Evidence and boundary |
|---|---|---|
| “Task analysis — not built / PR #7 not merged” | **Superseded: implemented and offline-tested** | `agent_core/planning/` is on merged `main`; `PlanningService`, verified DAG execution, and the mission adapter are wired in `bootstrap.py`. This is not a claim of general autonomous planning. |
| “Agent collaboration — no HTTP routes” | **Superseded for the persisted peer/conversation surface** | Conversation, message, handoff, artifact-grant, and related routes are registered and authorized. The raw in-process bus `history()` view remains internal; use participant-scoped reads. |
| Route/scope counts from the historical snapshot | **Superseded by the exact current inventory** | PR #12 has 126 router/OpenAPI operations, 123 non-public routes, 31 operator routes, and 123 explicit scope entries with no missing or stale keys. |
| Container shutdown ownership | **Fixed in this candidate** | `Container.close()` now stops the mission scheduler before closing SQLite; `test_container_close_stops_the_scheduler` covers the regression. |
| Full multi-agent production integration | **Not claimed** | Offline HTTP/process recovery passes, but live providers, multi-host deployment, exactly-once external effects, and production hardening remain separate verification scopes. |

The detailed current limitations are in [`REMAINING_LIMITATIONS.md`](REMAINING_LIMITATIONS.md); the exact test and CI evidence is in [`MISSION4_FINAL_REPORT.md`](MISSION4_FINAL_REPORT.md).
