# Mission 1 DAG-review integration report

> **Historical audit context:** the PR states in the audit-boundary bullets below were true when that
> audit ran. PRs #7 and #8 have since merged into `main`; see the Mission 4 final report for the
> current repository inventory and exact verification evidence.

**Current status (2026-12-18): integrated and accepted for the offline DAG-review scope.**
The gaps found by the original audit are closed on this branch. Original DAG steps remain
canonical tasks; the review adapter enters `MissionService.run`, persists both policies and
the resolution trail, and lets the scheduler resume generated review work. The full offline
suite passes. Live-provider execution and production multi-host distribution remain outside
this verification boundary.

## Audit boundary

- Session branch: `arena/6b47cc6e-agent-core`, based at `d71cb8bb5b39e9b86f9ec790dcd09403ba6b3390`.
- `main` and the session branch initially pointed at that commit. The working tree was clean.
- Open PRs inspected: #7 (reasoning/planning upgrade) and #8 (multi-agent coordination,
  durable missions, evidence, consensus, review, recovery, and scheduling). PR #8 is not merged.
- GitHub CI inspected: the latest PR #8 run (`50299062820`, head `719a5fd`) was green on all
  seven jobs; PR #7's run (`50150286484`) was also green. Earlier failed runs and the PR #8
  history of intermittent unit-job failures were recorded rather than treated as fixes.
- Local baseline: `.venv/bin/python -m pytest -q tests` exited 0. The repository's pytest
  `addopts=-q` suppresses the summary line, so final verification will use an explicit summary.

## Existing implementations to reuse

The current base contains the canonical task runtime, planning DAG executor, supervisor,
SQLite persistence, approvals, and workflow checkpoints. The open PR #8 branch contains the
subsequent multi-agent implementations that this mission must reuse rather than duplicate:

- `multi_agent/consensus.py`: evidence comparison and correlated weighted consensus.
- `multi_agent/decision.py`: decision policy, evidence validation, conflict/dissent records,
  and bounded research questions.
- `multi_agent/review.py`: independent reviewer policy, review independence/quorum rules,
  review outcomes, and targeted revision selection.
- `multi_agent/durable.py` and `multi_agent/recovery.py`: versioned mission state,
  checksummed checkpoints, recovery planning, and reconciliation.
- `multi_agent/missions.py`: durable mission creation/advance/cancellation and worker dispatch.
- `multi_agent/scheduler.py` and `multi_agent/schedule.py`: the single autonomous mission
  advancement path.
- `multi_agent/supervisor.py`: the authoritative coordination/decision/review loop.
- `planning/mission_bridge.py`: the read-model bridge from a mission-backed plan to durable
  mission state.
- The related architecture, API, recovery, acceptance, and limitations documents and their
  unit/process tests were inspected, including `MULTI_AGENT_ACCEPTANCE.md` row 14 and the
  PR #8 audit finding that DAG execution bypasses `MissionService`.

## Integration gaps found by the audit (closed in this branch)

The following are the findings at audit time; the resolution table below records the current
branch rather than treating these historical statements as current behavior.

1. **Policy preservation is incomplete.** `MissionService.create` can persist a decision policy
   but has no review-policy argument or persisted review policy. Mission runs do not explicitly
   pass either policy through the supervisor lifecycle. A resumed mission therefore cannot
   reliably reproduce the same consensus and independent-review gates.
2. **Durable missions do not execute the review/consensus lifecycle.** The scheduler advances
   through `MissionService.run`, which calls `SupervisorAgent.coordinate` without the stored
   decision/review policy. The existing review implementation on the legacy coordinate path is
   consequently not authoritative for durable missions.
3. **Worker results and revisions need one validation path.** External-worker assignments,
   specialist results, targeted revisions, research, and reviewer results must all produce
   structured, persisted outcomes that feed the same evidence validator, consensus evaluator,
   and independent reviewer. Plain text must remain `no_report`, never implicit evidence.
4. **Resolution and review state need durable replay.** Decisions, reviewer reports, dissent,
   evidence references, revision/research rounds, and resolution rounds must be committed in
   the mission checkpoint. Resume must restore them and must not dispatch an already completed
   review or revision again. An interrupted, not-yet-committed idempotent round may be retried
   only with its stable idempotency identity and bounded policy.
5. **Rejected outcomes must block success everywhere.** Consensus rejection, review rejection,
   dispute, missing reviewer/quorum, unresolved conflict, and insufficient evidence must produce
   a non-successful mission/plan outcome, not merely an informational decision field.
6. **MissionScheduler, Supervisor, and mission-backed plans must share one authority.** The
   scheduler must advance the same `MissionService` lifecycle as operator runs. A mission-backed
   DAG plan must use that lifecycle rather than a second direct supervisor execution path, and
   its mirror must not mark a plan completed when its mission decision was rejected.
7. **Persistence and API coverage are incomplete.** Mission reads/OpenAPI must expose the stored
   policies, decision, review report, dissent/evidence references, and resolution trail needed
   for operators and restart verification without exposing worker secrets or payloads.
8. **Regression coverage must exercise the whole lifecycle.** Existing isolated review and
   consensus unit tests are necessary but insufficient. Deterministic tests must cover multiple
   specialists/reviewers, acceptance/rejection, conflicting evidence, missing reviewers/quorum,
   bounded targeted revision, process termination during review, restart/resume, duplicate
   prevention, approvals/budgets/deadlines/cancellation, and rejected-decision completion.

## Resolution and acceptance

| Audit gap | Resolution on this branch | Acceptance evidence |
|---|---|---|
| 1. Policy preservation | `MissionService.create` stores decision and review policies; DAG plan `goal_spec` stores the same policies for the review adapter. | restart and policy round-trip tests |
| 2. Durable review lifecycle | `MissionService.run` restores both policies and passes them to the same supervisor lifecycle used by scheduler ticks. | accepted, rejected, waiting, and restarted DAG reviews |
| 3. One validation path | Original DAG results are preloaded as `DelegationResult`s; generated review/revision/research tasks use the canonical runtime and structured report/review parsers. Plain text remains `no_report`. | `test_dag_review.py`, decision and review lifecycle suites |
| 4. Durable replay | The mission checkpoint stores the resolution trail. Recorded rounds are replayed rather than dispatched again; original DAG tasks are not replayed. | durable acceptance and container-restart tests |
| 5. Rejected outcomes block success | Plan finalization requires an accepted decision and approved review. Terminal generated-work errors, including `budget_exhausted`, remain the plan error instead of becoming a misleading no-quorum result. | rejected-review and budget-failure regressions |
| 6. One authority | `DagReviewCoordinator` creates/resumes the deterministic review mission through `MissionService.run`; scheduler reconciliation mirrors its state back to the plan. | explicit resume and `mission_scheduler.tick(wait=True)` modes |
| 7. Persistence and API | Mission reads/OpenAPI expose stored policies, decision/review state, assignments, and resolution trail without credential payloads. | mission HTTP/OpenAPI and DAG persistence tests |
| 8. Whole-lifecycle regression | Coverage includes acceptance, rejection, revision/research, expect gates, approval ownership, worker binding, budgets, deadlines, cancellation, and restart. | `tests/integration/test_dag_review.py` and the focused integration/unit suites |

The implementation reused the existing registry, bus, runtime, approvals, budget ledger,
mission store, checkpoint format, scheduler, and supervisor. It did not add a parallel
decision engine, registry, scheduler, or execution pipeline. The full offline suite is the
final gate; live-provider and production distributed systems remain explicitly outside the
verification boundary.

## Final verification note (2026-12-18)

The final offline run passed **2664 tests with 19 skipped**. DAG decision/review subjects may
use either a capability or an explicit `agent_id`; the separate all-delegated mission-mode
contract remains capability-only. Distributed deliveries carry the exact serialized step
definition, and incomplete legacy messages are not reconstructed or executed from payload
guesses.

An earlier intermittent same-capability/import-order decision failure was not root-caused.
Repeated focused and fresh-container probes did not reproduce it, so it remains recorded in
[`LIMITATIONS.md`](LIMITATIONS.md) and [`REMAINING_LIMITATIONS.md`](REMAINING_LIMITATIONS.md)
rather than being hidden by the green final run.
