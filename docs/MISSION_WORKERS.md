# External-worker missions, clarifications, handoffs, and approvals (Mission 5)

Status: **implemented over HTTP and tested against a real server process**
(`tests/integration/test_mission_http_process.py`). Scope limits are listed in
[§8](#8-limitations). The endpoint reference is in [`API.md`](API.md#missions-and-worker-reports-mission-5).

## 1. Model

- Workers are **external**. They register as agents with `capabilities`, hold a scoped
  token with the `mission:work` scope, and report over authenticated HTTP.
- The Supervisor **never runs a worker's tool** in this path. `dispatch` records an
  assignment in the durable table `mission_requests`, parks the step as `WAITING`, and
  returns. A later run applies what workers reported.
- Assignments, clarifications, and handoffs share `mission_requests`. Every state change
  is a compare-and-swap on `(request_id, version, state)` and appends one row to
  `mission_request_events` in the same transaction (append-only history).
- The Supervisor applies answers and handoffs **only inside `run`**, so mission state is
  written from one place.

- **Schema (migration 15).** `mission_requests` (one row per assignment, clarification, or
  handoff, with `version` for compare-and-swap), `mission_request_events` (append-only,
  enforced by triggers: UPDATE is always refused, DELETE only for requests marked by
  retention in `mission_history_purge`), `mission_steps` (step definitions, so a worker
  request can be checked against `allowed_handoffs`), and `mission_gate_contexts`.

## 2. Lifecycles

### 2.1 Mission step

```mermaid
stateDiagram-v2
    [*] --> Ready: dependencies succeeded
    Ready --> ApprovalPending: requires_approval, no approval yet
    ApprovalPending --> Ready: operator approves (POST /v1/approvals/{id}/decision)
    ApprovalPending --> Failed: rejected, cancelled, or expired (approval_denied)
    Ready --> Assigned: run dispatches; assignment open (approval consumed here)
    Assigned --> Waiting: worker asks a clarification
    Waiting --> Assigned: operator answers, next run delivers the answer
    Assigned --> Handoff: worker requests an allowed capability
    Handoff --> Assigned: next run, Supervisor picks recipient; new assignment open
    Assigned --> Succeeded: worker reports succeeded (applied on next run)
    Assigned --> Failed: worker reports failed (worker_reported_failure)
    Assigned --> Failed: lease expired (unknown_outcome if not idempotent)
    Assigned --> Failed: mission cancelled (assignment_cancelled)
    Succeeded --> [*]
    Failed --> [*]
```

### 2.2 Request (`mission_requests`)

```mermaid
stateDiagram-v2
    state "assignment" as A {
        [*] --> a_open
        a_open --> a_completed: worker result succeeded
        a_open --> a_failed: worker result failed
        a_open --> a_handed_off: supervisor assigns a recipient
        a_open --> a_expired: lease past expires_at
        a_open --> a_cancelled: mission cancel
    }
    state "clarification" as C {
        [*] --> c_open
        c_open --> c_answered: operator answer
        c_answered --> c_delivered: next run attaches answer to assignment
        c_open --> c_expired: deadline
        c_open --> c_cancelled
        c_answered --> c_cancelled
    }
    state "handoff" as H {
        [*] --> h_open
        h_open --> h_accepted: supervisor accepts on run
        h_accepted --> h_assigned: recipient chosen and assignment opened
        h_open --> h_expired: deadline
        h_open --> h_cancelled
        h_accepted --> h_cancelled: no recipient, or mission cancel
    }
```

### 2.3 Approval (`approvals`)

```mermaid
stateDiagram-v2
    [*] --> pending: gate.check creates it
    pending --> approved: decision approve (operator)
    pending --> rejected: decision reject (operator)
    pending --> cancelled: POST /v1/approvals/{id}/cancel
    pending --> expired: deadline (lazy on read/decide, or POST /v1/approvals/expire)
    approved --> consumed: dispatch commits it (single use)
    consumed --> approved: released when the worker never started
```

Every winning transition emits an `approval.state_changed` event, so
`GET /v1/approvals/{id}/history` shows the full history.

### 2.4 Sequence: one clarification and one approval

```mermaid
sequenceDiagram
    participant Op as Operator
    participant API as HTTP API
    participant Sup as Supervisor (run)
    participant DB as SQLite
    participant W as Worker (agent token)
    Op->>API: POST /v1/missions (steps)
    API->>DB: mission + mission_steps
    Op->>API: POST /v1/missions/{id}/run
    API->>Sup: coordinate(resume=mission)
    Sup->>DB: open assignment(a) for W, step WAITING
    W->>API: GET .../steps/a/assignment
    W->>API: POST .../steps/a/clarifications (correlation_id)
    API->>DB: clarification open
    Op->>API: POST .../requests/{rid}/answer
    API->>DB: clarification answered
    Op->>API: POST /v1/missions/{id}/run
    Sup->>DB: deliver answer into assignment (one transaction)
    W->>API: POST .../steps/a/result (correlation_id, succeeded)
    API->>DB: assignment completed
    Op->>API: POST /v1/missions/{id}/run
    Sup->>DB: step a succeeded; step b hits approval gate: pending
    Op->>API: POST /v1/approvals/{aid}/decision (approve)
    Op->>API: POST /v1/missions/{id}/run
    Sup->>DB: consume approval, open assignment(b)
```

## 3. Endpoints

| Method | Path | Auth | Status |
|---|---|---|---|
| POST | `/v1/missions` | operator key | working |
| GET | `/v1/missions/{mission_id}` | operator key | working |
| POST | `/v1/missions/{mission_id}/run` | operator key | working |
| POST | `/v1/missions/{mission_id}/cancel` | operator key | working |
| GET | `/v1/missions/{mission_id}/requests?kind=` | operator key | working |
| GET | `/v1/missions/{mission_id}/requests/{request_id}/history` | operator key | working |
| POST | `/v1/missions/{mission_id}/requests/{request_id}/answer` | operator key | working |
| POST | `/v1/missions/{mission_id}/requests/{request_id}/cancel` | operator key | working |
| GET | `/v1/missions/{mission_id}/steps/{step_id}/assignment` | worker token (`mission:work`), assigned agent only | working |
| POST | `/v1/missions/{mission_id}/steps/{step_id}/result` | worker token, assigned agent only | working |
| POST | `/v1/missions/{mission_id}/steps/{step_id}/clarifications` | worker token, assigned agent only | working |
| POST | `/v1/missions/{mission_id}/steps/{step_id}/handoffs` | worker token, assigned agent only | working |
| POST | `/v1/missions/{mission_id}/steps/{step_id}/heartbeat` | worker token, assigned agent only | working |
| GET | `/v1/mission-scheduler` | operator key | working |
| GET | `/v1/approvals?status=pending` | bearer | working (existing) |
| POST | `/v1/approvals/{id}/decision` | operator key | working (existing) |
| GET | `/v1/approvals/{id}/history` | bearer with `tasks:read` (ownership checked) | working |
| POST | `/v1/approvals/{id}/cancel` | operator key | working |
| POST | `/v1/approvals/{id}/revoke` | operator key | working |
| POST | `/v1/approvals/expire` | operator key | working |

`POST /v1/supervisor/coordinate` runs steps on the local canonical task runtime and now
supports explicit `requires_approval` steps with a durable coordination gate. Repeat the
request with the same `coordination_id` to resume after a decision. Use `/v1/missions` for
external-worker work and its clarification/handoff routes.

## 4. Security model

- **Authentication.** Every request needs a bearer token. Operator actions also need
  `X-Operator-Key`. Worker actions need an agent token from `POST /v1/tokens`, issued by
  the operator with `scopes: ["mission:work"]` and a bounded `ttl_seconds`.
- **Worker identity.** A worker acts only on steps whose **current open assignment** names
  its agent id. Any other agent, including one that held the step before a handoff, gets
  `403 permission_denied`. Static-token callers are refused on worker routes.
- **Default-deny handoffs.** A step lists `allowed_handoffs` (capabilities). A worker may
  name only one of those capabilities. It may not name an agent. The Supervisor chooses
  the recipient from the registry, excluding every agent that has held the step. Loops are
  refused: a capability already used for the step, a hop limit (3), and the
  held-agent check.
- **Approvals fail closed.** An approval-gated step with no gate context is refused.
  Each approval is single-use: consumed at dispatch, and continuation of the same authorized
  assignment does not consume or check it again. A new recipient or invocation needs a fresh
  exact approval. Expired, rejected, cancelled, revoked, or mismatched approvals fail the step.
- **Correlation IDs.** Worker mutations require `correlation_id` (1–128 characters of
  `A-Z a-z 0-9 . _ : -`). A retry with the same body returns the original record with
  `replayed: true`. The same ID with a different body returns `409 conflict`. The
  `(mission, correlation_id)` pair is unique.
- **Output limits.** A result's `output` is at most 64 KiB. `answer` is at most 2000
  characters, `question` 1000, `reason` 500.
- **Scope on sensitive reads.** Worker responses include only the caller's own assignment
  and clarification answer. Other agents' payloads are never returned, and `output` is
  stripped from the public request view.

## 5. Failure semantics

| Situation | Result |
|---|---|
| Worker reports a result for a step that is not assigned to it | `403`, nothing changes |
| Duplicate result or clarification (same ID and body) | `200`, `replayed: true`, nothing applied twice |
| Same correlation ID, different body | `409` |
| Result while a clarification or handoff is open | `409` |
| Clarification answered after its deadline | `409`; the clarification is `expired` |
| Assignment lease expired, idempotent step, another capable worker free | re-dispatched to that worker after a backoff, up to `AGENT_CORE_MISSION_MAX_REDISPATCH` times |
| Assignment lease expired, idempotent step, no other worker, or re-dispatch limit reached | step fails with `assignment_expired`. It is never re-dispatched to the lapsed worker |
| Assignment lease expired, non-idempotent step | step fails with `unknown_outcome`. It is never re-dispatched automatically |
| Scheduler advances a mission while an operator calls `run` | the second writer's compare-and-swap is retried against the fresh row (up to 3 attempts), not returned as `409` |
| Scheduler process dies mid-advance | its claim lease (`AGENT_CORE_MISSION_CLAIM_LEASE_SECONDS`) expires; another scheduler takes the mission over and records `claim_taken_over` |
| Advance keeps failing | backoff, then quarantine after `AGENT_CORE_MISSION_MAX_ATTEMPTS`; a new event re-arms the mission |
| Approval expired or late decision | `409 approval_expired`; step fails with `approval_denied` on the next run |
| Duplicate approval decision, or cancel after decision | `409` |
| Mission cancelled | open requests cancelled; further run or report refused with `409` |
| Process crash while waiting (clarification, approval, or assignment) | state is in SQLite; the next run continues it. A new assignment is not created |
| Handoff with no registered recipient | step fails with `handoff_no_recipient` |

## 6. Restarts

Restart tests kill the server process with SIGKILL and start a new process on the same
SQLite file. The verified cases are:

1. crash while a clarification is open: restart, answer, run, result, succeeded;
2. crash while an approval is pending: restart, approve, run, dispatched;
3. crash after dispatch: restart, run, the same assignment is reused (no second assignment), result, succeeded.

A restarted service also resumes eligible missions without an operator call: the scheduler
claims every active mission that is due, and a mission with no schedule row is scheduled again.

## 7. Evidence

- Simulated (in-process, real SQLite and container): request state machine, correlation
  replay and conflict, handoff loop and recipient rules, approval cancel and history,
  request expiry (`tests/unit/test_mission_external_workers.py`); schema and append-only
  triggers (`tests/unit/test_mission_migrations.py`).
- Scheduler (simulated, manual clock): claims, takeover of a dead owner's claim, lease expiry,
  idempotent redispatch and fail-closed expiry, duplicate results, prune never touching active
  missions (`tests/unit/test_mission_scheduler.py`).
- Scheduler (process level): a result completes a mission with no `run`; a SIGKILLed service
  resumes its mission; SIGTERM exits with status 0 (`tests/integration/test_mission_scheduler_process.py`).
- Process level (real child processes and real sockets): `tests/integration/test_mission_http_process.py`. Every test starts
  `python -m agent_core serve` in a child process. Crash tests use SIGKILL. Nothing in
  these tests calls Python methods directly.

## 8. Limitations

- **Scheduler is per process, and all instances share one SQLite file.** `serve` starts the
  scheduler when `AGENT_CORE_MISSION_SCHEDULER_ENABLED` is true (the default). Several processes
  may run it: each due mission is claimed by compare-and-swap on a claim token, and a claim whose
  owner died expires and is taken over. This is not a distributed deployment. A deployment across
  hosts needs a shared database that this release does not provide.
- **A lapsed worker cannot commit a result.** Once an assignment's lease has passed, the worker's
  result is refused with `conflict` (`reason: lease_lapsed`), even before the lease sweep has moved
  the assignment to `expired`. Previously the result was accepted until the sweep ran. A worker
  that missed its window must not act on the step, and the mission does not record its output.
- **Distributed delivery to nodes is optional.** With `AGENT_CORE_DISTRIBUTED_DISPATCH_ENABLED`,
  assignments are also delivered through the transport. The assignment is still the source of
  truth. See [DISTRIBUTED_TRANSPORT.md](DISTRIBUTED_TRANSPORT.md) for the guarantees and the
  limits of the local adapter.
- **Exactly-once external side effects are not promised.** A lapsed idempotent assignment is
  re-dispatched with the same idempotency key. That is safe only when the worker enforces the key
  on its side. Nothing in this service can make a worker that ignores the key idempotent.
  A lapsed non-idempotent assignment is never re-dispatched; it goes to reconciliation.
- **Leases are renewed by heartbeat.** A worker renews with `POST .../heartbeat`. A worker that
  stops heartbeating loses its assignment after `AGENT_CORE_MISSION_WORKER_LEASE_SECONDS`
  (default 60). Heartbeats only renew the lease; they do not prove that work is progressing.
- **Re-dispatch needs a second capable worker.** With no other free worker, an idempotent step
  fails with `assignment_expired`. It is never sent back to the worker whose lease lapsed.
- **Backpressure is a count, not a queue.** Creating a mission is refused with `409` once
  `AGENT_CORE_MISSION_MAX_ACTIVE` missions are active. Priority orders the scheduler's claims;
  it does not preempt a mission that is running.
- **Budget reservations are quarantined, not released.** A reservation older than
  `AGENT_CORE_BUDGET_RESERVATION_STALE_SECONDS` stays charged until an operator reconciles it.
  Nothing releases it automatically, because the external cost may already have been incurred.
  `GET /v1/mission-scheduler` reports the count so an operator can see it.
- **`failed_steps` includes waiting steps** (inherited from `coordinate`). Use `waiting_steps`
  and each step's `state` to tell them apart.
- **Handoff capacity is not reserved.** A recipient is chosen by free slot at handoff time.
  Its slot is not held until its assignment starts, so the recipient may become busy later.
  The step then waits. It does not fail.
- **Hop limit is fixed** at 3 per step and is not configurable through the environment.
- **No artifact exchange over these endpoints.** Handoff context transfer is the step
  payload plus the clarification answer. Artifact references are not carried yet.
- **Approval context per mission.** Each approval-gated mission gets a `mission-gate-*`
  agent, session, and task, created when the mission is created. These are internal records.
