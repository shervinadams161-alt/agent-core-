# Mission 2 — Approval Gate Integration Audit

**Phase:** 1 audit plus the Phase 2 implementation/acceptance addendum below

**Date:** 2026-12-18

**Audit baseline:** historical Mission 2 snapshot at `90d752bbcf41a6df3c6e50fabc3b40725dc3e052`
**Implementation:** the current Mission 2 integration, delivered as a separate pull request and
never merged automatically by this document

Sections 1–7 preserve the historical audit baseline and its required corrections. The Phase 2
addendum below is the current implementation disposition; where wording differs, the addendum and
current code are authoritative. Latest `main` retains knowledge migration 21; Mission 2 appends
approval/dispatch migration 22 and coordination-context migration 23.

## 1. GitHub and scope checked

The local branch was clean at the audited commit. The pull requests below are a **historical
snapshot**, not the live inventory:

| PR | Head | State at audit |
| --- | --- | --- |
| #9 | `arena/6b47cc6e-agent-core` | Mission 1, open; HEAD `90d752b`; checks green |
| #8 | `arena/00a72545-agent-core` | Multi-agent coordination/approvals, open; HEAD `719a5fd` |
| #7 | `arena/41d16634-agent-core` | Reasoning plan generation/evaluation, open; HEAD `eb69ba7` |

PRs #7–#11 were subsequently merged and their capabilities are present in current `main`; the old
open states above are not current. Mission 2 is delivered as its own clearly named PR and must not
be merged automatically.

The audit covered HTTP routes, authorization policy, direct service/runtime calls, durable missions and scheduler recovery, external and distributed workers, generated review/revision/research rounds, handoffs, and the low-level tool registry. No provider credentials or real external workers were used.

## 2. Authoritative lifecycle at the audit baseline

At the baseline there were two related but not fully unified mechanisms:

1. **Canonical tool approval** — `ApprovalService` stores a persistent approval row. `SequentialRuntime` and `ModelTaskRunner` look up an approval by task, tool, and structurally exact arguments, call `check_tool_permission`, park with `WAITING_APPROVAL` when needed, and consume the approval after tool execution. Agent `allowed_tools` is a separate permission grant.
2. **Delegation approval** — `DelegationApprovalGate` wraps the same `ApprovalService` for a `DelegatedStep.requires_approval` flag. `SupervisorAgent.coordinate` checks before dispatch and commits at the worker commit point. `MissionService` creates a synthetic gate context and passes the gate for durable missions.

At that baseline the canonical tool path was persistent and SQLite-backed. The delegation path was persistent only when its caller supplied a gate and mission store; the API and several direct execution adapters did not construct that gate context.

## 3. Execution and handoff path inventory

“Covered” below means there is an approval check on the normal path; it does not imply that every direct-call or crash race is safe.

| Path / entry point | What it can do | Current approval boundary | Audit disposition |
| --- | --- | --- | --- |
| `POST /v1/tasks/{task_id}/execute`, `/resume` | Execute or resume canonical tool/model tasks | Runtime permission and exact-argument approval checks; ownership and `agent:run` scope | Keep canonical runtime as the execution authority; fix shared lifecycle races below |
| `POST /v1/tasks/recover`, `/v1/worker/start`, `TaskWorker.run_once` | Recover queued/interrupted tasks and dispatch them | Worker calls the same runtime | Must not recover directly around a missing approval; test restart/recovery |
| `POST /v1/plans/{plan_id}/execute`, `/recover`, `/revise`, `/replan` | Sequential, DAG, mission-backed, and generated plan work | Sequential/DAG adapters materialize canonical tasks; mission mode uses `MissionService` | Every mode must preserve exact mission/step/agent/tool/argument binding; revision changes require a new approval |
| `POST /v1/workflows`, `WorkflowEngine.run_with_tasks` | Execute workflow tool steps through canonical tasks | Canonical runtime checks sensitive tools | Workflow identity and step arguments must be included in the approval context; test direct calls and resume |
| `POST /v1/goals/{goal_id}/plan` with execution, `ReasoningBridge.execute_plan_via_runtime` | Materialize and execute reasoning plans | Canonical runtime | Same canonical approval boundary; no alternate unauthenticated execution adapter |
| `POST /v1/supervisor/coordinate` | Delegate steps through `coordinate_runtime` | **No delegation gate or durable gate context is supplied; API rejects `requires_approval`** | Known integration gap; add unified durable lifecycle rather than relying on tool risk alone |
| Direct `SupervisorAgent.coordinate` | Dispatch arbitrary worker executors | Gate is optional; a flagged step fails closed with `approval_gate_missing` when no runtime ownership is declared | Fail-closed is correct, but all applicable direct callers need an explicit authoritative gate/binding |
| Direct `SupervisorAgent.coordinate_runtime` | Create canonical tasks and call `runtime.execute` | No gate argument; executor has no `handles_approval` marker | Add gate/context and make waiting/resume coherent; do not treat task creation as approval |
| `MissionService.create/run`, `/v1/missions`, `/run` | Durable external-worker missions and scheduler/operator advancement | Gate context is created for flagged/DAG missions; gate is passed to supervisor | Preserve pending state across restart; close cancellation and assignment/handoff gaps |
| `MissionScheduler` | Advance due durable missions after restart | Calls `MissionService.run` | Same authoritative gate; no scheduler-only bypass |
| `MissionDispatch.__call__`, `MissionRequestStore.open_assignment` | Open assignments and cause external worker work | Supervisor gate normally runs first; **store/dispatcher methods themselves do not enforce it** | Direct callers can bypass the supervisor; make the dispatch capability fail-closed or require a verified authorization token |
| `DistributedMissionDispatch.open_assignment/lease` | Enqueue and deliver work to remote nodes | Relies on the supervisor/store path | Direct open/lease paths need the same authorization proof; remote lease must not resurrect an old approval |
| Worker result/clarification/handoff routes | Report work, request clarification, or request a handoff | Assignment/agent/lease/allowed-capability checks | Handoff to a new worker must have its own approval; result reporting must remain fenced to an authorized assignment |
| `MissionDispatch._resolve_handoff` and idempotent redispatch | Assign work to another agent | **Any existing assignment suppresses the supervisor approval check** | Confirmed gap for handoff/new-recipient and expired-assignment redispatch |
| Review/revision/research generated steps | Dispatch additional workers and repeat tools | Generated steps inherit `requires_approval`; DAG generated executor may declare runtime-owned approval | Bind each generated mission/step/revision/round and exact input; test resume and rejection |
| Peer conversation handoff route | Send a handoff message and grant artifact read access | Participant and artifact permission checks, not `ApprovalGate` | It does not itself execute a tool, but it changes access/routing; explicitly classify and test it rather than silently ignoring it |
| `ToolRegistry.execute` | Invoke a registered tool directly | Validates arguments/tool state only; no agent permission or approval check | Low-level primitive is a direct bypass if exposed to callers; all public execution adapters must route through the governed runtime or registry must require a capability |
| Generic reasoning/workflow callback executors | Execute caller-supplied Python handlers | No generic approval metadata/context | Do not claim arbitrary callbacks are safe; require governed canonical task adapters for tool work and test direct invocation boundaries |

## 4. Confirmed findings

### F1 — `/v1/supervisor/coordinate` and `coordinate_runtime` are not integrated with the delegation lifecycle

* `agent_core/api/routes.py` parses delegated steps with `mission=False` for supervisor coordination. `_MISSION_ONLY_STEP_KEYS` contains `requires_approval` and `allowed_handoffs`, so the coordinator route rejects those fields with a validation error instead of silently dropping them.
* `supervisor_coordinate` calls `coordinate_runtime` without `approval_gate`, `resume_mission_id`, or a mission-store gate context.
* `coordinate_runtime` has no approval-gate parameter and its `_runtime_executor` is a plain function, so `_runtime_owns_approval` is false. A direct caller that sets `requires_approval=True` gets `approval_gate_missing` (fail closed), rather than an approval request that can be resumed.
* A sensitive canonical tool can still be stopped by the runtime's own approval check, but `coordinate_runtime` turns a non-succeeded task into a terminal delegation error. It does not provide the durable mission waiting/resume lifecycle required by Mission 2.

**Required correction:** one mission-scoped approval lifecycle for coordination, with explicit `requires_approval` support, durable pending state, resume, rejection, and exact binding. Do not “fix” this by allowing the flag to be ignored.

### F2 — Delegation approvals are not bound to the complete invocation

`DelegationApprovalGate.pending/check` currently stores only:

```json
{"mission_id": "...", "step_id": "..."}
```

The tool name is derived from `required_capability` as `delegate:<capability>`. The stored approval does not include the selected/target agent, the actual required tool, or the exact payload/arguments. The approval's `agent_id` is the synthetic requester, not necessarily the worker that will execute the step.

This permits an approval for one step definition to be reused after the tool, arguments, or recipient changes, and does not satisfy the Mission 2 binding requirement.

**Required correction:** define one binding object containing mission/coordination ID, step ID (including generated round/revision identity), resolved agent ID, actual tool/capability, and the exact resolved arguments. Keep requester/session/task IDs as persistence context, but validate their relationship. Resolve dependency references before binding.

### F3 — Approved approvals do not expire, and approved approvals cannot be revoked

* `ApprovalService._expire_if_needed` and `expire_due` only transition `PENDING` rows.
* `ApprovalService.consume` accepts an `APPROVED` row without checking `expires_at`; `get` does not expire an already approved row.
* `check_tool_permission` treats `APPROVED` as valid without an independent time check.
* `cancel` only accepts `PENDING`; an approved-but-unconsumed approval cannot be revoked through the service.
* `ApprovalStatus` has no explicit revoked state.

Thus an approval can remain usable after its deadline, and revocation/cancellation races do not fail closed after the decision.

**Required correction:** enforce expiry at every approval read/decision/consume/permission boundary, including approved rows; add an explicit revocation operation and terminal-state handling. Cancellation of a task/mission must revoke all still-unconsumed approvals, not only pending rows.

### F4 — Approval creation and release are not atomic capability boundaries

* `ApprovalService.request` does not verify that the supplied agent, session, and task form one consistent ownership tuple. The database has individual foreign keys, not a composite ownership invariant.
* `latest_for_task_tool` filters by task/tool/arguments, while `check_tool_permission` checks task/tool/arguments but not approval agent/session. A direct caller that constructs a mismatched row can violate the intended agent binding.
* Pending lookup followed by request insertion is check-then-insert, not an atomic dedupe. Concurrent mission/scheduler calls can create multiple pending requests for the same invocation.
* `release_unused` is public and transitions any `CONSUMED` row back to `APPROVED`, without proving that no worker/tool ran. A direct caller can resurrect an approval after actual execution.
* Canonical tool and model runtimes consume after the tool call, leaving a crash/recovery window in which an approved approval can be reused. The delegation gate consumes before dispatch, but its release path also relies on caller classification rather than a durable proof of no side effect.

**Required correction:** validate ownership at request creation and permission evaluation; atomically dedupe identical pending requests; replace unrestricted release with a narrowly scoped, attempt-bound pre-side-effect operation; make consumption the invocation commit point with crash-safe recovery semantics.

### F5 — Existing assignments bypass reauthorization for handoff and redispatch

`MissionDispatch.dispatched(step_id)` returns true for any latest assignment. `SupervisorAgent.coordinate` uses that result to skip both the pre-dispatch gate and the commit point.

Consequences:

* an open assignment is a reasonable single-use continuation, but the code does not distinguish it from other states;
* an expired idempotent assignment can be reopened for another agent without a new approval;
* a handoff can close the old assignment and open a new recipient's assignment without a new approval;
* failed/cancelled assignments also suppress the gate even though they must not be treated as successful authorization.

**Required correction:** distinguish continuation of the exact approved assignment from a new dispatch/recipient. Re-check and consume a fresh approval for a new agent, new handoff, new revision, or new invocation; never let an old assignment authorize a different invocation.

### F6 — Direct dispatch/store APIs are alternate bypass routes

`MissionRequestStore.open_assignment`, `MissionDispatch.__call__`, and `DistributedMissionDispatch.open_assignment` can create durable assignments or transport deliveries without consulting `DelegationApprovalGate`. HTTP worker routes are fenced by assignment/agent/lease checks, but those checks assume the assignment was legitimately opened.

**Required correction:** put authorization at the durable dispatch commit boundary, or make these low-level methods unreachable without a verified, mission-bound dispatch capability. Test direct calls, not just HTTP routes.

### F7 — Durable approval linkage and cancellation are incomplete

* `SupervisorAgent.coordinate` initializes `approval_ids` but never populates it; `_mission_state` therefore persists an empty `approvals` map. Pending rows survive in `ApprovalService`, but the mission checkpoint does not record the exact approval ID/commit/assignment relationship.
* `MissionService._create_gate_context` is only called for DAG missions or missions with a flagged step at creation. Other execution modes need an equivalent context.
* `MissionService.cancel` cancels mission requests but does not generally cancel the gate context's approvals. The DAG-only `_cancel_gate_task` path is not sufficient for external missions or approved-but-unconsumed rows.
* A pre-worker failure after gate commit can restore an approval while the mission is already terminal, leaving no usable resume path.

**Required correction:** persist approval IDs, binding hashes/definitions, assignment/fence IDs, and lifecycle transitions; make cancellation revoke all unconsumed approvals and make resume restore the exact parked state.

### F8 — Alternate plan/workflow/runtime adapters need an explicit policy decision

Sequential plans, DAG plans, mission-backed plans, workflows, and reasoning bridges mostly delegate to canonical task runtime, which is good. However:

* DAG delegation constructs `DelegatedStep` without `requires_approval`; sensitive tools rely on the nested canonical task's approval rather than the supervisor's mission/step gate.
* DAG generated execution uses `handles_approval` to bypass the supervisor gate, so the nested task approval is authoritative only for its own task/agent/arguments, not the outer mission identity.
* `ToolRegistry.execute` and arbitrary callback-based plan/workflow executors do not enforce permission or approval themselves.
* Plan revision/replan can change tool arguments or targets; the old approval must not carry over.

**Required correction:** make canonical runtime the only public tool-execution adapter, or add an equivalent governed adapter at every alternate boundary. Include plan/workflow/revision identity in the binding and test direct calls.

### F9 — Authorization and approval are distinct, but peer handoff access needs explicit coverage

`AuthorizationPolicy` maps execution routes to scopes and `require_operator` protects approval decisions/coordination. Agent `allowed_tools` remains a permission grant and is correctly not replaced by an approval. The peer conversation handoff route grants artifact read access using participant/artifact permissions, not an approval.

This is not automatically a tool-approval bypass because it sends a message rather than executing a delegated tool. Mission 2 must nevertheless specify whether handoff approval applies to this route; if it can lead to work or transfers access, it needs an approval lifecycle too.

## 5. Existing tests and missing Mission 2 coverage

Existing useful coverage includes:

* `tests/unit/test_multi_agent_approval_gate.py`: missing gate fail-closed, pending/resume, rejection, sequential duplicate check, audit decisions, and pre-worker release.
* `tests/unit/test_approval_atomicity.py`: competing decisions/consumption and terminal immutability for pending/decided rows.
* `tests/integration/test_approval_integrity.py`: repeated sensitive tool calls, exact arguments, single-use consumption, and history.
* `tests/integration/test_mission_http_process.py`: durable external-worker approval round trips and restart behavior.
* `tests/unit/test_mission_plan_bridge.py` and `tests/integration/test_dag_review.py`: plan/mission approval handoff and generated work.

Missing or insufficient for Mission 2:

* approved-but-expired consume/permission checks and approved revocation;
* mismatched agent/session/task ownership and direct `ApprovalService.request` calls;
* atomic duplicate pending creation under concurrent callers;
* unrestricted `release_unused` after real execution;
* coordinator HTTP and direct `coordinate_runtime` approval before dispatch/resume;
* exact mission/step/agent/tool/argument binding, including changed arguments and generated revisions;
* handoff/new-recipient and expired-assignment redispatch approval;
* direct assignment/dispatch/distributed-lease bypass attempts;
* post-restart approved and pending states for every execution mode;
* concurrent approval, cancellation, consumption, and mission cancellation;
* workflow/reasoning/sequential/DAG alternate routes and low-level registry/direct runtime calls;
* audit events tying decision, consumption, dispatch, rejection, expiry, and revocation to the exact binding.

## 6. Phase 2 target invariants

1. One authoritative approval policy and lifecycle is used by Supervisor, Scheduler, Worker, planning, workflow, and review/revision adapters.
2. No tool, worker dispatch, delegation, handoff, or mission resume can cause an external effect before a valid approval (or an explicitly documented non-approval policy decision).
3. Approval binding covers exact mission/coordination, step/round/revision, resolved agent, actual tool, and exact resolved arguments.
4. Approval is single-use at the invocation/dispatch commit point; continuation of the same fenced assignment is not a new invocation, but a new recipient or invocation requires a new approval.
5. Expired, revoked, rejected, consumed, invalid, mismatched, or missing approvals fail closed. Permission grants remain separate and never substitute for approval.
6. Pending and approved-but-unconsumed state survives restart; resume restores the exact mission/step/assignment state without repeating completed work.
7. Rejection, expiry, revocation, cancellation, and mismatches propagate to the mission/plan/workflow result and are auditable.
8. Direct runtime/store/distributed calls cannot bypass the same boundary; low-level primitives require a verified capability or are internal-only.

## 7. Phase 3/4 acceptance matrix

| Area | Required local evidence |
| --- | --- |
| Canonical tools | approval before every sensitive invocation; exact arguments; duplicates; expiry/revocation; rejection; restart/resume; concurrent decision/cancel/consume |
| Supervisor coordinate | HTTP and direct calls; pending before dispatch; approval then resume; rejection; changed tool/arguments/agent; no alternate route |
| Durable missions | operator and scheduler runs; post-restart pending/approved state; cancellation; assignment continuation versus new dispatch |
| External/distributed workers | simulated workers only; direct assignment/lease attempts; handoff/recipient approval; stale fence/lease rejection |
| Review/revision/research | generated round identity; revision arguments; independent reviewer approval; rejection propagation and resume |
| Plans/workflows/reasoning | sequential, DAG, mission, workflow, and reasoning direct/API routes; revision/replan invalidates old approvals |
| Authorization | agent grant without approval fails; approval without grant fails; wrong owner/scope/token/agent fails; no permission/approval conflation |
| Audit/docs | approval request/decision/consume/release/expiry/revocation/dispatch events; OpenAPI schemas; security/API/architecture docs and acceptance matrices |

All Phase 3 tests must use local simulated workers and no real provider credentials. Phase 4 will update `docs/SECURITY.md`, `docs/API.md`, `docs/ARCHITECTURE.md`, `docs/MULTI_AGENT_ACCEPTANCE.md`, `docs/MISSION6_ACCEPTANCE_MATRIX.md`, and the OpenAPI schemas as applicable.

## Phase 2 implementation and acceptance addendum (2026-12-18)

The findings above are the audit baseline, not a claim that those defects remain. The current
branch implements the following disposition. The implementation is delivered in a separate Mission
2 PR; no merge is performed by this document.

| Finding | Current disposition and evidence |
| --- | --- |
| F1 — coordinator lifecycle | **Closed for explicit gated steps.** `POST /v1/supervisor/coordinate` accepts `requires_approval`/`allowed_handoffs`, creates a durable coordination gate context, parks before worker creation, and resumes with the same `coordination_id`. Direct `coordinate_runtime` callers must supply the gate; missing gates still fail closed. HTTP SIGKILL/resume is covered by `test_crash_while_coordination_approval_is_pending_then_resume`; library resume/rejection is covered by the gate and Mission 2 lifecycle tests. |
| F2 — complete invocation binding | **Closed.** `approval_binding.py` binds coordination/mission, step, resolved agent, actual tool, payload, resolved arguments, and requester/session/task ownership. Exact lookup and assignment commit validate the complete document. Legacy `delegate:<capability>` rows and arguments remain readable/decidable, but an unbound row cannot authorize an invocation. |
| F3 — approved expiry and revocation | **Closed.** Pending and approved rows expire on read/evaluation and at consume/assignment boundaries; approved unconsumed rows can be revoked; task/mission cancellation closes pending and approved unconsumed rows. Consumed rows remain consumed after a refused release. |
| F4 — ownership, dedupe, and release | **Closed at the approval/dispatch boundary.** Request creation validates the owner tuple and atomically deduplicates identical pending rows. Canonical runtimes consume before registry execution. Delegation release requires the original token, and token/deadline predicates are checked in the atomic update; assignment commit clears the token. Attempt termination also invalidates both the in-memory and persistent release capability, so a completed, crashed, timed-out, or otherwise started attempt cannot later resurrect its consumed approval. The registry fail-closed guard remains: direct sensitive execution returns `approval_required` without an explicit execution capability. |
| F5 — handoff and re-dispatch | **Closed.** Only continuation of the same authorized assignment suppresses a new invocation check. Handoff, a new recipient, or idempotent re-dispatch after lease expiry requires a fresh exact approval; a retry after a started attempt likewise resets the prior commit state. Non-idempotent unknown outcomes are not automatically rerun. |
| F6 — direct store/distributed bypass | **Closed for the durable dispatch boundary.** `MissionRequestStore` requires stored definitions and exact approval metadata, including when using the database-only independent-worker fallback. Distributed lease/heartbeat/complete/fail recheck recipient, definition, payload, idempotency key, node binding, approval, and assignment lease. Missing definitions, tampering, unbound nodes, and lapsed assignments fail closed; superseded failure reports cannot mutate the assignment. |
| F7 — durable linkage and cancellation | **Closed for mission/coordination state.** Gate contexts and per-step approval ids are persisted, assignments carry the approval id/binding, and request/approval history links the exact binding digest. The historical empty `approval_ids` local was redundant: `states` restores and persists those ids. Cancellation closes unconsumed gate approvals and fences requests. |
| F8 — alternate adapters | **Canonical adapters use the shared approval service; trusted callbacks are a stated boundary.** Sequential, DAG/mission, workflow, reasoning, and model-proposal paths retain canonical runtime checks. Direct registered-tool execution requires the governed runtime capability. Arbitrary caller-supplied Python callbacks are trusted in-process host code, not an untrusted tool-approval API, and are not claimed to be approval-safe. |
| F9 — peer handoff classification | **Policy made explicit.** A peer conversation handoff sends a message and changes artifact grants under participant/artifact permissions; it does not execute a delegated tool. A mission-step handoff that causes a new worker invocation is subject to the exact approval gate when the step requires approval. Existing peer-collaboration permission tests and the Mission 2 new-recipient test cover the respective boundaries. |

### Acceptance evidence

- `tests/unit/test_mission2_approval_lifecycle.py`: owner mismatch, atomic pending dedupe,
  exact recipient/tool/payload binding, legacy-row denial, direct assignment authorization,
  coordinator runtime resume, handoff/new recipient, registry capability guard, expired
  re-dispatch, tampered/missing definitions, approved expiry/revocation, single-use and raced
  release, expired release, and binding-linked audit history. The supervisor retry regression
  also verifies that an idempotent crash cannot execute a replacement agent with the old
  recipient's approval, and that both old and new consumed approvals cannot be released after
  their attempts end.
- `tests/unit/test_distributed_dispatch.py` and `test_distributed_fencing.py`: independent
  store authorization, node/agent binding, stale fences/leases, tampered and unbound failure
  reports, and assignment-lease enforcement.
- `tests/integration/test_distributed_mission_process.py`: independent OS-process gated
  delivery and container-restart recovery.
- `tests/integration/test_mission_http_process.py`: pending coordination approval across
  SIGKILL/restart/resume, approved revocation, expiry, cancellation, and crash recovery.
- `tests/unit/test_approval_atomicity.py` and `tests/integration/test_approval_integrity.py`:
  competing decisions/consumption, terminal immutability, exact arguments, and one-time
  canonical tool invocation.

Documentation and OpenAPI now describe the coordinator gate, exact bindings, revocation/expiry,
operator routes, durable assignment authorization, and distributed fencing. The remaining
verification boundary is unchanged: no live-provider or production multi-host execution is
claimed, transport delivery is at-least-once rather than exactly-once, and the DAG-specific
SIGKILL boundary remains as documented in the acceptance matrices.

### Current integration verification (2026-12-18)

- Full unit suite: `2593 passed`, including the new migration-21 upgrade and durable
  checkpoint-approval regressions.
- Full integration suite: `153 passed, 19 skipped`; live-provider tests remained opt-in/skipped.
- Focused migration, approval-lifecycle, OpenAPI, and documentation checks: `180 passed`.
- Global checks: Ruff format clean for 296 files, Ruff lint clean, mypy clean for 161 source
  files, and `git diff --check` clean.
- The earlier `2554`/`152`/`2706` counts belong to the historical dirty snapshot and are not
  used as current integration evidence.
- Full-suite validation also exposed and fixed two scheduling races: decision runs now claim
  distinct agents when multiple specialists/voter clusters are required (including across
  separate DAG delegation calls), and mission creation now commits the mission row, step
  definitions, and schedule enqueue atomically so the scheduler sweep cannot race the insert.
  Pending/waiting assignments remain resumable on their existing authorized workers. A final
  approval audit also closed the failover gap where a consumed approval could remain attached
  to a started attempt: retries now require a fresh exact recipient binding, and attempt
  termination retires the release token in memory and SQLite.

The final commands were run from the isolated candidate worktree with an offline virtual
environment; no live-provider execution, production multi-host verification, blanket SIGKILL
exactly-once execution, or exactly-once external-side-effect claim is made.
