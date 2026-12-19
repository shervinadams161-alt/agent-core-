# Recovery — Operator Runbook

Companion to [`RECOVERY.md`](RECOVERY.md), which defines the guarantees. This page says
what to do. Explicit reconciliation and resume use the Python store API; there is no HTTP
route for those operations. A configured scheduler can advance missions and perform
retention and stale-reservation sweeps automatically.

## 1. Mission states

| Status | Meaning | Operator action |
|---|---|---|
| `active` | Running, or parked waiting on an approval or clarification | Resume when ready |
| `needs_reconciliation` | A step's external outcome is unknown | Reconcile every uncertain step, then resume |
| `completed` / `failed` / `cancelled` | Terminal | None. Eligible for prune |

## 2. Reconciling an uncertain step

Find the step: the mission's `results` contain an entry with `error_code = unknown_outcome`.
Check the external system yourself. Then choose:

```python
from agent_core.multi_agent.durable import MissionStore

store = MissionStore(db)
store.reconcile_step(
    "<mission_id>", "<step_id>",
    resolution="succeeded",          # or "failed", or "rerun" (idempotent steps only)
    output="verified: order 123 exists in the ledger",   # required for "succeeded"
    actor="ops-<your-name>",         # recorded in the recovery history
)
```

Rules:
* `succeeded`: use only when you have verified the effect happened. The output you pass
  becomes the step's result.
* `failed`: use when you have verified the effect did **not** happen.
* `rerun`: refused unless the step is idempotent. Use it only when the worker honours the
  idempotency key (`idem_…`).
* If you cannot verify the outcome, leave the step uncertain. Do not guess.

When the last uncertain step is reconciled, the mission returns to `active`.

## 3. Resuming

```python
report = supervisor.coordinate(steps, executor, resume_mission_id="<mission_id>")
```

The resume will:
* keep finished results and not re-run them;
* re-run started idempotent steps under their stable key;
* refuse, with `ConflictError`, if a checkpointed artifact is missing or corrupt. The
  refusal is recorded in the history. Investigate before retrying;
* refuse a checkpoint older than `AGENT_CORE_MISSION_RESUME_MAX_AGE_SECONDS`, when that is
  set (`CheckpointExpiredError`).

## 4. Investigating a refusal

```python
for event in store.recovery_history("<mission_id>"):
    print(event["seq"], event["action"], event["actor"], event["detail"])
```

`artifact_reference_failed` identifies the artifact id and the reason (`missing` or
`integrity`). `CheckpointIntegrityError` means the stored checkpoint failed its checksum or
its structure check. Do not edit checkpoints by hand. Start a new mission, or restore the
database from backup.

## 5. Stale budget reservations

A reservation left in `reserved` by a process that died never settles. Sweep it:

```python
from agent_core.providers.intelligence import BudgetLedger
changed = ledger.quarantine_stale_reservations(older_than_seconds=900)
```

The sweep marks each such row `uncertain`. An uncertain reservation **stays charged**. It is
never released automatically, because the provider call may have completed. Release one
only after you have confirmed with the provider that no charge occurred. A running mission
scheduler performs this sweep on each tick when a ledger is configured; otherwise run it
explicitly when you restart a service.

## 6. Retention

`MissionStore.prune(updated_before=…, limit=…)` removes terminal missions, their
checkpoints and their recovery history. It never removes a `needs_reconciliation` or
`active` mission. The configured CLI scheduler calls it every 30 ticks when retention is
set (30 days by default); library-only configurations can leave it disabled. Review this
automatic deletion policy before deployment.

## 7. Configuration

| Variable | Default | Effect |
|---|---|---|
| `AGENT_CORE_MISSION_RESUME_MAX_AGE_SECONDS` | unset | Refuse resume from a checkpoint older than this |

## 8. Checklist after an unplanned restart

1. List missions in `active` or `needs_reconciliation` (query `coordination_missions`).
2. For each `needs_reconciliation`, verify each uncertain step against the external system
   and reconcile it (§2).
3. Run the stale-reservation sweep (§5) and review any budget it marks uncertain.
4. Resume each mission (§3). Read the recovery history for any refusal (§4).
