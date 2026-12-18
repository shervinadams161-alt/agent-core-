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
| GET | `/v1/approvals?status=pending` | bearer | working (existing) |
| POST | `/v1/approvals/{id}/decision` | operator key | working (existing) |
| GET | `/v1/approvals/{id}/history` | bearer with `tasks:read` (ownership checked) | working |
| POST | `/v1/approvals/{id}/cancel` | operator key | working |
| POST | `/v1/approvals/expire` | operator key | working |

`POST /v1/supervisor/coordinate` is unchanged. It still runs steps on the local task
runtime and has **no approval gate**: approval-gated steps are refused there. Use
`/v1/missions` for approval-gated or external-worker work.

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
  Each approval is single-use: consumed at dispatch, and a resumed step does not consume
  or check it again. Expired, rejected, or cancelled approvals fail the step.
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
| Assignment lease expired, idempotent step | step fails with `assignment_expired` |
| Assignment lease expired, non-idempotent step | step fails with `unknown_outcome`. It is never re-dispatched automatically |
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

## 7. Evidence

- Simulated (in-process, real SQLite and container): request state machine, correlation
  replay and conflict, handoff loop and recipient rules, approval cancel and history,
  request expiry (`tests/unit/test_mission_external_workers.py`); schema and append-only
  triggers (`tests/unit/test_mission_migrations.py`).
- Process level (real child processes and real sockets): `tests/integration/test_mission_http_process.py`. Every test starts
  `python -m agent_core serve` in a child process. Crash tests use SIGKILL. Nothing in
  these tests calls Python methods directly.

## 8. Limitations

- **Manual advancement.** Nothing runs missions in the background. Workers must poll
  `assignment`, and an operator (or client) must call `run` to apply reports, answers,
  and approvals. There is no automatic resume after a crash; the next `run` does it.
- **Single process, single SQLite file.** Concurrent `run` calls on the same mission are
  not tested. Every state change is a compare-and-swap, so a conflicting write is refused
  rather than applied twice, but this is not a distributed deployment.
- **Leases, not heartbeats.** An assignment expires `AGENT_CORE_MISSION_REQUEST_TTL_SECONDS`
  (default 3600) after it was opened. Renewal is not implemented, so a long-running worker
  must finish within that window.
- **Idempotent expiry is not retried.** An expired idempotent assignment fails the step.
  It is not re-dispatched, so a second worker is never started automatically.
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
