# Lifecycle state machines

Transitions are declared as immutable data in `agent_core/lifecycle/machines.py`
and enforced by `StateMachine.require(current, target)`, which raises
`InvalidTransitionError` (HTTP 409, code `invalid_transition`) with the
current state and allowed targets in `details`.

Rules that apply to all three machines:

- **No self-transitions** — a no-op transition is rejected.
- **No transitions out of terminal states**, except where noted (`agent`
  `failed → ready` is an explicit operator recovery).
- **Invalid transitions never mutate state and are never recorded as
  transitions.** State and history stay consistent.
- **Every accepted transition** on a task is appended to `task_transitions`
  (with actor, reason, trace id, timestamp) and emits `task.status_changed`.

## Agent

States: `registered`, `ready`, `busy`, `suspended`, `failed`, `archived`.

| From | Allowed to | Notes |
|---|---|---|
| `registered` | `ready`, `suspended`, `failed`, `archived` | registration auto-transitions to `ready` unless `activate=false` |
| `ready` | `busy`, `suspended`, `failed`, `archived` | runtime sets `busy` while executing a task |
| `busy` | `ready`, `failed`, `suspended` | runtime returns to `ready` after terminal task |
| `suspended` | `ready`, `archived` | suspended agents cannot open sessions or create tasks |
| `failed` | `ready`, `archived` | `ready` is an explicit operator recovery |
| `archived` | — | terminal: no permission changes, no sessions, no tasks |

## Session

States: `created`, `active`, `idle`, `closed`, `failed`.

| From | Allowed to | Notes |
|---|---|---|
| `created` | `active`, `closed`, `failed` | `created → idle` is invalid |
| `active` | `idle`, `closed`, `failed` | |
| `idle` | `active`, `closed`, `failed` | |
| `closed` | — | terminal; `ended_at` set |
| `failed` | — | terminal; `ended_at` set |

Closed/failed sessions cannot receive new tasks (`409 conflict`).

## Task

States: `created`, `queued`, `running`, `waiting_approval`, `succeeded`,
`failed`, `cancelled`, `timed_out`.

| From | Allowed to | Notes |
|---|---|---|
| `created` | `queued`, `cancelled` | task creation records the `created` transition (from `null`) |
| `queued` | `running`, `cancelled`, `waiting_approval` | `running` is set by the atomic claim (`UPDATE … WHERE status='queued'`) |
| `running` | `waiting_approval`, `succeeded`, `failed`, `cancelled`, `timed_out` | |
| `waiting_approval` | `running`, `cancelled`, `failed` | `running` on resume after an approval decision |
| `succeeded` | — | terminal |
| `failed` | — | terminal; `error = {code, message}` |
| `cancelled` | — | terminal; pending approvals are cancelled |
| `timed_out` | — | terminal (reserved; no wall-clock timeout enforced in Phase 1) |

### Task execution sequence (happy path)

```
null ──create──▶ created ──enqueue──▶ queued ──claim──▶ running ──all steps ok──▶ succeeded
```

### Task execution sequence (sensitive tool)

```
created ▶ queued ▶ running ▶ waiting_approval ──approved+resume──▶ running ▶ succeeded
                                       └────rejected+resume────▶ running ▶ failed (permission_denied)
```

### Duplicate-execution prevention

- The claim is a single conditional SQL statement:
  `UPDATE tasks SET status='running' WHERE id=? AND status='queued'`.
  Only one caller can win; others receive `DuplicateExecutionError`
  (HTTP 409, code `duplicate_execution`).
- Executing a terminal task → `duplicate_execution`.
- Executing a `running` task owned by another worker → `duplicate_execution`.
- Executing/repeating a `waiting_approval` task is idempotent: it reports the
  same pending approval instead of requesting a second one.
- In-process, each task id has a lock so two threads cannot interleave steps.
- Resuming a task that is not `waiting_approval` → `duplicate_execution`.

### Failure handling

| Failure | Task result |
|---|---|
| tool not registered | `failed`, `error.code = tool_not_found` |
| tool not granted (default-deny) | `failed`, `error.code = permission_denied`; a denial `ToolExecution` row and `tool.denied` event are recorded |
| approval rejected / expired / cancelled / consumed | `failed`, `error.code = permission_denied` |
| tool ran and failed (ToolError) | `failed`, `error.code = <tool error code>` (e.g. `division_by_zero`) |
| tool arguments invalid | `failed`, `error.code = invalid_arguments` |
| tool raised an unexpected exception | `failed`, `error.code = internal_tool_error` (exception message never stored) |
| agent paused/suspended before a step | `failed`, `error.code = agent_unavailable` |
| tool budget exceeded | `failed`, `error.code = tool_budget_exceeded` |
| unexpected runtime exception | `failed`, `error.code = runtime_error`; logged server-side; agent released |
| planner corrupted after creation | `failed`, `error.code = invalid_task_plan` |

In all terminal cases the agent is returned from `busy` to `ready` (unless it
was suspended, in which case its state is left alone).

## Approvals

Approval states: `pending`, `approved`, `rejected`, `expired`, `cancelled`,
`consumed`.

- Pending approvals expire lazily when read, decided or evaluated
  (`now >= expires_at` → `expired`).
- Only an operator (API: `X-Operator-Key`) can decide an approval.
- An approval is scoped to one task, one tool, and single-use: after a
  successful sensitive execution it becomes `consumed` and cannot authorize a
  second call. A second sensitive step in the same task requires a new
  approval.
- Cancelling a task cancels its pending approvals.
