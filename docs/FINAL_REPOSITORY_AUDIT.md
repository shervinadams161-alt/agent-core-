# Final Repository Audit and Workflow Reliability Remediation

- **Audit date:** 2026-12-15 (UTC)
- **Working branch:** `arena/1171a23e-agent-core` (merged through PR #3; the remediation now lives on `arena/262a7a0f-agent-core`, PR #6)
- **Remediation starting snapshot:** PR #4 HEAD `48a0317aa6e6403b650342406d4cdca1a3adeb69`
- **Working-tree state:** committed on `arena/262a7a0f-agent-core` (commit `a6c5d7e`, PR #6).
- **Main reference recorded during the initial audit:** `52ba9cb7235b8141709085ca4f678b557674e4a7`
- **Merge base recorded during the initial audit:** `12fce4c0f67e7023a2bb1f997132442291e96a37`

## Executive summary

The reproduced workflow reliability defects have fixes and regression coverage for stable timeout/replay identity, task-capacity-aware scheduling, active-step cancellation, reserved workflow metadata IDs, and atomic migration retry. The key timeout case now survives an application restart without repeating the controlled side effect. Active Python tool handlers remain cooperative: they are not forcibly terminated, and an explicit cancellation request does not guarantee that an already-running external effect will be rolled back.

The unknown-pricing cost-ceiling issue (W-6) is resolved by the remediation recorded in [`REMEDIATION_PLAN.md`](REMEDIATION_PLAN.md): the budget ceilings are configuration, unknown pricing has an explicit fail-closed switch, and the ledger is observable and clearable by an operator. The remediation is committed on `arena/262a7a0f-agent-core` (PR #6); `.github/workflows/ci.yml` runs format/lint, mypy, unit tests on Python 3.11 and 3.12, integration tests, the demo vertical slice and the dependency/secret checks on every push and pull request. No PR or branch was merged, closed, deleted, or switched during this remediation.

No live provider calls or credentials were used. Tests use temporary SQLite databases and controlled local tools. The 19 skips are the opt-in live-provider tests and were not executed.

## Remediation findings

### W-1 — Timeout/replay can repeat an external side effect

**Status: Resolved locally; external crash-gap risk remains.**

`run_with_tasks` now derives a stable canonical task ID and workflow idempotency key from the workflow/agent/session/step identity and tool request. `TaskService.create` accepts an optional task ID, returns the existing task for the same request, and rejects reuse of that ID for a different request. Workflow replay reconciles the persisted canonical task and its successful step history instead of creating a second task with a new task-scoped idempotency key.

A timeout has distinct handling from explicit cancellation. If the canonical task is already `RUNNING`, the timeout path leaves it running rather than terminally cancelling a non-preemptible tool call. Unstarted/queued canonical tasks can be cancelled with a compare-and-set against their observed status. A late handler outcome is persisted, and the SQLite-backed workflow/tool idempotency state remains available across container restarts.

**Regression:** `tests/integration/test_workflow_runtime_safety.py::test_timeout_replay_after_late_canonical_completion_does_not_repeat_effect` uses a gated side-effecting tool, a 30 ms workflow-step timeout, the configured SQLite stores, and a second container opened on the same database. It verifies that replay succeeds, returns the original output, leaves exactly one canonical task in `SUCCEEDED`, and invokes the tool once.

**Residual limitation:** there is no distributed transaction spanning an external provider and local SQLite. A process crash after an external effect commits but before its result/idempotency record is durable can still require provider-side idempotency or operator reconciliation. A tool that never returns can leave the task running and capacity occupied; Python threads cannot be safely force-terminated.

### W-2 — Cancellation of an active workflow step

**Status: Cancellation is propagated and reported honestly; stopping an in-flight side effect remains cooperative.**

An explicit workflow cancellation reaches its canonical task. If a synchronous tool handler is still running after the grace period, the workflow returns `CANCELLATION_REQUESTED` with execution uncertainty rather than claiming that the handler stopped. The late-completion callback records the eventual handler outcome and settles the persisted workflow state. The canonical task can remain `CANCELLED` even if its already-running tool later succeeds; recovery checks the durable task-step result and does not revive the terminal task or repeat the effect.

A timeout is not treated as an explicit cancellation: it cancels only a canonical task that has not been claimed for execution. This avoids converting a late successful task into a misleading terminal cancellation.

**Regression:** `test_cancel_response_and_workflow_state_do_not_claim_active_tool_terminated` exercises the API cancellation path with a blocked tool. It checks the 202 cancellation-request response, uncertain workflow result, canonical task cancellation, late completion recording, and eventual persisted workflow state. The tool is released by the test; the implementation does not claim it can kill the executing thread.

**Residual limitation:** cancellation of an already-running external operation is a request, not a rollback guarantee. Callers must treat HTTP 202 as acknowledgement of the request, not proof that the external effect did not occur.

### W-3 — Same-agent workflow fanout exceeds task capacity

**Status: Resolved locally.**

`run_with_tasks` now limits ready-step dispatch to the task service's configured per-agent concurrency. When the worker owns dispatch, the workflow waits for persisted task status changes; when it dispatches directly, it retries capacity/duplicate-claim races without leaving a failed queued step. The workflow API passes the container worker into task-backed dispatch. Capacity remains enforced by the existing atomic task claim.

**Regression:** `test_ready_steps_are_scheduled_within_shared_agent_concurrency` runs two independent steps for one agent with capacity one and verifies serial tool execution and two successful canonical tasks. `test_parallel_workflows_for_separate_agents_keep_independent_capacity` verifies separate agents still overlap.

### W-4 — Migration failure leaves partial DDL and blocks retry

**Status: Resolved locally.**

`apply_migrations` now checks/applies each migration and inserts its schema version inside one database transaction. The failure-injection regression creates a conflicting index during migration 7, verifies the migration DDL rolls back and the schema remains at version 6, removes the conflict, then verifies retry succeeds.

**Regression:** `test_migration_failure_rolls_back_ddl_and_retry_succeeds`.

### W-5 — `__meta__` step ID collides with workflow ownership metadata

**Status: Resolved locally with a reserved-ID guard.**

`WorkflowSpec` rejects the reserved `__meta__` step ID, and the workflow store also refuses records using that key. This is a compatibility-preserving guard; ownership metadata remains in the existing JSON envelope.

**Regression:** `test_workflow_step_id_cannot_collide_with_persisted_metadata`.

### W-6 — Unknown model pricing bypasses the nominal cost ceiling

**Status: Resolved in the remediation (configurable budget + explicit unknown-pricing policy).**

Budget limits are now configuration (`AGENT_CORE_BUDGET_MAX_TOKENS`,
`AGENT_CORE_BUDGET_MAX_COST_USD`, `AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING`)
wired into the bootstrap `BudgetLedger`, reported by `GET /v1/diagnostics`
(`budget`) and `GET /v1/config` (`budget`), and clearable only by an operator
(`POST /v1/budget/reset` with `{"confirm": true}`, audited as `budget.reset`).
The token ceiling always applies; the dollar ceiling is documented as advisory
for models without pricing metadata unless `AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING=true`
makes unknown pricing fail closed (`budget_exceeded`, `details.reason =
unknown_pricing`). A budget refusal now fails the model task with
`task.error.code = budget_exceeded` (recorded as a failed invocation with
`classification = budget`), not `runtime_error`.

## Verification

Latest local verification of this snapshot (offline, Python 3.11.2, plus the unit
suite repeated on Python 3.12.16):

- Full offline test suite: **1,737 passed, 19 skipped**. Skips are the opt-in
  live-provider/real-Gemini tests and were not executed (no credentials are
  present in this environment).
- Unit suite alone: **1,703 passed**; integration suite: **34 passed, 19 skipped**.
- `.venv/bin/ruff format --check agent_core tests`: passed (**189 files already formatted**).
- `.venv/bin/ruff check agent_core tests`: passed.
- `.venv/bin/mypy agent_core`: passed (**112 source files**).
- `git diff --check`: passed.

Repository-wide checks also report pre-existing issues in two untouched script files (`scripts/benchmark_unified.py` and `scripts/run_pytest_compat.py`): `ruff format --check .` says they would be reformatted, and `ruff check .` reports 23 lint findings there. They were left unchanged to keep this remediation scoped. The source/test format and lint checks above pass.

GitHub Actions runs the same checks on the committed branch (unit tests on Python 3.11 and 3.12 in the `unit` matrix job). The remediation was originally verified against the 1,672-test baseline recorded at audit time; the current suite grew to 1,737 passed tests (including the regression tests added by the remediation).

## Remaining risks and follow-up

1. **External side-effect durability:** provider-side idempotency is still needed to cover a crash between an external commit and local persistence of its result.
2. **Cooperative cancellation/timeouts:** a running tool can outlive the workflow response; an explicit cancel does not guarantee rollback or termination. A permanently blocked handler may retain a worker slot until it exits or process recovery intervenes.
3. **Unknown pricing:** the dollar ceiling is advisory for models without pricing metadata unless `AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING=true`; the token ceiling always applies.
4. **Live providers:** the 19 opt-in live-provider tests remain skipped in this environment; provider HTTP is exercised with fake transports only.
5. **PR/branch disposition:** left to the user. No PR or branch was merged, closed, deleted, renamed, or switched as part of this work.
