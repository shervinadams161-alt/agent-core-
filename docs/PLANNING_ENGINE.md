# Multi-Step Planning Engine

`agent_core/planning/` turns a goal into a **verified** multi-step plan — a
bounded, dependency-ordered list of tool steps — persists it, and executes it
on the canonical task runtime.  The engine is deliberately small: it adds plan
*generation*, *deterministic verification* and *revision*; it does not add a
second executor, a second permission gate or a second persistence store for
execution state.

## Why an external verifier

LLM-written plans fail in predictable ways: unknown tools, cycles and
forward dependencies, arguments that violate the tool schema, references to
steps that are not declared, more steps than the runtime will execute.  Asking
the model to check its own plan is unreliable, so the engine follows the
"propose, then verify deterministically, then repair with the exact issues"
pattern:

1. a **planner** produces candidate steps (deterministic decomposition, an
   explicit step list, or a model-generated JSON document);
2. the **verifier** checks the candidate against the live world — tool
   registry state, the agent's grants, the tool input schemas, the graph — and
   returns every issue with a stable machine code;
3. on failure the exact issues are fed back to the planner and the attempt is
   repeated up to `MAX_REPAIR_ATTEMPTS` (2) times;
4. when the budget is exhausted the result is a typed
   `PlanInvalidError` (`422`, `error.code = "plan_invalid"`) carrying the
   issues, the attempts and the transcript.  An unverified plan is **never**
   persisted and **never** executed.

A plan is re-verified when an execution is launched, so a tool disabled or a
grant revoked after the plan was created stops the plan before anything runs.

## Modules

| Module | Responsibility |
|---|---|
| `agent_core/planning/spec.py` | Contracts: `PlanStep`, `PlanRecord`, `PlanStatus`, `PlanRevisionSummary`, `VerificationIssue`, `VerificationReport`, step-array parsing (`parse_plan_steps`), limits (`MAX_PLAN_STEPS = 20`, `MAX_PLAN_REVISIONS = 2`, `MAX_REPAIR_ATTEMPTS = 2`) |
| `agent_core/planning/verifier.py` | Deterministic `PlanVerifier` (no I/O, no clock, no randomness) |
| `agent_core/planning/planner.py` | `DeterministicPlanner`, `ModelPlanner`, and the bounded `plan_with_repair` loop |
| `agent_core/planning/store.py` | `SqlitePlanStore`: whole-plan JSON documents in the `plans` table (migration v8), optimistic on `(id, revision)` |
| `agent_core/planning/execution.py` | `PlanExecutor`: compile → task → enqueue → runtime; mirror the task outcome into the plan; cancel the linked task |
| `agent_core/planning/service.py` | `PlanningService`: `propose`, `create_plan`, `get_plan`, `list_plans`, `revise_plan`, `execute_plan`, `cancel_plan` |
| `agent_core/tasks/step_gates.py` | The `expect` gate language (shared by the plan verifier, the task parser and the runtime) |
| `agent_core/tasks/plan.py` | Canonical step contract extended with optional `expect` gates |

There are **no new environment variables**: the limits are constants in
`agent_core/planning/spec.py`.

## Plan contract

A plan step is the canonical task step plus nothing new:

```json
{"id": "draft", "tool": "echo", "arguments": {"message": "..."},
 "depends_on": [], "expect": {"path": "message", "exists": true}}
```

* `id` — `^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`, unique inside the plan.
* `tool` — a registered tool; must be enabled, granted to the bound agent (when
  one is bound) and the arguments must satisfy the tool's declared input
  schema.
* `depends_on` — ids of **earlier** steps.  The runtime executes steps in
  declaration order, so the verifier rejects any dependency declared later
  (`dependency_order`) with the exact offending step id; the repair loop
  reorders the steps.
* `arguments` — a `$from` reference leaf (`{"$from": "step", "path": "a.b"}`)
  may stand wherever a value is allowed; it must name a step declared in
  `depends_on`.  During verification a reference leaf is replaced by a
  schema-conformant placeholder; at run time the runtime resolves it just
  before the permission/approval gate and the canonical tool gate validates
  the resolved arguments against the same schema (an approval is therefore
  bound to the resolved value).
* `expect` — deterministic post-condition over the step's **own** output,
  evaluated after the tool succeeded and before the step is checkpointed
  (see below).

Structural problems in the step array (not an array, empty, more than 20
steps, non-object step, unknown step key, missing tool, malformed id,
duplicate id, `depends_on` shape, self-dependency, `$from` reference to an
undeclared step, malformed `expect`) are rejected by `parse_plan_steps` as
`ValidationError` before verification; everything that depends on the graph or
the live registry is a `VerificationIssue`.

### Verification codes

| Code | Meaning |
|---|---|
| `empty_plan` | no steps |
| `too_many_steps` | more than `MAX_PLAN_STEPS` (20) |
| `duplicate_step_id` | two steps share an id |
| `unknown_dependency` | `depends_on` names a step id that does not exist |
| `self_dependency` | a step depends on itself |
| `dependency_order` | a dependency is declared *after* the step that depends on it |
| `cycle` | the dependency graph has a cycle (message names the blocked steps) |
| `unknown_tool` | the tool is not registered |
| `tool_disabled` | the tool is registered but currently disabled |
| `tool_not_granted` | the bound agent is not granted the tool |
| `invalid_arguments` | arguments violate the tool's declared input schema |

### Programmatic gates (`expect`)

`expect` is a small deterministic predicate language, plain JSON, persisted
with the step (no code execution):

* one condition object, or a non-empty array of conditions (all must hold; at
  most `MAX_CONDITIONS = 20`);
* `path` — dot/bracket path into the step output (`"a.b[0]"`, empty means the
  whole output);
* operators: `equals` (type-aware JSON equality, `true ≠ 1`), `exists`,
  `contains` (substring of a string / member of a list), `in` (member of a
  literal list), and the numeric bounds `gte` / `lte` / `gt` / `lt`.

The canonical runtime evaluates the gates in `SequentialRuntime._run_step`
after the tool succeeded and **before** the `succeeded` checkpoint is written.
A violated gate fails the step and the task with
`error.code = "expectation_failed"` and structured details
(`condition`, `path`, `operator`, `expected`, `reason`); the failure is
deterministic and is never scheduled for retry.  Unknown condition keys, empty
conditions and malformed operands are rejected when the task or plan is
parsed, so an invalid gate is never persisted or executed.

## Planning strategies

| Strategy | Behaviour |
|---|---|
| `deterministic` | Explicit `steps` are parsed and verified.  Without `steps`, the goal is split on the same explicit separators the reasoning engine uses (newline, `;`, ` then `) into a linear chain of `echo` steps (at most 20). |
| `model` | A `ModelRequest` asks the router for a single JSON object `{"rationale": "...", "steps": [...]}` with the available tools (enabled and, when an agent is bound, granted) and their input schemas.  The answer is extracted (raw or fenced JSON), parsed with `parse_plan_steps`, verified, and repaired with the exact issues up to `MAX_REPAIR_ATTEMPTS` times.  No silent fallback: an unrepairable plan is a typed `plan_invalid` failure. |
| `auto` | The model when a router is configured; falls back to the deterministic planner **only** when the model cannot be used at all (no compatible provider / provider error / still invalid after repair).  The returned plan records which path produced it in `strategy` and `history[].rationale`. |

Model calls go through the same `ModelRouter` as every other model request
(deterministic selection, capability requirements, bounded retries, fallback
policy); the planner's response is a proposal, never a tool invocation.

## Persistence (migration v8)

`plans` (migration v8, `multi_step_plans`) stores one row per plan: `id`,
`goal`, `status`, `revision`, `strategy`, the current `steps_json`, the
`verification_json`, the `history_json` (one `PlanRevisionSummary` per
revision), the ownership/binding columns (`owner_agent_id`, `agent_id`,
`session_id`), the execution linkage (`task_id`, `pending_approval_id`,
`error`, `result`) and timestamps.  `SqlitePlanStore.save` is a
compare-and-set on `(id, revision)`, so a revision write and an executor
status write cannot overwrite each other.

## Execution

`PlanExecutor.execute`:

1. refuses a terminal plan (`409`) or a plan whose task is currently `running`
   (`409`);
2. resolves the agent and session (from the plan binding or the request) and
   re-verifies the steps against the live registry and the agent's grants
   (`422 plan_invalid` on failure);
3. on first execution compiles the steps into the canonical tool-plan task
   input (`{"steps": [...]}`), creates the task with
   `metadata = {plan_id, plan_revision, goal}`, enqueues it, marks the plan
   `executing` and emits `plan.started`;
4. runs (or resumes) the task through `SequentialRuntime.execute` — the same
   code path as `POST /v1/tasks/{id}/execute`;
5. mirrors the task outcome into the plan: `completed` (with the task result
   `{steps_executed, outputs}`), `failed` (with the task error, e.g.
   `expectation_failed`), `waiting_approval` (with the pending approval id),
   `retry_scheduled`, or `cancelled` when a concurrent cancel won — emitting
   the matching `plan.*` event.

A `waiting_approval` plan is resumed by calling execute again after the
approval decision (the pending approval is reported while undecided); a
`retry_scheduled` task is released by an explicit execute (past its backoff).
`cancel_plan` cancels the linked non-terminal task first (its pending
approvals, proposals and not-started steps are cancelled by the canonical task
service) and then marks the plan `cancelled`.

## Revision

`revise_plan` replaces the step list with a new revision (`plan.revision + 1`)
and returns the plan to `ready` with `task_id = null`:

* allowed from `ready`, `failed` or `cancelled`; a plan that is executing,
  waiting for approval, retry-scheduled or `completed` → `409`;
* bounded: at most `MAX_PLAN_REVISIONS = 2` revisions after the initial one
  (`409`, `details.code = "revision_limit"`);
* the new steps may be explicit, deterministic, or model-generated with the
  optional `feedback` and the previous steps as context — the same
  verification and repair loop applies, and the history entry records the
  feedback, strategy, provider/model and repair count.

## API

Six bearer routes, scoped `reasoning:read` for `GET` and `reasoning:write`
for `POST` (see [`API.md`](API.md) for the full contract):

| Method | Path |
|---|---|
| `POST` | `/v1/plans` |
| `GET` | `/v1/plans` |
| `GET` | `/v1/plans/{plan_id}` |
| `POST` | `/v1/plans/{plan_id}/execute` |
| `POST` | `/v1/plans/{plan_id}/revise` |
| `POST` | `/v1/plans/{plan_id}/cancel` |

With an agent token every plan is owner-scoped: listing returns only the
caller's plans and a foreign plan is indistinguishable from a missing one
(`404`).  `GET /v1/events?aggregate_type=plan&aggregate_id=…` is authorized
against the plan owner, and the `planning` audit category
(`GET /v1/audit?category=planning`, operator only) covers the plan events.

## Events and audit

| Event | When |
|---|---|
| `plan.created` | a verified plan is persisted (revision 1) |
| `plan.revised` | a new revision replaces the steps |
| `plan.started` | a task is materialized and execution begins |
| `plan.completed` | the plan's task succeeded |
| `plan.failed` | the plan's task failed or timed out |
| `plan.waiting_approval` | execution parked on a pending approval |
| `plan.retry_scheduled` | a transient failure scheduled a retry |
| `plan.cancelled` | the plan was cancelled |

The `planning` audit category groups exactly these event types; it is the
ninth audit category (`AUDIT_CATEGORIES`).

## Limits and non-goals

* plans are bounded to 20 steps, 20 dependencies per step, 20 gate conditions
  per step, 2 revisions and 2 repair attempts;
* planning is synchronous per request — there is no background planner queue;
* gate failure is terminal for the plan execution (no automatic replan): the
  operator or caller decides whether to `revise` and `execute` again;
* there is no parallel step execution — steps run in declaration order, with
  independent branches allowed to interleave only in that order;
* a plan's step list is immutable once persisted; every change is a new
  revision.
