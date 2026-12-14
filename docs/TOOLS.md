# Tools

A tool is a pure, stateless callable with a declared input schema. Agents
never call tools directly: every invocation — a step of a tool plan or a tool
call proposed by a model — passes the same gate (grant, approval, enable
state, schema validation, bounded execution, output validation) before the
tool body runs.

Code: `agent_core/tools/` (contracts, registry, validation, built-ins, memory
tools, governance, extensions) and `agent_core/permissions/policy.py` (the
decision). See [`SECURITY.md`](SECURITY.md) for the guarantees and
[`API.md`](API.md) for the HTTP surface.

## The contract

```python
class Tool(Protocol):
    @property
    def spec(self) -> ToolSpec: ...

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult: ...
```

* `ToolSpec` — declarative metadata (below). Frozen.
* `ToolContext` — read-only: `task_id`, `agent_id`, `session_id`, `trace_id`.
* `ToolResult` — `ok`, `output`, `error`. Build with
  `ToolResult.success({...})` or `ToolResult.failure(code, message, **details)`.
* `ToolError(code, message, **details)` — raised **inside** a tool to return a
  structured failure (`ToolError("division_by_zero", "…")`).
  `ToolError(code, message, retryable=True)` marks a failure transient; the
  task is then retried when attempts remain.

Execution never raises across the interface: a `ToolError` becomes a failure
result with that code, any other exception becomes `internal_tool_error`
(the exception message is not leaked). A tool that returns something other
than a `ToolResult` violates the contract and raises `ToolExecutionError`.

### `ToolSpec`

| Field | Type | Meaning |
|---|---|---|
| `name` | `str` | unique in the registry; extension tools must be `<extension>.…` |
| `description` | `str` | shown to operators and, for granted tools, to models |
| `input_schema` | `dict` | schema-subset the arguments must satisfy |
| `output_schema` | `dict` | schema-subset a **successful** result must satisfy; `{}` = not checked |
| `sensitive` | `bool` | always requires an operator approval |
| `risk` | `RiskLevel` | `low` / `medium` / `high` / `critical` |
| `version` | `str` | free-form, default `"1.0"` |
| `tags` | `tuple[str, ...]` | free-form labels |
| `timeout_seconds` | `float \| None` | bounds one invocation; `None` = no tool-level limit |

`spec.requires_approval` is `sensitive or risk >= high`. The risk level is
declared by the tool author and never inferred from code; it travels with the
permission decision and is recorded on the approval request
(`approval.requested`, `approvals.risk`).

## The gate

The same sequence runs for a tool-plan step (`runtime/executor.py`) and for a
model proposal (`runtime/model_executor.py`):

```
arguments ($from references already resolved)
   │
   ├─ 1. registry lookup            not registered  ─▶ task fails  tool_not_found
   ├─ 2. approval lookup            only for approval-gated tools; only an approval
   │                                   stored for exactly these arguments is considered
   ├─ 3. check_tool_permission      grant + approval decision (default-deny)
   │        ├─ not granted                          ─▶ permission_denied
   │        ├─ approval_required / consumed /       ─▶ park: waiting_approval with a
   │        │  arguments_mismatch                      (new) pending approval
   │        └─ rejected / expired / cancelled        ─▶ permission_denied
   ├─ 4. agent must be `busy`       suspended etc.  ─▶ agent_unavailable
   ├─ 5. tool budget                tool_calls >= max_tool_calls_per_task
   │                                                ─▶ tool_budget_exceeded
   ├─ 6. task deadline              remaining <= 0 ─▶ timed_out
   └─ 7. registry.execute           enable state → input validation →
                                       bounded execution → output validation
```

Notes on the order:

* Argument references (`{"$from": …}`) are resolved **before** the gate, so
  the grant check, the approval request and the recorded execution all see the
  resolved values.
* A denial is recorded as a failed `ToolExecution` (`permission_denied`,
  `duration_ms = 0`) and a `tool.denied` event — a denial is auditable.
* An invocation is recorded as a `ToolExecution` and a `tool.executed` event
  whatever its outcome. The task's tool-call counter is incremented when the
  call ran: on success for a plan step, and for a model proposal whatever the
  result (a failed proposal tool call is counted before the task fails with
  the tool's error code).
* The effective timeout is `min(tool timeout, remaining task deadline)`.

### Approval binding

An approval authorizes **one** invocation with **exactly** the arguments it
was requested for:

* the approval must belong to the same task and the same tool;
* its stored arguments must be structurally equal to the arguments about to
  run (`arguments_equal`: object key order ignored, arrays ordered, scalars
  type-strict — `true ≠ 1`, `1 ≠ 1.0`; a missing or extra key never matches;
  `None` never matches);
* an approval is single-use: it is consumed by the invocation whether the tool
  succeeded or failed, so a retry or a second identical call needs a fresh
  approval;
* an approval never substitutes for a grant.

`approval_required`, `approval_consumed` and `approval_arguments_mismatch` all
lead to a **new** approval request (the task parks in `waiting_approval`); a
rejected, expired or cancelled approval is a hard denial.

## The registry

`ToolRegistry` owns registration, lookup, the enable state, schema access and
bounded execution. It performs no permission checks itself.

| Method | Behaviour |
|---|---|
| `register(tool)` | name must be unique (`ConflictError` otherwise) |
| `unregister(name)` | removes the tool and its disabled mark |
| `has(name)` / `get(name)` / `spec(name)` | lookup; unknown → `ToolNotFoundError` (HTTP 404) |
| `list_specs()` | every registered spec, sorted by name |
| `is_enabled(name)` | registered and not disabled (unknown → `False`) |
| `set_enabled(name, *, enabled)` | returns whether the state changed; unknown → `ToolNotFoundError` |
| `validate(name, arguments)` | input validation only |
| `effective_timeout(name)` | `spec.timeout_seconds`, else the registry default, else `None` |
| `execute(name, arguments, context, *, timeout_seconds=None)` | returns `(ToolResult, duration_ms)` |

`execute` in order: refuses a disabled tool → validates the arguments →
runs the body (inline, or on a daemon thread when a timeout applies) →
validates a successful result against `output_schema`.

### Failure codes

| Code | Source | Meaning |
|---|---|---|
| `tool_disabled` | registry | the tool is disabled; its body never runs |
| `invalid_arguments` | registry | input does not match `input_schema` (details carry the path) |
| `tool_timeout` | registry | the call outlived its timeout; the late result is discarded |
| `invalid_output` | registry | a successful result does not match `output_schema`; details carry the path, never the output |
| `internal_tool_error` | registry | unexpected exception; `details.error_type` only, no message |
| the tool's own code | `ToolError` | e.g. `division_by_zero`, `memory_unavailable` |

`tool_disabled` and `invalid_output` are deterministic and are never retried
automatically. `tool_timeout` and `internal_tool_error` are retried
automatically, and so is a tool error with `details.retryable = true`, as
long as the task has attempts left.

### Timeouts contain, they do not kill

With a timeout the call runs on a dedicated daemon thread and the registry
waits at most that long. Python cannot preempt a thread: the late result is
discarded and the tool must tolerate that (no unbounded writes after
returning). The timeout is a liveness control; the approval gate is the
security boundary.

### Enable state

A disabled tool stays registered and discoverable, but

* `execute` refuses it with `tool_disabled` before the body runs;
* it cannot be newly granted to an agent (`409 tool_disabled`, stored grants
  unchanged; earlier grants become effective again when it is re-enabled);
* it is not advertised to a model;
* `GET /v1/tools`, `GET /v1/tools/{name}` and
  `GET /v1/agents/{id}/configuration` report `"enabled": false`.

The state is **process-local**: it is not persisted and is lost on restart.

### Schema subset (inputs and outputs)

Supported keywords: `type` (one type or a list such as `["string", "null"]`),
`properties`, `required`, `additionalProperties` (`false` by default — unknown
keys are rejected; a schema object is validated against), `enum`,
`minLength` / `maxLength`, `minimum` / `maximum`, `items`, `maxItems`,
`maxProperties`. A boolean is never accepted for `integer` / `number`.

Not supported: `oneOf` / `anyOf` / `allOf`, `pattern`, `format`, `$ref`,
`minItems`, `default`. Validation errors carry the path to the offending
value (`$.title`, `$.tags[2]`, `$.data.count`).

## Built-in tools

Registered by `make_default_registry()`:

| Tool | Sensitive | Risk | Approval | Input | Output |
|---|---|---|---|---|---|
| `echo` | no | `low` | no | `{message: string(1..2000)}` | `{message}` |
| `time.now` | no | `low` | no | `{}` | `{utc: ISO-8601}` |
| `math.evaluate` | no | `low` | no | `{expression: string(1..256)}` | `{result: number}` |
| `text.summarize` | no | `low` | no | `{text: string(1..10000), max_words?: int(1..100, default 20)}` | `{words, characters, preview}` |
| `mock.publish_report` | **yes** | `high` | **yes** | `{title: string(1..200), body: string(1..5000), channel?: mock-email \| mock-slack \| mock-webhook}` | `{published, channel, title, body_length, simulated, task_id}` |

All built-ins are deterministic and side-effect free; `mock.publish_report`
simulates an external publication and exists to demonstrate the approval
gate. `math.evaluate` parses with `ast` and allows only numeric literals and
`+ - * / // % **` with unary signs — no names, calls, attributes or
subscripting; exponent (≤ 12), base and result (≤ 1e18) magnitudes are bounded.
Its failure codes: `invalid_expression`, `unsupported_expression`,
`expression_too_large`, `division_by_zero`, `result_too_large`.

### Memory tools

`memory.remember` (risk `medium`) and `memory.recall` (risk `low`) are
registered on the **container's** registry, not in `make_default_registry()`,
and act as the executing agent in the executing session. They are ordinary
tools: an agent must be granted them and every call passes the gate.

| Tool | Input | Output |
|---|---|---|
| `memory.remember` | `content` (1..8000, required), `kind` (`fact` \| `preference` \| `note` \| `summary` \| `episodic` \| `working`), `key` (1..128), `scope` (`agent` \| `session`), `tags` (≤ 20), `importance` / `confidence` (0..1), `data` (≤ 50 properties), `ttl_seconds` (1..31536000), `on_conflict` (`supersede` \| `keep_existing` \| `merge`) | `{memory_id, created, superseded_id, key, scope, kind, version, expires_at}` |
| `memory.recall` | `query` (1..2000, required), `limit` (1..20, default 5), `kind`, `tags` (≤ 20), `scope` (`agent` \| `session` \| `shared`) | `{memories: [{id, scope, kind, key, content, data, tags, importance, confidence, score, updated_at}], count}` |

They can never write a `shared` record or another agent's record, and
`memory.recall` returns only records the acting agent may read. Without a
memory service they fail with `memory_unavailable`. See
[`MEMORY.md`](MEMORY.md).

## Grants

Grants are **default-deny**: an agent with an empty `allowed_tools` can call
nothing. A grant is a tool name in `agent.allowed_tools`; the number of calls
per task is bounded by `max_tool_calls_per_task` (0..1000, default 10).

Grants are validated whenever they are set — at registration
(`POST /v1/agents`), on an operator update
(`PUT /v1/agents/{id}/permissions`) and at initialization
(`POST /v1/agents/{id}/initialize`):

| Problem | Result |
|---|---|
| unknown tool | `404 tool_not_registered` (`details.tools`) |
| disabled tool | `409 tool_disabled` (`details.tools`), stored grants unchanged |

There is no endpoint that lets an agent grant itself tools. The effective
policy of an agent is visible at `GET /v1/agents/{id}/configuration`
(`effective_permissions`, granted `tool_schemas`).

## Governance (operator)

| Endpoint | Purpose |
|---|---|
| `GET /v1/tools` | every registered tool with schema, `risk`, `requires_approval` and `enabled` |
| `GET /v1/tools/{name}` | one tool; unknown → `404` |
| `PATCH /v1/tools/{name}` | operator key; `{"enabled": true \| false}` |

A change emits `tool.enabled` or `tool.disabled` (aggregate `tool`, payload
`tool_name`, `enabled`, `risk`, `actor`); setting the state a tool already has
emits nothing. `ToolGovernanceService` is the audited door to the registry's
enable state.

## Extensions

Third-party tools can only enter through `ExtensionHost`. An extension is a
named, versioned bundle (`ExtensionManifest`: `name`, `version`,
`description`, `capabilities`) that provides one or more tools
(`ToolExtension` Protocol).

`ExtensionHost.activate(extension)` registers its tools only when **all** of
these hold:

1. the name matches `^[a-z0-9][a-z0-9_.-]{0,63}$` and is on
   `AGENT_CORE_EXTENSION_ALLOWLIST` (empty by default → nothing can be
   activated);
2. every declared capability — `filesystem`, `network`, `browser`,
   `terminal`, `external_service`, `memory` — is in
   `AGENT_CORE_EXTENSION_CAPABILITIES` (empty by default);
3. the extension is not already active;
4. it provides at least one tool and every tool name starts with
   `<extension>.`, so it can never shadow a built-in;
5. registration is all-or-nothing: a failure unregisters what was added.

Every extension tool is wrapped in a proxy that forces `sensitive = true` and
a risk of at least `high`, whatever the extension declares — an operator
approval is mandatory for each invocation.

Activation and deactivation are audited (`extension.activated` /
`extension.deactivated`, audit category `permissions`). Activation is a
programmatic call (`container.extensions.activate(extension)`); there is no
HTTP endpoint for extensions. **No extension ships with this repository.**
The host is admission control, not a sandbox: admitted code runs in the
API/runtime process with its privileges.

## Writing a tool

```python
from collections.abc import Mapping
from typing import Any

from agent_core.tools.base import ToolContext, ToolError, ToolResult, ToolSpec


class WordCountTool:
    spec = ToolSpec(
        name="text.word_count",
        description="Count the words in a text.",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 10000}},
            "required": ["text"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {"words": {"type": "integer"}},
            "required": ["words"],
            "additionalProperties": False,
        },
    )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        text = str(arguments["text"])
        if not text.strip():
            raise ToolError("empty_text", "text contains no words")
        return ToolResult.success({"words": len(text.split())})


registry.register(WordCountTool())
```

Guidelines:

* keep it pure and side-effect free unless it is declared `sensitive` with a
  risk of at least `high`; a tool that can cause real effects must never run
  without an approval;
* declare `output_schema` — the registry then refuses a result that does not
  match, and the mismatch is reported by path, not by echoing the output;
* return structured failures (`ToolError`), never raise arbitrary exceptions;
  mark a failure `retryable=True` only when a later attempt can succeed;
* tolerate timeouts: a call that outlives its deadline is abandoned, not
  killed;
* never accept or return credentials; arguments are recorded in the execution
  history and the audit trail.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `AGENT_CORE_EXTENSION_ALLOWLIST` | empty | extension names that may be activated |
| `AGENT_CORE_EXTENSION_CAPABILITIES` | empty | capabilities an extension may declare |

Everything else that governs tool use is per agent (`allowed_tools`,
`max_tool_calls_per_task`), per tool (`sensitive`, `risk`,
`timeout_seconds`, schemas) or per task (`timeout_seconds`). See
[`CONFIGURATION.md`](CONFIGURATION.md).

## Limitations

* Enable state is process-local and per registry.
* The extension host is admission control, not a sandbox; extensions run
  in-process.
* Risk levels are declared, never inferred; an extension's level is only
  raised, never trusted to be lower.
* Output validation checks shape after the tool has run; it contains the
  result, it does not prevent side effects.
* Timeouts do not preempt tool code.
* The schema subset is small (see above).
* Tools share the process, the SQLite connection and the registry with the
  API and the worker.

## Tests

`tests/unit/test_tools.py` (registry, built-ins), `test_tool_risk.py` (risk
matrix and runtime), `test_tool_governance.py` (enable state, grants, runtime,
model runner, API), `test_tool_output_validation.py`,
`test_timeouts.py`, `test_permissions.py` (policy and argument binding),
`test_extensions.py` (host), `test_memory_tools.py`,
`test_approval_atomicity.py`.
