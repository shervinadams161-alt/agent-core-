# Provider integration guide

This guide explains the `ModelProvider` abstraction, the three providers
implemented (a deterministic offline mock, a real Anthropic integration, and a
real Google Gemini integration via Google AI Studio), and how to add another
provider.

> **Implemented vs planned.** Implemented: the `ModelProvider` protocol,
> `MockProvider`, `AnthropicProvider` (Messages API via stdlib HTTP + SSE),
> `GeminiProvider` (Google AI Studio Gemini API via stdlib HTTP + SSE),
> `ProviderRegistry` with health tracking, config-from-env, retries and
> fallback (including pre-output fallback for streams). Planned / not
> implemented: other vendor providers, per-model cost optimization,
> provider-side prompt caching.

## The `ModelProvider` protocol

Defined in `agent_core/providers/base.py`. A provider is a small, stateless
object that knows about models and how to talk to one API:

```python
class ModelProvider(Protocol):
    name: str
    kind: str
    def models(self) -> tuple[ModelSpec, ...]: ...
    def capabilities(self, model: str) -> ModelCapabilities | None: ...
    def generate(self, request: ModelRequest) -> ModelResponse: ...
    def stream(self, request: ModelRequest) -> Iterator[StreamChunk]: ...
```

Key request/response types (all frozen dataclasses, JSON-serialisable):

| Type | Purpose |
|---|---|
| `ModelMessage` | One conversation turn (`user`/`assistant`/`tool`), optional tool-call proposals / tool-call id |
| `ModelRequest` | `request_id`, messages, optional separate `system` text, provider/model hints, `max_output_tokens`, `timeout_seconds`, `stream`, `requirements`, `tools`, `metadata`, `temperature`, `response_format` |
| `ModelCapabilities` | `max_context_tokens`, `max_output_tokens`, `streaming`, `structured_output`, `tool_calls`, optional pricing (`input_cost_per_1k_tokens`, `output_cost_per_1k_tokens`) |
| `ModelSpec` | Name + description + `ModelCapabilities` |
| `ModelUsage` | `input_tokens`, `output_tokens`, `total_tokens`, `estimated_cost_usd` |
| `ToolDefinition` | Name, description, JSON schema — built from a granted tool's spec |
| `ToolCallProposal` | Structured model tool call: `id`, `tool_name`, `arguments` |
| `ModelResponse` | Normalized reply: `request_id`, `provider`, `model`, `content`, `tool_call_proposals`, `finish_reason` (`stop`/`length`/`tool_calls`/`content_filter`), `usage`, `latency_ms`, `streamed`, `provider_request_id` |
| `StreamChunk` | `delta`, `index`, `done`, and on the final chunk `response` |
| `ModelRequirements` | What the caller needs: `streaming`, `structured_output`, `tool_calls`, `min_context_tokens`, `min_output_tokens` |
| `ProviderHealth` | Availability snapshot: status, available, reason, failure counts, cooldown, timestamps, last error/latency |

### Provider contract guarantees

- `generate` returns a **normalized** `ModelResponse` or raises a normalized
  `ProviderError` subclass (`agent_core/errors.py`). Provider-specific errors
  are mapped once, in the provider, keeping the upstream cause in `details`.
- `stream` yields zero or more delta chunks and exactly one final chunk with
  `done=True` and a complete `response`. If failure happens **after** a chunk
  was delivered the provider raises `ProviderStreamError`; partial output is
  never silently retried.
- Providers never log credentials or prompt content, and never mutate request
  messages. A provider only calls its model; it does not evaluate permissions,
  approvals or persistence — that is the runtime's job.

### Error classification

Every `ProviderError` carries `classification`, `retryable`,
`fallback_eligible` (see `agent_core/errors.py`):

| Class | Examples | Retryable | Fallback-eligible |
|---|---|---|---|
| `authentication` | 401/403, missing key | no | yes |
| `rate_limit` | 429 (honors `Retry-After`) | yes | yes |
| `timeout` | 408/504, socket timeout | yes | yes |
| `unavailable` | 5xx, 529 overloaded, connection error | yes | yes |
| `invalid_response` | unparseable body, bad shape | no | yes |
| `invalid_request` | 400/404/422 (bad request from us) | no | no |
| `stream_interrupted` | failure after partial streamed output | no | no |

## Built-in providers

### `MockProvider` (default; deterministic, offline)

Registered automatically as `mock` when no other provider is configured (or
listed in `AGENT_CORE_MOCK_PROVIDERS`). It is fully deterministic so tests and
the demo need no network.

Models: `mock-basic` (1024 context / 256 output; no streaming, structured
output or tools; no pricing), `mock-fast` (8192/1024, all capabilities,
pricing metadata), `mock-large` (128000/4096, all capabilities, pricing).

Behaviour for the last `user` message:

| Input | Response |
|---|---|
| `TOOL_CALLS: [{"tool": "...", "arguments": {...}}]` (only if the model supports tool calls) | proposals with ids `mock_call_1..n`, `finish_reason="tool_calls"`, empty content |
| `JSON: {...}` (only if the model supports structured output) | the JSON text as content |
| anything else | `[mock:<model>] <last user message>` |

Usage is estimated deterministically from request/response text; cost is
computed only for models that declare pricing. A provider can be constructed
with a `script=[...]` list of responses or exceptions to exercise retries and
fallback paths in tests.

### `AnthropicProvider` (real provider)

Chosen because Anthropic publishes a stable HTTP Messages API; the runtime
stays **stdlib-only** by talking to it with `urllib.request` rather than
pulling in an SDK dependency (`requirements.txt` stays empty — CI enforces it).

- Registered only when `AGENT_CORE_ANTHROPIC_API_KEY` is set (never commit a
  real key; supply via environment/secrets). Optional `AGENT_CORE_ANTHROPIC_BASE_URL`,
  `AGENT_CORE_ANTHROPIC_MODELS`, `AGENT_CORE_ANTHROPIC_ENABLED`.
- Endpoint: `POST {base_url}/v1/messages` with headers `x-api-key`,
  `anthropic-version: 2023-06-01`, `content-type: application/json`.
- Default models: `claude-sonnet-5-5` (default), `claude-haiku-4-5`,
  `claude-sonnet-4-6`. Override with `AGENT_CORE_ANTHROPIC_MODELS` (comma
  separated; unknown names get conservative 200k/64k capabilities).
- Request mapping: `system` is sent as the top-level `system` field (kept
  separate from messages); `user`/`assistant` messages become content blocks;
  assistant tool calls become `tool_use` blocks; `tool` messages become
  `tool_result` blocks; `tools` are sent as Anthropic tool definitions.
- Response mapping: text blocks concatenated; `tool_use` blocks become
  `ToolCallProposal`s; `stop_reason` mapped (`end_turn`→`stop`,
  `max_tokens`→`length`, `tool_use`→`tool_calls`); `usage` mapped; provider
  request id kept as `provider_request_id`.
- Streaming: `stream: true` + SSE (`message_start`, `content_block_*`,
  `message_delta`, `message_stop`); partial failures raise
  `ProviderStreamError`; HTTP error before any output maps to the normal
  error taxonomy.
- HTTP error mapping: 401/403→`authentication`; 429→`rate_limit` (with
  `Retry-After`); 408/504→`timeout`; 529/5xx→`unavailable`;
  400/404/422→`invalid_request`.
- Network and TLS failures are caught and normalized; the API key never
  appears in errors, logs or persisted metadata.

The optional live test (`tests/integration/test_live_provider_optional.py`)
runs **only** when `AGENT_CORE_ANTHROPIC_API_KEY` and
`AGENT_CORE_LIVE_PROVIDER_TESTS=1` are both set; CI keeps it skipped.

### `GeminiProvider` (real provider — Google AI Studio)

Speaks the Google Gemini API (`v1beta`) directly with `urllib.request` (no SDK
dependency). Full guide: [`GEMINI.md`](GEMINI.md).

- Registered when `GEMINI_API_KEY` (or `AGENT_CORE_GEMINI_API_KEY`) or
  `GEMINI_API_KEYS` is set. Optional `AGENT_CORE_GEMINI_BASE_URL`,
  `AGENT_CORE_GEMINI_MODELS`, `AGENT_CORE_GEMINI_ENABLED`,
  `AGENT_CORE_GEMINI_THINKING_LEVEL`. When multiple keys are provided via
  `GEMINI_API_KEYS` (or `KeyCooldownPool`), `GeminiProvider` selects the next
  healthy key per attempt, places a key on cooldown on HTTP 429/503 (honoring
  numeric `Retry-After` when present) and rate-limit/unavailable errors, and
  rotates without ever logging raw keys; single `GEMINI_API_KEY` usage remains
  100% backwards compatible.
- Endpoints: `POST {base_url}/v1beta/models/{model}:generateContent` and
  `:streamGenerateContent?alt=sse`; auth via the `x-goog-api-key` header
  (never `?key=`), so the key never appears in URLs.
- Default models (verified 2026-12-14): `gemini-4-hydrogen` (default),
  `gemini-4-carbon`, `gemini-4-neon`, `gemini-helium`, `gemini-3.5-flash-lite`.
  Model ids are configuration, validated, never silently substituted; override
  with `AGENT_CORE_GEMINI_MODELS` / `AGENT_CORE_MODEL`.
- Request mapping: `system` → `systemInstruction`; `user`/`assistant`/`tool`
  messages → `contents` (`model` role for assistant; `functionCall` /
  `functionResponse` parts for tools); `tools` → `functionDeclarations` with
  `parametersJsonSchema` (standard JSON Schema).
- Response mapping: text parts concatenated (thought parts excluded);
  `functionCall` parts → `ToolCallProposal`s; `finishReason` mapped
  (`STOP→stop`, `MAX_TOKENS→length`, `SAFETY`/`RECITATION`/`BLOCKLIST`/
  `PROHIBITED_CONTENT→content_filter`); `usageMetadata` → `ModelUsage`
  (`thoughtsTokenCount` folded into output tokens); `responseId` →
  `provider_request_id`; `modelVersion` → `metadata`; verified default Gemini
  USD pricing (Dec 2026) is supplied by `PricingCatalog` (`DEFAULT_GEMINI_PRICING`)
  and remains overrideable, while uncataloged models report unknown cost.
- Streaming: SSE `data:` chunks (no `[DONE]`; ends at EOF); partial failures
  raise `ProviderStreamError`.
- Error mapping: Google `error.status` + HTTP status → the existing taxonomy
  (401/403/`UNAUTHENTICATED`/`PERMISSION_DENIED` → authentication, including
  invalid-key messages on HTTP 400; 429/`RESOURCE_EXHAUSTED` → rate_limit;
  408/504/`DEADLINE_EXCEEDED` → timeout; 5xx/`UNAVAILABLE`/`INTERNAL` →
  unavailable; 400/404/422/`INVALID_ARGUMENT`/`NOT_FOUND` → invalid_request).
- The API key is redacted from any reflected upstream error message and never
  appears in logs, errors or persisted metadata.

The real-Gemini suite (`tests/integration/real_gemini/`) is **Group 2** —
skipped unless `GEMINI_API_KEY` **and** `AGENT_CORE_REAL_GEMINI_TESTS=1` are
both set; CI keeps it skipped and has a separate manual-only workflow
(`.github/workflows/real-gemini.yml`).

## Provider configuration

Providers are configured **only** via environment variables or programmatic
`ProviderConfig` objects (no credentials in code, no local env files committed).
`provider_configs_from_env` validates every value and raises `ConfigError`
naming the offending variable. See [`CONFIGURATION.md`](CONFIGURATION.md) for
the full list. A `ProviderConfig` also carries `timeout_seconds`,
`max_output_tokens`, `max_retries`, `retry_base_delay_seconds`,
`failure_threshold`, `cooldown_seconds`, `priority`, and `enabled`; secrets
stay inside the provider instance and never enter `to_public_dict()`.

## Health and availability

`ProviderRegistry` tracks per-provider health: consecutive failures (with a
configurable failure threshold), a cooldown window after repeated failures,
last success/failure timestamps, last error, and last latency. `ProviderHealth.available`
is false for disabled providers, missing credentials, or an active cooldown.
The router consults health before selecting a candidate, and the runtime
records success/failure after each call. `GET /v1/providers` exposes the
public config and health (never credentials/schemas). Health resets on success
and via `reset_health` (operator action after fixing a provider).

## Adding a new provider

1. Create `agent_core/providers/<kind>.py` implementing the protocol:
   - `models()` returns `ModelSpec`s with honest `ModelCapabilities`;
   - `capabilities(model)` returns `None` for unknown models;
   - `generate`/`stream` map the provider's API to `ModelRequest`/`ModelResponse`
     and normalize every error into a `ProviderError` subclass;
   - never log or persist credentials or prompt content.
2. Add `"<kind>"` to `SUPPORTED_PROVIDER_KINDS` in `providers/config.py` and
   handle it in `bootstrap.build_provider_from_config` (and in
   `provider_configs_from_env` if env-driven).
3. Register it in `bootstrap.default_provider_registry` from config/env; add a
   deterministic fake-HTTP unit test (no network, no real credentials) and an
   optional live test gated on explicit env credentials.
4. Document it here and in the routing/configuration guides.

The router, health tracking, retries, fallback, persistence and proposal
gating need **no changes** — they depend only on the protocol types.
