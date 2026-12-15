# Model routing guide

`agent_core/providers/router.py` implements a deterministic `ModelRouter` that
selects a provider/model for each `ModelRequest` and either calls it (with
bounded retries and explicit fallback) or fails with a clear, structured
error. Routing decisions are explained in logs and persisted in invocation
metadata.

## What routing considers

1. **Requested model/provider** — from the task input
   (`{"prompt": ..., "provider": ..., "model": ...}`) or the agent's
   `preferred_provider` / `preferred_model`.
2. **Defaults** — `AGENT_CORE_MODEL_PROVIDER` / `AGENT_CORE_MODEL` from
   configuration.
3. **Explicit fallback configuration** — `AGENT_CORE_PROVIDER_FALLBACKS`
   (`provider:model,provider:model`), tried in order. Empty by default.
4. **Provider availability** — enabled, credentials present, not in a failure
   cooldown (`ProviderRegistry.health`).
5. **Capabilities** — model exists on the provider and supports what the
   request requires: `streaming`, `structured_output`, `tool_calls`,
   `max_context_tokens` ≥ `min_context_tokens`, `max_output_tokens` ≥ the
   request's `max_output_tokens` / `min_output_tokens`.
6. **Cost metadata** — when a model declares per-1k input/output pricing the
   router records a `cost_estimate_usd` on the result from that metadata. The
   router does **not** choose a cheaper model automatically or claim cost
   optimization; no automatic cost-based routing is implemented.

The selection is fully deterministic: candidates are evaluated in a fixed
order (requested/default candidate first, then configured fallbacks) and the
first compatible candidate wins.

## How candidates are built

`_requested_identity` resolves the requested provider/model/source:

| Request | Resolution |
|---|---|
| `provider` + `model` given | that pair, source `requested` |
| only `model` given | every registered provider that exposes that exact model name (in registration order), source `requested` |
| only `provider` given | that provider's configured/default model, source `default` |
| neither | configured default provider+model, source `default` |

Then the fallback pairs from `FallbackPolicy` are appended (source `fallback`).
Nothing else is ever substituted: a candidate must match an exact model name.

## Compatibility evaluation

For each candidate the router produces a `CandidateEvaluation`
(`provider`, `model`, `source`, `compatible`, `reasons`). Incompatibility
reasons are explicit strings, e.g.:

- `provider_not_registered`
- `provider_unavailable:<reason>` (e.g. `disabled_by_configuration`,
  `missing_credentials`, `cooldown_after_failures`)
- `model_not_found`
- `missing_capability:<name>` (e.g. `missing_capability:streaming`)
- `max_output_tokens_exceeds_model_limit:<requested>><limit>`

## Errors when nothing fits

- `NoCompatibleProviderError` (`409`, code `no_compatible_provider`): no
  candidate is usable — no provider registered, unknown provider/model, or all
  candidates are unavailable. `details` includes the candidate list and
  reasons.
- `UnsupportedCapabilityError` (`409`, code `unsupported_capability`): a model
  exists for at least one candidate, but capabilities are missing.
- `ProviderNotFoundError` (`404`): a name was not registered when looked up
  directly (e.g. via the registry API).

The router never silently picks a different model than the requested or
configured one.

## Routing explanation

Every decision produces a `RoutingDecision` with `provider`, `model`,
`source` (`requested`/`default`/`fallback`), an `explanation` string (e.g.
`selected mock/mock-fast (requested); skipped backup/backup-model
(missing_capability:streaming)`), and the full candidate evaluations. It is:

- logged as `router.decision` (INFO) with request id and candidate reasons;
- returned by `POST /v1/models/route` (a **dry run** — no provider is called);
- persisted on `ModelInvocation.routing` (provider/model/source/explanation/
  candidates) for every model task;
- emitted in `model.routed` events.

Prompt content is never included in routing logs.

## Retries

Each provider has a `RetryPolicy` (`max_attempts`, `base_delay_seconds`,
`max_delay_seconds`) derived from its `ProviderConfig`
(`max_retries` + 1 attempts, default 3 attempts). `run_with_retries` retries
only **retryable** normalized errors (rate limit, timeout, unavailable) with
exponential backoff capped at `max_delay_seconds`, honoring `Retry-After` as a
minimum delay. Non-retryable errors (authentication, invalid request, invalid
response, stream interruption) are not retried.

Model generation is treated as idempotent/side-effect-free, so retrying it is
safe; `run_with_retries(..., idempotent=False)` never retries (used for any
operation with external side effects).

On exhaustion the last normalized error is raised with `details.attempts`,
`details.retries` and `details.attempted_candidates` attached, which the
runtime persists on the failed `ModelInvocation`.

## Fallback

Fallback happens **only** when explicitly configured and only when the error
is fallback-eligible (`authentication`, `rate_limit`, `timeout`,
`unavailable`, `invalid_response`). `invalid_request` and
`stream_interrupted` are not fallback-eligible.

The router tries each compatible candidate in order; if a later candidate
serves the request, the returned `RoutedResult.decision` names the serving
candidate with `source="fallback"` and an explanation recording that the
earlier candidate(s) failed, and `RoutedResult.attempted` lists every
candidate tried. This is persisted so a fallback is always visible, never
silent.

## Streaming routing

`ModelRouter.stream(request)` returns `(chunks_iterator, RoutedStream)`.
Current behaviour (implemented, with a known limitation):

- it selects the first compatible candidate that supports streaming (requires
  the `streaming` capability via `plan`/`ModelRequirements`), calls
  `provider.stream`, and wraps failures: a failure **before** any chunk is
  raised as the normalized provider error; a failure **after** partial output
  is raised as `ProviderStreamError` (`partial_output: True`) and never
  retried.
- **Limitation:** `stream()` does not currently fall back to a second
  candidate after the first candidate fails (the `allow_stream_fallback`
  constructor flag is reserved and unused). For model tasks with streaming
  enabled, a failed stream surfaces as a task failure unless a non-streaming
  request is retried. See [`LIMITATIONS.md`](LIMITATIONS.md).

Non-streaming `generate()` does support cross-candidate fallback.

## Configuration summary

| Variable | Effect |
|---|---|
| `AGENT_CORE_MODEL_PROVIDER` / `AGENT_CORE_MODEL` | default provider/model |
| `AGENT_CORE_PROVIDER_FALLBACKS` | explicit `provider:model` fallback list |
| `AGENT_CORE_MODEL_MAX_RETRIES` | retries per provider call (default 2 → 3 attempts) |
| `AGENT_CORE_MODEL_RETRY_BASE_DELAY_SECONDS` | exponential backoff base |
| `AGENT_CORE_MODEL_TIMEOUT_SECONDS` | per-request timeout |
| `AGENT_CORE_MODEL_STREAMING` | request streaming |
| `AGENT_CORE_MODEL_MAX_OUTPUT_TOKENS` | default output cap / requirement |

See [`CONFIGURATION.md`](CONFIGURATION.md) for full details and bounds.
