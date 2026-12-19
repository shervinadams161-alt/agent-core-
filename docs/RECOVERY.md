# Mission Checkpoint, Crash Recovery and Durable Resume — Contract

Status: implemented on PR #8 (Mission 4). This document states what the code guarantees,
what the tests exercise, and what it does **not** guarantee. For operators see
[`RECOVERY_OPERATIONS.md`](RECOVERY_OPERATIONS.md). For the mission model see
[`MULTI_AGENT_ARCHITECTURE.md`](MULTI_AGENT_ARCHITECTURE.md).

## 1. Scope

Recovery covers a coordination (a mission) run by `SupervisorAgent` with a configured
`MissionStore`. Each mission id equals its coordination id.

## 2. Checkpoint contract (schema version 2)

Each checkpoint is an append-only row in `coordination_checkpoints`:
`checkpoint_id`, `mission_id`, `seq`, `mission_version`, `payload_json`,
`payload_sha256`, `created_at`. `payload_json` is canonical JSON of
`{"state": …, "status": …}`. `payload_sha256` is the SHA-256 of that exact text.

`state` (schema v2) contains:

| Field | Content |
|---|---|
| `schema_version` | `2` (current). `1` (no field) is still read |
| `step_ids` | Unique step ids |
| `graph` | Per step: `depends_on`, `idempotent`, `requires_approval`, `required_capability` |
| `results` | Per finished step: a serialized `DelegationResult` |
| `started` | Steps whose intent was committed before dispatch |
| `usage` | Delegations and attempts spent (restores the budget) |
| `answers` | Clarification answers |
| `assignments`, `approvals` | Current agent and approval id per step; restored on resume and keyed by known step ids |
| `handoffs`, `artifact_refs` | Reserved for per-step handoff/artifact metadata |
| `recovery` | `reconciliations`: step id → resolution |

Limits: a mission state is at most 256 KiB (`MAX_STATE_BYTES`).

### Validation on every read
`_verified` runs on every checkpoint read and raises `CheckpointIntegrityError` when:
the checksum does not match; the JSON is invalid or not an object; or, for a state with
`schema_version`, the structure is wrong. Structural checks cover unknown or duplicate
steps, results for unknown steps, malformed result fields, an unknown delegation state,
graph dependencies that point at unknown steps, a `graph` that does not match `step_ids`,
malformed artifact id lists, and negative or non-integer usage. Unversioned generic state
(used by the mission store directly) is checked for checksum and JSON only.

Resume also requires that the checkpoint's `step_ids` equal the stored mission's
`step_ids` (`CheckpointIntegrityError` otherwise).

### Freshness
`MissionStore(resume_max_age_seconds=…)` makes resume refuse a checkpoint older than the
window (`CheckpointExpiredError`). It is controlled by
`AGENT_CORE_MISSION_RESUME_MAX_AGE_SECONDS`. It is **unset by default**, so resume is
unrestricted unless an operator sets it.

## 3. Recovery decisions

`agent_core/multi_agent/recovery.py:plan_recovery` decides from persisted state only:

| Persisted state | Action | Re-executed? |
|---|---|---|
| Finished result (not `WAITING`, not `dependency_uncertain`) | `KEEP` | No |
| Result with `error_code = unknown_outcome` | `RECONCILE` | Only by an operator |
| Started, no result, idempotent | `RERUN` | Yes, same idempotency key |
| Started, no result, not idempotent | `RECONCILE` | **No** |
| Not started | `RUN` | Yes (first time) |

Rule: a started non-idempotent step whose outcome is unknown is never repeated
automatically.

### Idempotency keys
`idempotency_key(coordination_id, step_id)` returns `idem_` plus 32 hex characters of
SHA-256. It is stable across attempts, failover and restarts. The supervisor sends it in
the executor payload **only for idempotent steps**. Whether a worker honours it is the
worker's responsibility. Nothing in this repository proves an external system dedupes on it.

### Worker crash classification
`WorkerCrashedError` is classified apart from `worker_error`:
* idempotent step: the attempt fails over to another worker, with the same key;
* non-idempotent step: the step becomes terminal with `unknown_outcome` and
  `side_effects_possible=True`, and recovery reconciles it.

Unclassified exceptions remain `worker_error` and are never failed over. Only
`PreExecutionError` (no work done) is failover-safe without an idempotency key.

## 4. Uncertain outcomes and reconciliation

* A mission that finishes with an `unknown_outcome` step ends as
  **`needs_reconciliation`**. This is not terminal. It is not `failed`.
* A `needs_reconciliation` mission **cannot be resumed** (`ConflictError`) until every
  uncertain step is reconciled.
* Dependents of an uncertain step are recorded as `dependency_uncertain`. This is not a
  final result. It is dropped on the next resume, so a reconciled dependency lets them run.
* `MissionStore.reconcile_step(mission_id, step_id, resolution=…, output=…, actor=…)`:
  - `succeeded` requires non-empty verified `output` (≤ 64 KiB). The result keeps
    `side_effects_possible=True`.
  - `failed` records the step as failed and does not retry it.
  - `rerun` is refused for non-idempotent steps (`ValidationError`). For idempotent steps
    it drops the stored outcome so the next resume repeats the step.
  - The state, its checkpoint and the audit event are committed in one transaction, using
    compare-and-swap on the mission version. When no uncertain step remains, the mission
    returns to `active`.

Reconciliation is available on the store API only. **No HTTP route exists.**

## 5. Recovery history

`coordination_recovery_events` (migration 14) is an append-only table with
`(mission_id, seq)` unique. Recorded actions:

* `resumed` — a resume began, with the number of restored steps;
* `artifact_reference_failed` — a checkpointed artifact could not be verified;
* `reconciled` — an operator resolved a step (includes `actor`).

Rows are deleted only with their mission by `MissionStore.prune`.

## 6. Artifact references

On resume every artifact id in the checkpoint is verified by the artifact store
(existence, and hash for the bytes). A missing or corrupt artifact raises
`ConflictError`, is recorded as `artifact_reference_failed`, and **refuses the resume**. If
the checkpoint has references and no artifact store is configured, the resume is refused
too (fail closed).

## 7. Budget and approvals

* Budget: the `coordination` budget counters (`delegations`, `attempts`) are restored from
  the checkpoint. Provider ledger reservations are not released automatically; see §8.
* Approvals: an approval is consumed at dispatch, and its id is restored into per-step
  checkpoint state under `approvals`. Consumption/release has in-process coverage
  (`tests/unit/test_multi_agent_approval_gate.py`), pending approval has a real
  crash/restart HTTP test (`tests/integration/test_mission_http_process.py`), and the
  checkpoint contents have a focused regression. This does not claim every possible
  crash point or exactly-once external effect.

## 8. Stale budget reservations

`BudgetLedger.quarantine_stale_reservations(older_than_seconds=…)` converts `reserved`
rows older than the threshold to `uncertain`. An uncertain reservation **stays charged**.
It is never released automatically, because the provider call may have completed. When the
configured mission scheduler is running, each `tick()` calls this sweep when a budget ledger
is configured; library-only users and operators can also call it explicitly.

## 9. Testing (labelled)

**Process-level, executed for real** — `tests/integration/test_mission_recovery_process.py`
(child processes, `os._exit(9)` mid-step, a second process resumes from the same SQLite file):
worker process crash with a non-idempotent step; supervisor restart with an idempotent
step; repeated recovery and recovery history; corrupt checkpoint refused; expired
checkpoint refused in a fresh process; missing artifact reference refuses resume; stranded
budget reservation survives a crash and stays charged; operator reconciles across
processes and resume completes; `rerun` of a non-idempotent step refused across processes.

**Simulated, in-process** — `tests/unit/test_mission_recovery_contracts.py`: validation
rules, planning, reconciliation rules, freshness, stored-bad-graph detection, history
ordering, and a regression test that reconciliation is checkpointed.

Mutation check performed: removing the checkpoint from `reconcile_step` makes both the
simulated regression test and the process reconciliation test fail.

## 10. Limitations (not guaranteed)

* **No external exactly-once.** An idempotency key is sent, but a worker or external
  system must honour it. Without that, a retried idempotent step can still duplicate an
  effect. Nothing in this codebase verifies external dedupe.
* **Crash points are coarse.** Process tests kill the process at a step boundary inside a
  worker. They do not inject a kill between every individual SQLite write. The store's
  writes are transactional, so a partial write is not expected, but this is not proven
  exhaustively.
* **Storage interruption** is not simulated at the filesystem or network layer. Atomicity
  relies on SQLite transactions (WAL mode, single connection).
* **Freshness is off by default.** Expired-checkpoint refusal exists but is opt-in.
* **Scheduler behavior depends on startup.** The CLI starts `MissionScheduler` by default;
  library-only `SchedulerConfig` leaves retention disabled unless configured. A running
  scheduler sweeps stale reservations each tick and prunes terminal missions every 30 ticks
  when retention is set. There is no HTTP reconciliation or resume route; operators use the
  store API for explicit reconciliation.
* **Approvals are checkpointed per step** (see §7), but crash coverage is not exhaustive.
* **Single process.** SQLite with one connection; no multi-node coordination.
