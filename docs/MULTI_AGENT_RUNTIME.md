# Multi-Agent Runtime Integration

`CapabilityRegistry`, `AgentMessageBus`, and `SupervisorAgent` (`agent_core/multi_agent/`)
are wired to the canonical `AgentService`, `SessionService`, `TaskService`, and
`SequentialRuntime`. The design is in [`MULTI_AGENT_ARCHITECTURE.md`](MULTI_AGENT_ARCHITECTURE.md).

## Capability discovery

`CapabilityRegistry.sync_from_agent_service(agent_service)`:

* Maps `AgentStatus`: `ARCHIVED`, `SUSPENDED`, or `FAILED` force `UNHEALTHY`.
  `BUSY` forces `DEGRADED`. Other statuses leave the local failure history in charge.
* Sets capabilities to `agent.capabilities | agent.allowed_tools`. The service is the
  source of truth, so a revoked tool disappears on the next sync.
* Keeps capabilities that were registered manually, keeps a manual `role` and
  `max_concurrent`, and does not reset failure history. Repeated syncs are idempotent.
* Service-discovered agents default to `max_concurrent=1`
  (`service_max_concurrent`). Two delegated steps to the same agent therefore run one
  after the other. This is the capacity limit working, not a stall. Capability-based
  steps are not guaranteed to receive distinct agents; use distinct capabilities or
  explicit `agent_id` targets when independent specialist votes are required.

## Canonical runtime delegation

`SupervisorAgent.coordinate_runtime(steps, agent_service=..., session_service=...,
task_service=..., runtime=..., deadline_seconds=None, cancel_event=None, trace_id=None)`
runs each step as follows:

1. Read the `tool` from `payload`. Refuse with `PreExecutionError` if it is missing.
2. Check that the agent's `allowed_tools` include the tool. Otherwise
   `PreExecutionError`.
3. Create a session (`SessionService.create`) and a task (`TaskService.create`), then
   `TaskService.enqueue`. Any failure here is `PreExecutionError`, so another worker
   may be tried.
4. Call `runtime.execute(task.id)`. Any exception here, or any final status other
   than `SUCCEEDED`, raises `TerminalDelegationError`. The task may already have run,
   so the step is never re-run on another worker.
5. Return the task result as the step output. The supervisor verifies it.

Canonical guarantees carry over: approvals, the task state machine, tool audit, and
the task's own retry and timeout behaviour.

## Planning integration

`DagPlanExecutor` delegates each capability step through `SupervisorAgent.coordinate`
with a single-step graph. It passes the remaining plan deadline as
`deadline_seconds`, so the run cannot outlive the plan. `PreExecutionError` is raised
on the retryable preflight path. Post-start failures surface as step failures with
code `delegation_failed`, or `unknown_outcome` when a worker may still be running.
A step that waits for approval is not counted as a failure.

## API exposure

* `POST /v1/supervisor/coordinate` runs a step graph through `coordinate_runtime`. The
  response includes `coordination_id`, per-step `state`, `error_code`, and
  `side_effects_possible`. Status is `200` when all steps succeed and `409` otherwise.
* Step objects are validated strictly. Unknown fields are rejected with `400` and never
  silently ignored. Explicit `requires_approval` and `allowed_handoffs` fields are supported;
  a flagged step parks before dispatch and resumes by repeating the same `coordination_id`.
* Each coordination is a durable mission, and its response includes `waiting_steps`.
* `GET /v1/supervisor/roster` returns the registry snapshot.

Request and response schemas are in [`API.md`](API.md#multi-agent-coordination).

## Durable and advanced coordination

The library-level capabilities, all in `agent_core/multi_agent/`, are tested in:

* `test_multi_agent_durable.py`: compare-and-swap, checkpoints, and integrity.
* `test_multi_agent_resume.py`: resume, crash-state recovery, and refusal rules.
* `test_multi_agent_budget.py`: supervisor delegation budgets and persisted spend.
* `test_multi_agent_artifacts_memory.py`: artifact store and shared-memory hub.
* `test_multi_agent_approval_gate.py`: approval gates against the real `ApprovalService`.
* `test_multi_agent_clarification.py`: clarification answers and handoff.
* `test_multi_agent_consensus.py`: evidence comparison and consensus.
* `test_multi_agent_decision.py`: the pure decision layer (validation, correlation, thresholds, verdicts).
* `test_multi_agent_decision_lifecycle.py`: the decision inside real `coordinate` runs, including research, budgets, and a spy proof that both systems are called.
* `test_multi_agent_evidence_persistence.py`: structured reports through storage, and resume.
* `test_multi_agent_metrics.py`: counters that agree with coordination reports.

## Tests

* `tests/unit/test_multi_agent_intelligence.py`: unit coverage of the registry,
  selection, capacity, bus, lifecycle, deadlines, recovery, verification, and events.
* `tests/unit/test_multi_agent_supervisor.py`: the original supervisor contract tests.
* `tests/integration/test_multi_agent_integration.py`: the real container (AgentService,
  TaskService, SequentialRuntime) and the HTTP-level router. It covers fan-out
  through canonical tasks, the regression where a failed task is not re-run on a
  backup, revoked-tool routing, and API validation and authorization.
