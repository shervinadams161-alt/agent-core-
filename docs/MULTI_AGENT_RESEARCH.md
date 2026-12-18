# Multi-Agent Research Notes

**Research date:** 2026-12-17. **Scope:** architecture patterns for a supervisor-led
multi-agent subsystem, and what Agent Core should adopt from them.

**Method and limits.** Sources were read through the fetch and search tools. Primary
pages were fetched, but not all of them in full. Anthropic's multi-agent research post
(S1) was read as **chunk 0 of 4** only, and the LangGraph subgraph page (S3) as **chunk 0
of 67** only. Claims drawn from those two pages rest on the first chunk. The OpenAI
Agents SDK page (S2) was fetched. The remaining sources were read as search-result
excerpts, not as full pages. Open-source implementations were **not** inspected
line by line in this pass, so comparisons to frameworks rest on their documentation.
No benchmark was run.

## Sources

| # | Source | URL | How read |
| --- | --- | --- | --- |
| S1 | Anthropic, "How we built our multi-agent research system" (2025-06-13) | https://www.anthropic.com/research/multi-agent-research-system | fetched, chunk 0 of 4 only |
| S2 | OpenAI Agents SDK, "Agent orchestration" | https://openai.github.io/openai-agents-python/multi_agent/ | fetched |
| S3 | LangChain, LangGraph "Subgraphs" | https://docs.langchain.com/oss/python/langgraph/use-subgraphs | fetched, chunk 0 of 67 only |
| S4 | Anthropic, "Building effective agents" | https://www.anthropic.com/research/building-effective-agents | search excerpt |
| S5 | Google Cloud, "Choose a design pattern for your agentic AI system" | https://docs.cloud.google.com/architecture/choose-design-pattern-agentic-ai-system | search excerpt |
| S6 | Google Cloud, "Multi-agent AI system in Google Cloud" | https://docs.cloud.google.com/architecture/multiagent-ai-system | search excerpt |
| S7 | AWS, Durable Execution SDK, "Idempotency and retries" | https://docs.aws.amazon.com/durable-execution/patterns/best-practices/idempotency/ | search excerpt |
| S8 | Zylos Research, "Durable Execution for AI Agent Runtimes" | https://zylos.ai/research/2026-04-24-durable-execution-agent-runtimes/ | search excerpt |
| S9 | Abstract, "Checkpointing, timeouts, and cancellation for long-running agents" | https://abstract.inc/guides/checkpointing-timeouts-cancellation-for-long-running-agents | search excerpt |

## Findings that shaped the design

1. **Orchestrator-workers with separate contexts.** S1 describes a lead agent that
   decomposes a query and spawns parallel subagents, each with its own context window.
   Its evaluation attributes most performance variance to token usage, and reports
   roughly 15× more tokens than chat for multi-agent runs. It also says the approach
   fits parallelisable, high-value tasks, and fits poorly where agents must share
   context. **Implication:** parallelism must be gated by a measured width and a
   cost bound, not used by default.
2. **Code-orchestrated vs LLM-orchestrated.** S2 separates LLM-decided flow (handoffs,
   agents-as-tools) from code-decided flow (structured outputs, chaining,
   evaluator loops, `asyncio.gather` for independent work). It recommends code
   orchestration when predictability matters. **Implication:** the supervisor's
   scheduling, validation, and recovery are deterministic. A model may be consulted
   for judgement later, but it does not own the control flow.
3. **Agents as tools vs handoffs.** S2 notes the manager keeps the final answer in
   the agents-as-tools pattern, and a handoff transfers control. **Implication:**
   delegation here is agents-as-tools. A worker's output is input to the supervisor,
   and a worker does not take over the user objective. Handoff is kept as a message
   type only.
4. **Evaluator-optimizer and orchestrator-workers.** S4 defines orchestrator-workers
   for subtasks not known in advance, and evaluator-optimizer for loops with clear
   criteria. Secondary summaries of S4 add that a wrong early step can compound
   through later steps (not verified against S4's full text). **Implication:** verification is deterministic first
   (contracts), and a bounded reassignment is the only recovery loop.
5. **Hierarchy and team patterns.** S5 and S6 describe coordinator/root patterns that
   decompose recursively, plus sequential, loop, and collaborative variants with
   explicit termination conditions. **Implication:** depth is bounded
   (`max_delegation_depth`), and every collaboration has a deadline and a step budget.
6. **Subgraphs and state isolation.** S3 recommends a wrapper that maps parent state
   to a child's private state when the schemas differ, so each agent keeps a private
   history. **Implication:** payloads are explicit and JSON-only, and the supervisor
   does not expose a worker's private state. Only step payloads cross the boundary.
7. **Idempotency is the developer's job.** S7, S8, and S9 agree that checkpoints do not
   by themselves make side effects safe. S8 recommends recording intent before a
   mutating call, using an idempotency key, and recording a receipt after. S9 says to
   checkpoint after the call returns, not before, because a checkpoint before the
   call can cause a repeat. **Implication:** failover is allowed only before a worker
   starts, or for steps declared idempotent. A started, non-idempotent step is
   terminal. Lost outcomes are reported as `side_effects_possible`.
8. **Timeouts and cancellation.** S9 treats leases, timeouts, and cancellation as a
   set. **Implication:** run and step deadlines, cooperative cancellation, and an
   explicit `expired` state for a worker whose outcome is unknown.

## Architecture comparison

| Approach | Strength | Weakness | Fit for Agent Core |
| --- | --- | --- | --- |
| LLM-led manager (S1, S2 agents-as-tools) | adaptive decomposition | cost, unpredictable control flow, hard to test | judgement-only, later; not the control plane |
| Code-led DAG (S2 code orchestration, S5 parallelisation) | deterministic, testable, bounded | needs the graph up front | **selected** for scheduling and recovery; the planning DAG already exists |
| Handoff chain (S2) | simple routing | loses the supervisor's overall objective | rejected as the default |
| Subgraph with private state (S3) | isolation | more plumbing | adopted in spirit: explicit payloads, no shared mutable state |
| Durable workflow engine (S8, S9) | strong recovery | new runtime, duplicate scheduler | rejected: reuse `TaskService` checkpoints and `SequentialRuntime` |
| Shared message log between all agents | rich collaboration | uncontrolled leakage, loops | rejected: default-deny routes, bounded history, no peer chatter |

## Selected patterns

| Pattern | Problem solved | Implementation | Operational cost | How to test |
| --- | --- | --- | --- | --- |
| Supervisor with validated graph | overall objective stays with the coordinator | `coordinate` / `plan_team` | O(steps) validation | cycles, unknown deps, limits |
| Dependency-aware waves | independent work runs in parallel, dependent work waits | `_waves`, `_promote` | one thread per running step, bounded by `max_workers` | barrier test (true overlap), dependency-failure skip |
| Explainable selection | least-surprising, debuggable choice | `select` with `SELECTION_ORDER` and reasons | O(agents) per step | ordering and reasons |
| Atomic capacity reservation | concurrent delegations cannot exceed `max_concurrent` | `reserve_any` / `release` with a condition variable | blocking wait bounded by deadline | 8 steps on capacity 2, peak concurrency ≤ 2 |
| Health with cooldown and half-open probe | an unhealthy worker is not retried immediately, and recovers | `record_failure`, derived health | none | fake-clock transitions |
| Merge-on-sync registry | repeated syncs keep learned state; revocations take effect | `sync_from_agent_service` | O(agents) | sync twice, revoke tool |
| Safe failover by side-effect class | no duplicate external effects | `PreExecutionError`, `TerminalDelegationError`, `idempotent` | none | non-idempotent failure runs once; runtime regression |
| Output contracts + legacy verifier | structural checks instead of "non-empty" | `OutputContract`, `_verify` | O(output) | contract cases; reassignment on idempotent failure |
| Idempotent bus with cached replies | retried sends do not re-dispatch | `AgentMessageBus.send` | bounded dedupe cache | duplicate message, forged id, reply identity |
| Recursive secret scan | nested credentials cannot leak across agents | `_scan_payload` | O(payload) | nested keys, credential-shaped values |
| Lifecycle transition table | illegal states are rejected | `DelegationRecord.transition` | none | illegal transitions raise |
| Id-only events | observability without content leakage | `_emit`, bus events | one event per transition | event payloads exclude outputs and prompts |

## Rejected patterns

* **Full LLM-led supervisor for control flow.** Adaptive, but the cost and
  reliability do not justify it yet (S1, S4). Model-assisted judgement stays optional
  and out of the control path.
* **Peer-to-peer free-form chat between agents.** Unbounded loops and leakage (S4,
  S1). Replaced by explicit request, reply, and bounded history.
* **Automatic majority voting for correctness.** Agreement is not proof. Not
  implemented.
* **Blind retry on any exception.** Rejected because of duplicate side effects (S7,
  S8). The safe failover classes are explicit instead.
* **Adopting a large framework dependency** (LangGraph, OpenAI Agents SDK). The
  repository has no runtime dependencies, and the existing task and planning stack
  already supplies state, persistence, and tools. The patterns were adopted, not the
  packages.

## Integration mapping

| Concern | Existing component | Change |
| --- | --- | --- |
| Agent identity and tool grants | `AgentService`, `allowed_tools` | none; sync reads them |
| Session and task creation | `SessionService`, `TaskService` | used by `coordinate_runtime` |
| Execution, approvals, retries | `SequentialRuntime` | used by `coordinate_runtime`; not bypassed |
| Plan dependencies and budgets | `DagPlanExecutor`, `PlanBudget` | passes the plan deadline; maps unknown outcomes |
| Events and audit | `EventBus` | new id-only event types |
| Operator authority | `require_operator`, scope table | roster route added with `supervisor:coordinate` |
| Memory | `MemoryService` | not accessed by the supervisor |
| Model routing and budget | `ModelRouter`, `BudgetLedger` | not used by supervisor delegation (see limitations) |

## Security and reliability implications

* Credential-shaped data is rejected before a worker sees it.
* Default-deny routing is available. The container does not enable it, for
  backward compatibility, so it should be enabled by configuration.
* Failover after a started worker is restricted to steps declared idempotent.
  Everything else is terminal and reported with `side_effects_possible`.
* Expired workers may still finish. Their late results are discarded and the step is
  reported as unknown-outcome.
* Routes and tool grants are enforced at delegation time, not only at plan time.

## Research limitations

* Sources were read from excerpts for several items (S4 to S9). Claims that depend on
  the full text were not verified.
* Open-source implementations were not reviewed line by line.
* No empirical comparison or benchmark was run. The costs and benefits above are
  drawn from the sources and from the repository's own tests.
* Framework behaviour is described from the documentation as read on the research
  date. Framework versions may have changed since.

## Durable-state, approval, and consensus findings (second pass)

These findings informed the durable-intelligence upgrade. Each is marked with how its
source was read. Excerpt-only findings are design inputs, not verified claims about the
full documents.

1. **Record intent before a side effect, and record the outcome after it.** S8 (excerpt)
   and S7 (excerpt) both describe writing an intent record before an external effect and
   using an idempotency key. The supervisor now commits a *started* marker before each
   dispatch. On resume, a started but unfinished **non-idempotent** step is recorded as
   `unknown_outcome` and is not re-executed. An idempotent step may be re-run.
2. **A checkpoint alone does not make a side effect safe.** S8 and S9 (excerpts) state
   this. The checkpoint here is a record of what happened. It is not a guarantee that
   nothing happened.
3. **Checkpoint with integrity.** S9 (excerpt) recommends storing a key with the
   checkpoint. Checkpoints here carry a sha256 of their payload, and a mismatch refuses
   the resume.
4. **Approval as a gate in front of dispatch, not inside the worker.** The existing
   ApprovalService is reused. Gated steps are parked as WAITING before dispatch, and
   dispatch is refused without a gate (fail closed). This follows the code-orchestrated
   pattern in S2 (fetched), in which the orchestrator decides control flow.
5. **Evaluator loops need explicit exit criteria.** S5 (excerpt) describes a loop with an
   exit condition. Consensus here has no loop. It returns `no_quorum` or `no_consensus`
   rather than guessing, and a winner needs a strict supermajority.

Not adopted: an external workflow engine (for example Temporal or a LangGraph
runtime). The durable state uses the existing SQLite store, so no new framework
dependency is added.
