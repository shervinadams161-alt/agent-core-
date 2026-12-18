# Mission 6 acceptance matrix (historical audit + Mission 1, 2, and 4 addenda)

> **Historical snapshot:** this matrix was checked at commit `0050955`. Rows and findings that
> describe missing durable review or approval gates are historical. The Mission 1 addendum records
> the DAG-review implementation; the Mission 2 addendum records the current exact-binding,
> coordination, distributed-dispatch, expiry, revocation, and restart behavior. The Mission 4
> addendum below records the final route, lifecycle, and verification reconciliation.

Requirement-to-code-to-test mapping for multi-agent observability, operational reporting,
and documentation consistency. Each row was checked against source and collected test
counts at commit `0050955` (CI run `50297885799`, all seven jobs green).

Status vocabulary: **implemented**, **HTTP-integrated**, **library-only**, **unit-tested**,
**process-tested**, **live-provider-tested**, **partial**, **not implemented**. A row is
only marked verified where a test runs the behaviour. Live-provider tests were **not run**
in this environment (no `GEMINI_API_KEY` or Anthropic credentials), so no row claims
live-provider verification.

## Requirements

| # | Requirement | Implementation | Route | Test file (collected) | Test type | Status | Remaining limitation |
|---|---|---|---|---|---|---|---|
| 1 | Mission lifecycle audit events (`created`, `cancelled`, `failed` on deadline) | `multi_agent/missions.py` (`_emit_lifecycle`), `multi_agent/scheduler.py` (`_audit_failed`) | `POST /v1/missions`, `POST /v1/missions/{id}/cancel`; scheduler tick | `test_mission_observability.py` (14) | unit, real container | **implemented, unit-tested** | `mission.completed` and `mission.reconciliation_needed` are emitted by `supervisor.py` `_mission_transition` (after commit). Their emission is not covered by a dedicated test in this mission |
| 2 | Bounded mission metrics (`agent_core_mission_*`) | `observability/mission_metrics.py` | `GET /v1/metrics/prometheus` | `test_mission_observability.py` (14) | unit | **implemented, unit-tested** | Series are recorded in-process and reset on restart; no persisted metric store |
| 3 | No identifier or secret in any metric label | `mission_metrics.py` bounded enums (out-of-set maps to `other`) | — | `test_mission_observability.py::TestCardinality`, `TestPrivacy` | unit | **implemented, unit-tested** | Enforcement is by enum membership; a new call site must add its value to the enum |
| 4 | Scheduler counters exported to Prometheus, same source as status | `scheduler.py` `_bump()` | `GET /v1/mission-scheduler`, `GET /v1/metrics/prometheus` | `test_mission_observability.py::test_scheduler_counters_are_mirrored_into_prometheus` | unit | **implemented, unit-tested** | — |
| 5 | Lease redispatch and worker-failure retries counted | `missions.py` (`MissionDispatch`), `scheduler.py` (`_fail`) | — | `test_mission_observability.py::test_lease_lapse_redispatch_is_counted_as_a_retry` | unit | **implemented, unit-tested** | `retry("worker_failed")` counted only when a retry is scheduled, not on quarantine |
| 6 | Conflict counters (correlation reuse, stale version, capacity) | `requests.py` (`_replay_or_conflict`, insert branch, CAS), `missions.py` (capacity) | — | `test_mission_observability.py::TestRetriesAndConflicts` | unit | **implemented, unit-tested** | Only the paths listed are counted; other `ConflictError` sites are not instrumented |
| 7 | Per-mission trace correlation (`trace_id = mission.trace_id`) | `trace_id` stored on the mission and on events | — | `test_mission_observability.py::test_creating_a_mission_emits_mission_created` (checks `trace_id` on the event) | unit | **partial** | No per-step spans. `Tracer` (in-memory, ring 5000) is not linked to mission execution. Traces are not exported |
| 8 | Token and cost attribution by mission, supervisor, role | `multi_agent/selection.py` (attribution forwarded), `multi_agent/supervisor.py` (`choose_team` attribution), `providers/router.py` (`_request_scopes`, existing) | `GET /v1/missions/report` (`spend`) | `test_mission_observability.py::TestTokenAttribution` (2) | unit | **implemented, unit-tested** for selection calls | Selection calls carry `mission_id`, `supervisor_id`, `role`. Worker model calls (`runtime/model_executor.py`) carry `task_id`, `session_id`, `agent_id`, **not** `mission_id`. Supervisor-delegated tasks carry `supervisor_id` and `coordination_id`. Spend is the ledger's figure, not recomputed |
| 9 | Operator mission report (outcomes, ratios, requests, workers, queue, spend) | `multi_agent/scheduler.py` `report()`, `api/routes.py` `mission_report` | `GET /v1/missions/report` (operator) | `test_mission_report.py` (14) | unit, real HTTP pipeline via `Harness.call` | **HTTP-integrated, unit-tested** | Not run against a live server process. No SLO burn-rate alerting (see row 12) |
| 10 | Report route is operator-only and fails closed | `api/server.py` (`auth=operator` check), `routes.py` (`require_operator`) | `GET /v1/missions/report` | `test_mission_report.py::test_report_is_operator_only`, `test_report_is_refused_without_the_operator_key` | unit | **implemented, unit-tested** | Its `_EXACT` scope entry (`supervisor:coordinate`) is not the gate and is documentation-only (see Findings) |
| 11 | Literal route not shadowed by a parameter route | `api/routes.py` registration order | `/v1/missions/report` | `test_mission_report.py::TestRouteShadowing` (2) | unit | **implemented, unit-tested** | Guard covers `GET`/same-method only; relies on the first-match router |
| 12 | SLO reporting with multi-window burn rates | **not implemented** | — | — | — | **not implemented** | The report gives success and failure ratios only. No error-budget or burn-rate calculation exists in code |
| 13 | Multi-agent observability on the legacy coordinate path | `multi_agent/supervisor.py` (`multi_agent_*`) | `POST /v1/supervisor/coordinate` | `test_multi_agent_metrics.py`, `test_multi_agent_supervisor.py` | unit | **HTTP-integrated, unit-tested** | Legacy names are unprefixed (kept for dashboards). Not on the durable mission lifecycle |
| 14 | Review and consensus evidence | `multi_agent/review.py`, `consensus.py`, `decision.py` | `POST /v1/supervisor/coordinate` | `test_multi_agent_supervisor.py`, `test_multi_agent_clarification.py` | unit | **library-only for the durable mission path at the snapshot; HTTP-integrated on the legacy coordinate route** | At the snapshot, review and consensus were **not executed by `MissionScheduler` or `MissionService`**. The Mission 1 addendum below records the DAG-review closure |
| 15 | Distributed dispatch (`SqlTransport`, `MissionDispatch`) on the operational path | `distributed/transport.py`, `distributed/mission_dispatch.py`, `bootstrap.py` | durable mission routes | `test_distributed_transport.py` (17), `test_distributed_fencing.py` (2), `test_distributed_dispatch.py` | unit; **process-tested** in `tests/integration/test_distributed_mission_process.py` (Mission 3) | **implemented, unit- and process-tested** (local SQLite only) | At-least-once delivery, not exactly-once. No production broker or shared-DB adapter. No multi-host test |
| 16 | Peer collaboration audit and bus permissions | `multi_agent/bus.py`, `conversations.py` | 9 `/v1/conversations*`, `/v1/artifacts/*/grants*`, mission handoffs | `test_peer_collaboration.py` (32), `test_security_hardening.py` (7) | unit, HTTP via harness | **HTTP-integrated, unit-tested** | Token revocation is in-memory only (lost on restart). Shared memory is readable by any agent (documented design) |
| 17 | Stale-worker and fencing prevention | `multi_agent/requests.py` `_assignment_for_worker`, `scheduler.py` | mission step result and heartbeat | `test_distributed_fencing.py` (2), `test_mission_external_workers.py` (12) | unit | **implemented, unit-tested** | Not exercised across OS processes in this mission |
| 18 | Documentation matches source (route counts, operator routes, collaboration routes, series list) | `README.md`, `docs/API.md`, `docs/OBSERVABILITY.md`, `docs/SECURITY.md`, `docs/MULTI_AGENT_ACCEPTANCE.md` | — | `test_docs_consistency.py`, `test_openapi.py` (21) | unit | **implemented, unit-tested** for route presence and no phantom routes | Tests check route names, not numeric counts. Counts were verified against source by hand and corrected in this mission |
| 19 | Live-provider verification of the new paths | — | — | `tests/integration/real_gemini/`, `test_live_provider_optional.py` (skipped) | — | **not run** | No real credentials in this environment. No claim is made |
| 20 | Token and cost in SLO terms, dashboards | **not implemented** | — | — | — | **not implemented** | No dashboard artefact exists in the repository |
| 21 | Mission-step clarification and handoff over HTTP | `multi_agent/requests.py`, `multi_agent/missions.py` | `POST /v1/missions/{id}/steps/{step}/clarifications`, `.../handoffs` | `test_mission_external_workers.py`, `test_mission_observability.py` (correlation conflict), `test_multi_agent_clarification.py` | unit | **HTTP-integrated, unit-tested** | Not run through a live server process in this mission |
| 22 | Approval gates and resuming a gated mission on the mission path | `tasks/approvals.py` gates tasks, not missions | `/v1/approvals*` (task approvals) | — | — | **not implemented on the mission path at the snapshot** | At the snapshot, a mission could not be paused for approval and resumed over HTTP. Review-enabled DAG review now uses durable mission state plus canonical task approvals; see the addendum |
| 23 | Node registration, heartbeat, lease, complete, fail over HTTP | `distributed/transport.py` (Python API only) | none (verified: no node routes in the router) | `test_distributed_transport.py` | unit | **library-only** | Documented in `DISTRIBUTED_TRANSPORT.md`. Not connected to an HTTP surface |

## Findings flagged by this mission

1. **Historical library-only durable gap (closed for the DAG-review adapter by Mission 1).** At the snapshot commit, review and consensus (row 14) were not part of the durable mission lifecycle. The current addendum below records the `MissionService.run` integration.
2. **Scope table is not the gate for operator routes.** `AuthorizationPolicy._EXACT` lists `GET /v1/mission-scheduler` and `GET /v1/missions/report` as `supervisor:coordinate`, but both are gated by `auth=operator` (`require_operator`), which runs first. The scope entries never decide access for these routes. They are documentation-level and misleading. Changing them is a separate decision and was not made here.
3. **Shadowed literal route (fixed).** `GET /v1/missions/report` was unreachable behind `GET /v1/missions/{mission_id}` until registered first. A regression guard now checks every literal route in the table. No other literal route is shadowed.
4. **Selection spend was not charged to supervisor scopes (fixed).** Selection calls charged only `provider:*`, while the supervisor admission check gated on `supervisor:*` and `coordination:*`. Fixed by forwarding attribution through `choose_team`.
5. **`capacity` conflict label was collapsed to `other` (fixed).** The bounded enum omitted it. Caught by a test; the enum now includes it.
6. **Correlation-reuse conflict was not counted on one path (fixed).** The shared replay helper now counts it.

## Not verified in this mission

- Live-provider execution (no credentials).
- Multi-host or cross-OS-process behaviour of the new metrics.
- SLO burn-rate alerts (not implemented).
- Traces beyond the in-memory `Tracer` (per-step spans not implemented).
- Worker model calls carrying `mission_id`: confirmed absent by source inspection. Adding it is a deliberate follow-up, not part of this mission.

## Mission 1 DAG-review addendum (2026-12-18)

- **Rows 14 and 22 are superseded for review-enabled DAG plans.** `DagReviewCoordinator`
  preloads original DAG outcomes and enters `MissionService.run`; `MissionService` restores the
  stored decision/review policies for both operator runs and scheduler ticks. Generated review,
  revision, and research work is durable and replayed from the mission trail.
- **Approval handling is distinct.** Sensitive canonical review tools use task approvals;
  policy-required non-sensitive reviews use the supervisor's `delegate:` approval gate. The
  DAG regression verifies that both reviewers run after approval and resulting approvals finish
  `consumed`, without double consumption.
- **Current acceptance evidence:** `tests/integration/test_dag_review.py` covers accepted,
  rejected, waiting, explicit/scheduler restart, worker binding, expect gates, budget failure,
  deadline, cancellation, and generated-work cleanup. The focused suite and full offline suite
  pass on this branch.
- **Remaining boundary:** the DAG restart test rebuilds a container on the same SQLite database;
  it is not a SIGKILL test of this adapter. Live-provider execution and production multi-host
  distribution remain unverified.

## Mission 2 approval-gate addendum (2026-12-18)

- **Rows 13 and 22 are superseded for explicit gated steps.** `POST /v1/supervisor/coordinate`
  accepts `requires_approval`, creates a durable coordination gate context, parks before dispatch,
  and resumes by `coordination_id`. Sensitive runtime-owned tools still use their nested canonical
  task approval and explicit registry execution capability.
- **Row 15 now includes authorization at the delivery boundary.** Assignment creation, lease,
  heartbeat, completion, and failure revalidate the current definition, recipient, payload,
  idempotency key, lease, node binding, and consumed approval. Tampered or superseded failure
  reports close only the delivery. Independent node processes can authorize from SQLite without
  an in-memory `ApprovalService`.
- **Lifecycle coverage is current.** Exact recipient/tool/argument binding, approved expiry,
  revocation, cancellation, atomic one-time release, handoff/new-recipient approval, expired
  re-dispatch, independent-store delivery, container restart, and pending-approval SIGKILL/resume
  have focused regressions in `test_mission2_approval_lifecycle.py`, `test_distributed_dispatch.py`,
  `test_distributed_mission_process.py`, and `test_mission_http_process.py`.
- **Boundary:** no live-provider or production multi-host verification is claimed, and at-least-once
  delivery is not exactly-once external execution.

## Mission 4 final consolidation addendum (2026-12-18)

- **Current route inventory:** the PR #12 candidate has 124 router/OpenAPI operations, 121 non-public
  routes, 29 operator routes, and 121 explicit scope entries with no missing or stale keys. Historical
  numeric counts in rows and findings are not current.
- **Rows 14 and 22:** superseded for the implemented DAG-review and explicit coordination-approval
  paths by the Mission 1 and Mission 2 addenda. They are not evidence that those paths remain absent.
- **Row 23:** remains library-only for the low-level distributed node transport; there is no HTTP node
  registration/heartbeat/lease/complete/fail surface. Local SQLite transport and independent-process
  fencing tests do not establish multi-host or production-broker readiness.
- **Lifecycle ownership:** `Container.close()` now stops the mission scheduler before closing SQLite;
  the regression is `test_container_close_stops_the_scheduler`.
- **Verification boundary:** the exact offline suites, vertical slice, migration/restart checks,
  formatting/lint, mypy, and dependency/secret checks are recorded in
  [`MISSION4_FINAL_REPORT.md`](MISSION4_FINAL_REPORT.md). Nineteen opt-in live-provider tests remain
  skipped; no production multi-host claim is made.
