# Request lifecycle: model-backed task

This document traces one model task from HTTP request to persisted result. It
covers the happy path, the sensitive-tool approval path, and failure paths.

A model task is a task whose `input` contains `"prompt"`:

```json
{"prompt": "Summarize the notes", "provider": null, "model": null, "max_output_tokens": null}
```

## High-level flow

```
HTTP POST /v1/tasks                         (create, input validated)
HTTP POST /v1/tasks/{id}/execute            (enqueue + execute)
  └─ SequentialRuntime.execute
       ├─ lock task, claim queued → running (atomic CAS)
       ├─ agent → busy
       ├─ detect input has "prompt" → ModelTaskRunner.run_task
       │     ├─ parse input (ModelTaskPlan)
       │     ├─ append user prompt to transcript (deduped)
       │     ├─ build ModelContext (system separate, budget, redaction)
       │     ├─ route + call provider (retries, fallback)
       │     ├─ persist ModelInvocation (metadata only) + assistant message
       │     ├─ persist ToolProposals (if any)
       │     └─ gate each proposal (permissions + approvals)
       ├─ finalize task succeeded/failed or park waiting_approval
       └─ release agent
```

## Step by step (happy path, no tool calls)

1. **Create task** — `POST /v1/tasks` validates `input` via
   `validate_task_input` (model task keys, bounds), validates agent/session
   ownership and session status, persists the task in `created`, records a
   transition and emits `task.created`. Invalid model input → `400
   validation_error`.

2. **Execute** — `POST /v1/tasks/{id}/execute` enqueues a `created` task then
   calls `SequentialRuntime.execute`. The runtime takes a per-task lock, sets
   the agent `busy`, and atomically claims the task (`queued → running`).

3. **Dispatch** — `_run_task` sees `"prompt"` in the task input and calls
   `ModelTaskRunner.run_task`.

4. **Load context** —
   - `parse_model_task_input` yields a `ModelTaskPlan`;
   - the agent and session are loaded;
   - the user prompt is appended to the session transcript through
     `ConversationService.append` with `dedupe_key = task:<id>:prompt`
     (re-running never duplicates it; `system` role is rejected here);
   - memory: `MemoryService.search` as the agent inside the session returns
     the permitted records that match the prompt (lexical BM25 + importance,
     confidence and recency, at most `AGENT_CORE_MEMORY_RETRIEVAL_LIMIT`);
     they are formatted as a budgeted `<stored_memory>` section and appended
     to the system instructions — never to the transcript. A retrieval
     failure logs `model.memory_retrieval_failed` and the task continues
     without memory. See [`MEMORY.md`](MEMORY.md).

5. **Build `ModelRequest`** — `ModelContextBuilder.build(system_prompt,
   history=transcript, tools=granted_tool_definitions, max_output_tokens)`:
   - the system prompt (with the memory section, when there is one) is
     redacted and kept separate from messages;
   - transcript messages are redacted and ordered oldest→newest; invalid roles
     are skipped; tool-call arguments are redacted;
   - tool definitions are included **only** for tools already granted to the
     agent (ungranted tools are never advertised — and are denied anyway);
   - if history exceeds the budget the configured truncation strategy applies
     (or `ContextOverflowError` is raised for `error`);
   - a fresh `request_id` is generated; `provider`/`model` come from the task
     input, else the agent preference, else `None` (router defaults);
   - `ModelRequirements` capture streaming, tool-call support, and min
     context/output tokens.
   - `model.request_started` event + `model.context_built` log (metadata
     counts/tokens, including `memory_records` / `memory_tokens`, never
     prompt or memory content).

6. **Route and call** — `ModelRouter.generate` (or `.stream` if streaming):
   deterministic candidate selection (see [`ROUTING.md`](ROUTING.md)), then
   the provider call under its retry policy. Retryable failures are retried
   with bounded backoff; fallback is used only when configured and the error
   is fallback-eligible. A routing failure (`NoCompatibleProviderError` /
   `UnsupportedCapabilityError`) records a failed `ModelInvocation`
   (`request_status=not_sent`) and fails the task. A provider failure records
   attempt/retry counts, error classification, and (if available) the attempted
   candidates, then fails the task. The agent is released.

7. **Normalize and persist** — a successful `ModelResponse` is mapped to a
   `ModelInvocation` (`status=succeeded`, request/response status, finish
   reason, usage, latency, attempts/retries, routing decision) and persisted —
   **metadata only**, no prompt or response text. The assistant `Message` is
   appended to the transcript (content + structured `tool_calls` + metadata:
   request_id, provider, model, finish_reason, usage, model_invocation_id),
   deduped by `task:<id>:assistant`. `model.response_received` event + log.

8. **No proposals** — the task is finalized `succeeded` with a normalized
   result:
   ```json
   {"type": "model", "text": "...", "provider": "mock", "model": "mock-fast",
    "request_id": "req_...", "model_invocation_id": "minv_...",
    "finish_reason": "stop", "usage": {...}, "proposals": [],
    "tool_executions": 0}
   ```

## Sensitive tool-call path (approval gate)

If the model response contains tool-call proposals:

1. All proposals (up to `MAX_PROPOSALS_PER_TASK = 10`) are persisted for the
   task via `ProposalService.create_many` (ordered positions, status
   `pending`, `proposal.created` events). Persistence is idempotent per task.

2. `_process_proposals` iterates the first non-terminal proposal and evaluates
   it exactly like the Phase 1 runtime:
   - unknown tool → proposal `denied`, task fails `tool_not_found`;
   - read the latest approval for `(task_id, tool_name)` **only if its stored
     arguments are structurally equal** to the proposal arguments;
   - `check_tool_permission(agent, spec, task_id, arguments, approval)` —
     default-deny; sensitive tools require a matching approved approval;
   - `agent not busy` → denied; `tool_calls >= max_tool_calls_per_task` →
     cancelled, task fails `tool_budget_exceeded`;
   - **allowed** → execute once via the registry (schema-validated), persist
     the `ToolExecution`, mark the proposal `executed` (linking `approval_id`
     and `execution_id`), cancel/skip any budget overrun, consume the
     approval, and append a deduped `tool` transcript message. A tool error
     fails the task with the tool's structured error;
   - **approval needed** (`approval_required`, `approval_consumed`,
     `approval_arguments_mismatch`) → request a fresh approval if none matches
     the exact arguments, mark the proposal `awaiting_approval` with the
     `approval_id`, transition the task `running → waiting_approval`, release
     the agent, and return `ExecutionReport(task, pending_approval_id)` —
     **nothing is executed yet**;
   - **hard denial** (grant missing, approval rejected/expired/cancelled) →
     record a denial (`ToolExecution ok=false`, `tool.denied`), mark the
     proposal `denied` (or `rejected` for a rejected approval), fail the task
     `permission_denied`.

3. **Approval decision and resume** — the operator approves or rejects the
   approval (`POST /v1/approvals/{id}/decision`, operator key required). The
   decision is an atomic CAS (`pending → approved/rejected`). Then
   `POST /v1/tasks/{id}/resume` calls `resume_after_approval`:
   - the task is re-claimed from `waiting_approval`; the model is **not**
     called again (no duplicate invocation);
   - `ModelTaskRunner.continue_task` re-reads the proposals and continues
     from the parked proposal: approved → executes once and consumes the
     approval; rejected → proposal `rejected`, task fails `permission_denied`;
   - remaining proposals then proceed in order; when none remain the task
     is finalized `succeeded`.

Single-use approvals, exact-argument binding, and terminal proposal
immutability are the same Phase 1.1 guarantees; a second resume of a
finished task is refused (`duplicate_execution`), so nothing executes twice.

## Failure paths

| Failure | Invocation record | Task outcome |
|---|---|---|
| No compatible provider / unsupported capability | `failed`, `request_status=not_sent`, classification `routing` | `failed`, `no_compatible_provider` / `unsupported_capability` |
| Provider error after retries/fallback | `failed`, `request_status=sent`, attempts/retries, error code/classification, `routing.explanation` | `failed` with the normalized error code |
| Context overflow | no invocation record | `failed`, `context_overflow` |
| Model proposes ungranted tool | invocation succeeded | `failed`, `permission_denied`; proposal `denied` |
| Sensitive proposal | invocation succeeded | `waiting_approval` until decided; then executed or `failed`/`permission_denied` |
| Unexpected runtime exception | — | `failed`, `runtime_error` (exception text never stored) |

## What is persisted

- `messages`: user prompt, assistant response (content + tool-call proposals),
  and one `tool` message per executed proposal (deduped per task/proposal).
- `model_invocations`: provider, model, request_id, task/session/agent ids,
  request_status, response_status, finish_reason, provider_request_id, usage,
  latency_ms, attempts, retry_count, error_code/classification/message,
  routing decision JSON, streamed flag, created_at. **No prompt text, no
  response text, no credentials.**
- `tool_proposals`: ordered proposals with status, `approval_id`,
  `execution_id`, timestamps.
- `tool_executions`: every allowed execution and every recorded denial.
- `events`: `model.request_started`, `model.routed`, `model.response_received`,
  `model.request_failed`, `message.appended`, `proposal.*`, `tool.executed`,
  `tool.denied`, task transitions, approval events. Events carry ids/counts/
  classifications, never prompt content.

## Deliberately absent

- No autonomous loop: the model is called once per task; tool results are
  stored in the transcript but not sent back to the model in the same task.
- No learned semantic memory or memory loop: the current hybrid retriever
  combines lexical BM25 with a deterministic local feature hash, not a
  pretrained semantic model. Records are injected as data; nothing summarises
  or rewrites them, and the model is not asked to decide what to remember (an
  agent can be granted the `memory.remember` tool for that).
- No real side-effect tools: only safe mock tools exist; `mock.publish_report`
  is a sensitive mock gated by approval.
