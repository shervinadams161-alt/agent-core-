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

### Session expiry (Phase 3)

A session may carry an absolute deadline (`expires_at`, set from
`ttl_seconds` / `expires_at` on creation or `AGENT_CORE_SESSION_TTL_SECONDS`).
Expiry is evaluated, not scheduled:

* `SessionService.expire_due(now)` closes every open session whose deadline
  has passed — `→ closed` with reason `expired`, actor `system`, event
  `session.expired`. It runs in every worker cycle and on
  `POST /v1/sessions/expire` (operator).
* `TaskService.create` checks the deadline first: an expired session is closed
  on the spot and the task is refused with `409 conflict`
  (`details.reason = "session_expired"`).
* `last_activity_at` is set on creation, on every transition and when a task
  is created in the session. It is informational — activity never extends the
  deadline.
* Expiry closes the session only: tasks already created for it are not
  cancelled, and their transcript is kept.

## Task

States: `created`, `queued`, `running`, `waiting_approval`,
`retry_scheduled`, `succeeded`, `failed`, `cancelled`, `timed_out`.

| From | Allowed to | Notes |
|---|---|---|
| `created` | `queued`, `cancelled` | task creation records the `created` transition (from `null`) |
| `queued` | `running`, `cancelled`, `waiting_approval` | `running` is set by the atomic claim (`UPDATE … WHERE status='queued'`); the claim also requires every `depends_on` task to be `succeeded` and `not_before <= now` |
| `running` | `waiting_approval`, `retry_scheduled`, `succeeded`, `failed`, `cancelled`, `timed_out` | `retry_scheduled` only for a retryable failure with attempts left |
| `waiting_approval` | `running`, `cancelled`, `failed` | `running` on resume after an approval decision |
| `retry_scheduled` | `queued`, `cancelled` | `queued` when `next_attempt_at` is due (worker) or an operator forces it; the task keeps the error of the last attempt |
| `succeeded` | — | terminal |
| `failed` | — | terminal; `error = {code, message}` |
| `cancelled` | — | terminal; pending approvals and unstarted steps are cancelled |
| `timed_out` | — | terminal; produced when the task deadline expires (a retryable failure when attempts remain) |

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
| approval rejected / expired / cancelled | `failed`, `error.code = permission_denied` |
| approval arguments mismatch (runtime-supplied args differ from the approved ones) | task re-parks and requests a fresh approval for the actual arguments (never executes the mismatched call) |
| tool ran and failed (ToolError) | `failed`, `error.code = <tool error code>` (e.g. `division_by_zero`) |
| tool arguments invalid | `failed`, `error.code = invalid_arguments` |
| tool raised an unexpected exception | `failed`, `error.code = internal_tool_error` (exception message never stored) |
| agent paused/suspended before a step | `failed`, `error.code = agent_unavailable` |
| tool budget exceeded | `failed`, `error.code = tool_budget_exceeded` |
| unexpected runtime exception | `failed`, `error.code = runtime_error`; logged server-side; agent released |
| planner corrupted after creation | `failed`, `error.code = invalid_task_plan` |
| step argument reference cannot be resolved at run time | `failed`, `error.code = unresolved_reference` (the dependent step never runs) |
| task deadline expired before or during a step | `timed_out`, `error.code = task_timeout` |
| tool exceeded its own timeout | `failed`, `error.code = tool_timeout` |
| retryable failure with attempts left (`task_timeout`, `tool_timeout`, `internal_tool_error`, `runtime_error`, `interrupted`, `provider_rate_limited`, `provider_timeout`, `provider_unavailable`, or a tool error with `details.retryable = true`) | `retry_scheduled` with `next_attempt_at` (exponential backoff); the attempt is closed as `failed`/`timed_out`, unfinished steps return to `pending`, succeeded steps are kept |

In all terminal cases — and while parked as `retry_scheduled` — the agent is
returned from `busy` to `ready` (unless it was suspended, in which case its
state is left alone).

### Attempts, checkpoints and recovery (Phase 3)

* **Attempts.** Claiming a task opens an attempt (`task_attempts`, 1-based);
  the counter and the row commit together. An attempt stays open while the
  task waits for an approval and is closed exactly once as `succeeded`,
  `failed`, `timed_out`, `cancelled` or `interrupted`.
* **Step checkpoints.** Every tool-plan task owns one `task_steps` row per
  plan step: `pending → running → succeeded | failed`, `pending → awaiting_approval`,
  `awaiting_approval → running | failed | cancelled`, `pending → failed`
  (denied before start), `pending → cancelled`. Every write is a
  compare-and-set on the status the caller read. A step runs only when every
  step in its `depends_on` has `succeeded`. A `running` step is not cancelled
  (its tool call is not interrupted), and a step left `running` by a dead
  executor is never picked up again until recovery resets it — the plan then
  ends as `incomplete_plan` instead of re-running a tool that may already
  have run.
* **Resume** (`waiting_approval → running`) continues from the first
  unfinished step; a `succeeded` step is never re-run.
* **Retry** (`retry_scheduled → queued → running`) resets `failed`,
  `awaiting_approval` and — during crash recovery — `running` steps to
  `pending`; succeeded checkpoints are reused.
* **Crash recovery.** A `running` task whose executor was terminated is
  recovered by the dedicated worker on start: the open attempt is closed as
  `interrupted`, unfinished steps are reset, the agent is released from
  `busy`, and the task is either scheduled for retry (attempts left) or failed
  with `error.code = interrupted`.

### Memory record lifecycle (Phase 3)

Memory records are not a state machine in `lifecycle/machines.py`; their
status changes are compare-and-set writes in `MemoryService`.

| From | To | When |
|---|---|---|
| — | `active` | `remember` creates a record (version 1, or the predecessor's version + 1 after a keyed `supersede`) |
| `active` | `active` | `update` with a matching `expected_version` (version + 1), or a keyed `merge` (version + 1) |
| `active` | `superseded` | a keyed write with `on_conflict = supersede` retires the record before the successor takes the key; the row stays as history |
| `active` | `expired` | `expires_at` has passed — lazily on `get` / `search`, or in `expire_due()` |
| any | deleted | `delete` (owner or operator), or retention eviction above the per-agent cap (`memory.evicted`) |

`superseded` and `expired` records are readable as history (and with
`include_superseded` in search) but cannot be edited (`409 conflict`). Every
write is a compare-and-set on `(version, status)`, so two concurrent writers
cannot both win: the loser gets `409 conflict` with `current_version`.

### Model task sequence (Phase 2)

A task whose input is `{"prompt": "..."}` uses the **same** task state machine;
only the executor differs (`ModelTaskRunner` instead of the tool-plan loop).

```
null ▶ created ▶ queued ▶ running ──model response, no proposals──▶ succeeded
                           │
                           ├── safe proposed tool allowed ──▶ execute (gated) ──▶ succeeded
                           │
                           ├── sensitive proposal (no matching approval) ──▶ waiting_approval
                           │        ├── approved + resume ──▶ running ▶ executed ▶ succeeded
                           │        └── rejected + resume ──▶ running ▶ failed (permission_denied)
                           │
                           └── routing/provider/context failure ──▶ failed
```

- The model is claimed/executed exactly once; resuming after an approval does
  **not** re-call the model. Approval decisions and resumes use the same
  atomic CAS task/approval/proposal transitions as Phase 1.
- A `waiting_approval` model task stores the approval id on the parked
  proposal (`status = awaiting_approval`); the task has one pending approval
  at a time.
- Cancelling a `waiting_approval` model task cancels pending approvals **and**
  non-terminal proposals (the task's proposals become `cancelled`); no
  proposal executes after cancellation.
- Model-task failure codes: `no_compatible_provider`, `unsupported_capability`
  (routing failures, invocation `request_status = not_sent`);
  `provider_*` normalized provider errors (`provider_authentication_failed`,
  `provider_rate_limited`, `provider_timeout`, `provider_unavailable`,
  `provider_invalid_response`, `provider_invalid_request`,
  `provider_stream_interrupted`); `context_overflow`; `permission_denied` /
  `tool_not_found` / `tool_budget_exceeded` / `agent_unavailable` for proposal
  gating; `runtime_error` for unexpected exceptions. In every terminal case
  the agent is released from `busy`.

### Proposal states (Phase 2)

Tool calls returned by a model are persisted as `tool_proposals` and move
through a small state machine with atomic CAS writes
(`UPDATE tool_proposals … WHERE id = ? AND status = ?`):

| From | Allowed to | Notes |
|---|---|---|
| `pending` | `awaiting_approval`, `executed`, `denied`, `rejected`, `cancelled` | created from a model response |
| `awaiting_approval` | `executed`, `rejected`, `denied`, `cancelled`, `awaiting_approval` | re-parked with a fresh approval id on argument mismatch/consumed approval |
| `executed` | — | terminal; linked to `execution_id` and `approval_id` |
| `denied` | — | terminal (missing grant / unknown tool / agent unavailable) |
| `rejected` | — | terminal (operator rejected the approval) |
| `cancelled` | — | terminal (task cancelled or budget exhausted before evaluation) |

Terminal proposals are immutable: a storage-level transition from a terminal
status never succeeds. Concurrent transitions: only one CAS wins; the loser
observes the terminal state (task cancellation wins over execution).

## Cancellation

Cancellation is **cooperative and checked at every step boundary**. The
supported behavior is deliberately narrow and fully tested
(`tests/unit/test_cancellation.py`, `tests/integration`):

| Question | Answer |
|---|---|
| Is an active tool step interrupted? | **No.** A tool step that has already started runs to completion; its result is recorded (`tool_executions`) and counted (`tool_calls`). Running tool code is not preempted. A step that exceeds a timeout is *contained* instead: it runs on a daemon thread whose late result is discarded and the task finalizes as `timed_out`/`tool_timeout`. |
| Do subsequent steps start after cancellation? | **No.** After each step (and before each step) the runtime re-reads the task. A `cancelled` task stops the plan immediately; no further tool runs. |
| What happens to a `cancelled` task when the runtime finishes? | The concurrent `cancelled` state **wins**. The runtime never overwrites it with `succeeded`/`failed` (`_finalize` tolerates the conflict) and returns `completed = false`. |
| How is the agent restored? | From `busy` back to `ready` when the runtime observes the task is terminal. If the operator suspended the agent while the task ran, the suspension is preserved (release only acts on a `busy` agent). |
| How does history stay consistent? | One `task_transitions` row per accepted transition (`… running → cancelled`, no `succeeded` after it); every executed step has exactly one `tool_executions` row; a step that never started has none. `tool_calls` is incremented atomically and never overwrites status (`increment_tool_calls`, not a full-row write). |
| What if cancel races with the runtime's own terminal transition? | Both sides are compare-and-set (`UPDATE … WHERE status = <expected>`). Exactly one wins; the loser gets `409 conflict` (for an explicit cancel) or simply observes and reports the winner (for the runtime). |

Cancelling a task from a terminal state → `409 conflict`. Cancelling a
`waiting_approval` task cancels its pending approvals (and, for model tasks,
its non-terminal proposals become `cancelled`). Cancelling a task that is
already `running` behind an API request is allowed; the runtime stops at the
next step boundary (for model tasks: after the current provider call/proposal,
before any further proposal).

## Approvals

Approval states: `pending`, `approved`, `rejected`, `expired`, `cancelled`,
`consumed`. Terminal states (`rejected`, `cancelled`, `expired`, `consumed`)
are **immutable**: every status change is a conditional update
(`UPDATE approvals … WHERE id = ? AND status = 'pending'` or
`… AND status = 'approved'`), so an already-decided approval can never be
rewritten.

- **One approval per invocation.** Every sensitive tool call needs its own
  operator approval. A consumed approval never authorizes another invocation
  — a second sensitive call (even with identical arguments) requests a fresh
  approval rather than failing the task.
- **Argument binding.** An approval is bound to the exact arguments it was
  requested with. The runtime only considers an approval whose stored
  arguments are structurally equal to the step's arguments
  (`arguments_equal`: object key order ignored, arrays ordered, scalars
  type-strict — `true ≠ 1`, `1 ≠ 1.0`; a missing/extra key never matches;
  `None` never matches). A policy decision `approval_arguments_mismatch` is
  treated like "needs a new approval" and re-parks the task.
- **Task and tool scoping.** An approval is valid only for its own
  `(task, tool)` pair. An approval for another task or tool is never
  considered; an unverifiable/unscoped approval is rejected (fail closed).
- **Default-deny preserved.** A tool that is not granted is denied outright
  and never parks for approval; an approval cannot substitute for a grant.
- **Atomic decisions.** `decide` is a compare-and-set from `pending`; of two
  concurrent decisions on one approval exactly one wins and the other gets
  `409 conflict`. `consume` is a compare-and-set from `approved` (single
  consumer). `cancel` / `expire` are compare-and-set from `pending`.
- **Expiry.** `now >= expires_at` → `expired`. Expired approvals can never be
  approved (`409 approval_expired`); expiry is evaluated lazily on read,
  decide, cancel and policy evaluation.
- Only an operator (API: `X-Operator-Key`) can decide an approval.

### Approval state transitions

| From | Allowed to | Trigger |
|---|---|---|
| `pending` | `approved` / `rejected` | operator decision (atomic CAS) |
| `pending` | `expired` | lazy expiry at `now >= expires_at` |
| `pending` | `cancelled` | task cancelled |
| `approved` | `consumed` | the sensitive tool was invoked (atomic CAS, single consumer); an approval is spent by the invocation whether the tool succeeded or failed, so a retry needs a fresh approval |
| `rejected` / `cancelled` / `expired` / `consumed` | — | terminal, immutable |
