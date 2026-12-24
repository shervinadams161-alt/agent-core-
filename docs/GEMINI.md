# Google Gemini integration (Google AI Studio)

This document explains how Agent Core integrates with the **Google Gemini
API** through **Google AI Studio**, how credentials and models are configured,
how to run the opt-in real-API test suite, and what the limits are.

The provider lives in [`agent_core/providers/gemini.py`](../agent_core/providers/gemini.py)
and implements the same `ModelProvider` protocol as the mock and Anthropic
providers — it plugs into the existing `ProviderRegistry`, `ModelRouter`,
retries, fallback, persistence and proposal gating with **no router changes**.
It is written against the REST API with the standard library (`urllib`) only;
no vendor SDK is added (`requirements.txt` stays empty).

> **Never put a real API key in this repository, its docs, commits, tests,
> logs, or chat messages.** Keys live only in a local environment variable or
> a GitHub Actions Secret named `GEMINI_API_KEY`.

## 1. Get a key in Google AI Studio

1. Open Google AI Studio: <https://aistudio.google.com/apikey> and sign in.
2. Create (or open) a Google Cloud project — AI Studio creates a default
   project for new users.
3. Click **Create API key**. New keys are **authorization keys** bound to a
   service account and restricted to the Generative Language API by default
   (older standard keys start with `AIza…`; newer auth keys start with
   `AQ.…`). Either format works with the `x-goog-api-key` header this
   provider sends.
4. If you use an existing standard key, add a restriction to the **Gemini
   API only** on the API Keys page: Google rejects unrestricted standard keys
   for Gemini API requests.
5. Copy the key into your shell/environment **only** (see next section). Do
   not paste it into any file in this repository.

Official references: [Using Gemini API keys](https://ai.google.dev/gemini-api/docs/api-key),
[Gemini API reference](https://ai.google.dev/api).

## 2. Configure the key securely

The provider is registered **only when the key is present** in the process
environment. The runtime works without it (the deterministic mock provider is
the default).

```sh
# local shell only — never commit, never paste into chat or docs
export GEMINI_API_KEY="<your-key>"
# optional alias also accepted:
# export AGENT_CORE_GEMINI_API_KEY="<your-key>"
# optional multi-key pool (rotates on HTTP 429/503 while honoring numeric Retry-After):
# export GEMINI_API_KEYS="<key-1>,<key-2>"
```

- `GEMINI_API_KEY` is read first; `AGENT_CORE_GEMINI_API_KEY` is an accepted
  alias. Setting only `GEMINI_API_KEY` keeps 100% single-key backwards-compatible
  behavior.
- `GEMINI_API_KEYS` accepts a comma-separated list of keys wired into
  `GeminiProvider` through `KeyCooldownPool`: each attempt acquires the next
  healthy key, places a failing key on cooldown on HTTP 429/503 (honoring
  numeric `Retry-After` when present) or rate-limit/unavailable errors, and
  rotates to the next healthy key without ever logging raw keys.
- Configuration functions in `agent_core.providers.config` read the variable
  and pass the value into the `GeminiProvider`; it is never written to
  `ProviderConfig.to_public_dict()`, `GET /v1/providers`, logs, exceptions,
  `model_invocations`, or the task result. Only `api_key_configured: true` and
  `api_key_count` are ever exposed.
- The key is sent **only** in the `x-goog-api-key` request header. The
  provider never uses the `?key=` query parameter, so the key does not appear
  in URLs or access logs.
- If an upstream error message reflects the key, the provider redacts it
  before storing it in the normalized `ProviderError.details["cause"]`.
- `SecretRedactor` treats `GEMINI_API_KEY`, each entry in `GEMINI_API_KEYS`
  (and any `*API_KEY*` / `*API_KEYS*`), as secrets: their values, plus `AIza…`
  / `AQ.…` credential-shaped strings, are replaced with `[redacted]` before any
  prompt text reaches a model.

**GitHub Actions (optional, manual only):** add a repository secret named
`GEMINI_API_KEY` (Settings → Secrets and variables → Actions). It is used
only by the manual `real-gemini` workflow (see §5). Standard CI never runs
real API calls and never reads the secret.

## 3. Configure the model (no hardcoded model)

Model identifiers are **configuration**, not code. The provider's built-in
catalogue only advertises defaults via `ModelProvider.models()`; every
request sends the identifier it was given. There is **no silent substitution**:
an unknown or unavailable model produces an explicit error.

| Variable | Default | Meaning |
|---|---|---|
| `AGENT_CORE_MODEL_PROVIDER` | (unset) | Set to `gemini` to route by default to Gemini |
| `AGENT_CORE_MODEL` | (unset) | Default model id, e.g. `gemini-4-hydrogen` |
| `AGENT_CORE_GEMINI_MODELS` | built-in catalogue | Comma-separated model ids exposed by the provider |
| `AGENT_CORE_GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com` | Must be `http(s)://…` |
| `AGENT_CORE_GEMINI_ENABLED` | `true` | `false` registers the provider disabled |
| `AGENT_CORE_GEMINI_THINKING_LEVEL` | (unset) | `minimal` \| `low` \| `medium` \| `high` \| `xhigh` → `generationConfig.thinkingConfig.thinkingLevel` |

### Built-in default catalogue

Verified against the official Gemini API models documentation on **2026-12-14**
(<https://ai.google.dev/gemini-api/docs/models>). Model availability changes
over time — confirm with the provider's model-list endpoint (see below) or
override with `AGENT_CORE_GEMINI_MODELS`.

| Model id | Role | Context / max output |
|---|---|---|
| `gemini-4-hydrogen` | Default general-purpose | 1,048,576 / 65,536 |
| `gemini-4-carbon` | Flagship reasoning | 1,048,576 / 32,768 (non-streaming) |
| `gemini-4-neon` | Frontier, fast completion | 1,048,576 / 65,536 |
| `gemini-helium` | General-purpose | 1,048,576 / 65,536 |
| `gemini-3.5-flash-lite` | Low-cost, high-throughput | 1,048,576 / 65,536 |

### Default pricing catalog

`PricingCatalog` (`agent_core/providers/intelligence.py`) ships verified default
USD rates per 1M tokens (as of **Dec 2026**, stored as exact `Decimal` per 1k
tokens) for the built-in Gemini models, and remains fully overrideable via
`PricingCatalog(entries=...)` or `set_pricing(...)`:

| Model id | Input / 1M | Output / 1M | Cached input / 1M |
|---|---|---|---|
| `gemini-4-carbon` | `$4.00` | `$20.00` | `$0.20` |
| `gemini-4-neon` | `$3.00` | `$15.00` | — |
| `gemini-4-hydrogen` | `$1.50` | `$7.50` | — |
| `gemini-helium` | `$1.50` | `$7.50` | — |
| `gemini-3.5-flash-lite` | `$0.30` | `$2.50` | — |

Uncataloged and mock models continue to report `pricing_status="unknown"` and
`cost_usd=None`.

Unknown ids in `AGENT_CORE_GEMINI_MODELS` are exposed with conservative
capabilities (1M context / 64K output) so an operator's explicit choice is
never dropped or replaced. Model ids are validated against the documented
character set before being placed in the request path.

### Verify a model is available before selecting it

The provider exposes a read-only model discovery call that mirrors
`GET /v1beta/models` (consumes no model tokens):

```python
from agent_core.providers.gemini import GeminiProvider
p = GeminiProvider(api_key=os.environ["GEMINI_API_KEY"])
available = p.available_model_names()   # e.g. ("gemini-4-hydrogen", ...)
assert "gemini-4-hydrogen" in available
```

The opt-in real test `test_c2_model_discovery_lists_the_selected_model`
performs this check against your key and fails with a clear message if the
configured model is not in your account's list — it never substitutes a
different model.

## 4. Request / response mapping

- Endpoint (unary): `POST {base_url}/v1beta/models/{model}:generateContent`
- Endpoint (stream): `POST {base_url}/v1beta/models/{model}:streamGenerateContent?alt=sse`
- Auth header: `x-goog-api-key: <key>`
- Request: `contents` (`user`/`model`/`user` with `parts`), `systemInstruction`
  (system prompt kept separate), `generationConfig.maxOutputTokens` (plus
  `temperature` when set, `thinkingConfig`, and `responseMimeType`/`responseJsonSchema`
  for structured output), `tools[].functionDeclarations[]` with
  `parametersJsonSchema` (standard JSON Schema — the full tool schema is
  preserved, including `additionalProperties`, which the legacy `parameters`
  subset would reject).
- Response: `candidates[0].content.parts[]` — visible `text` parts are
  concatenated (`thought: true` parts are excluded), `functionCall` parts
  become `ToolCallProposal`s; `finishReason` maps `STOP→stop`,
  `MAX_TOKENS→length`, `SAFETY`/`RECITATION`/`BLOCKLIST`/`PROHIBITED_CONTENT→content_filter`;
  a `promptFeedback.blockReason` with no candidates maps to `content_filter`.
  `responseId` → `provider_request_id`, `modelVersion` → `metadata["model_version"]`.
- Usage: `usageMetadata.promptTokenCount` → `input_tokens`;
  `candidatesTokenCount + thoughtsTokenCount` → `output_tokens`
  (Gemini bills thinking tokens as output and reports them separately from
  visible candidates, so the sum aligns `input + output` with `totalTokenCount`).
  Default USD rates for the built-in Gemini catalogue are supplied by
  `PricingCatalog` (`DEFAULT_GEMINI_PRICING`, Dec 2026) when routed through
  `ModelRouter`; uncataloged models still report `estimated_cost_usd: null`.
- Errors: Google's `error.status` (`UNAUTHENTICATED`, `PERMISSION_DENIED`,
  `RESOURCE_EXHAUSTED`, `INVALID_ARGUMENT`, `NOT_FOUND`, `UNAVAILABLE`,
  `INTERNAL`, `DEADLINE_EXCEEDED`) and HTTP status map onto the existing
  provider error taxonomy (`authentication`, `rate_limit`, `timeout`,
  `unavailable`, `invalid_request`). A 429 preserves `Retry-After`. An
  invalid-key message that arrives on HTTP 400 is still classified as
  `authentication`.
- Streaming: Gemini SSE sends `data:` JSON chunks without a `[DONE]` sentinel
  and ends at EOF. Deltas are yielded in order; a failure after partial output
  raises `ProviderStreamError` (`stream_interrupted`), never silently
  completing.

## 5. Running the opt-in real integration tests

The real-Gemini suite lives in `tests/integration/real_gemini/`. It is
**Group 2** — separate from the standard CI suite (Group 1) — and is skipped
unless **both** a key is present **and** the explicit opt-in flag is set. A key
alone never triggers real requests.

```sh
# dedicated manual command (from the repo root, repo-local venv shown)
GEMINI_API_KEY="<your-key>" AGENT_CORE_REAL_GEMINI_TESTS=1 \
  .venv/bin/python -m pytest tests/integration/real_gemini -v -rs

# optional: pin a model id for the run (defaults to the catalogue default)
GEMINI_API_KEY="<your-key>" AGENT_CORE_REAL_GEMINI_TESTS=1 \
  AGENT_CORE_REAL_GEMINI_MODEL=gemini-3.5-flash-lite \
  .venv/bin/python -m pytest tests/integration/real_gemini -v
```

- Manual GitHub Actions run: **Actions → "real-gemini (manual only)" → Run
  workflow** (or `gh workflow run real-gemini.yml`). It never runs on push or
  pull request.
- Without the key or without the opt-in flag, every test reports **SKIPPED**
  (never PASSED) — including in the normal `pytest tests` run and in CI.
- A per-test summary of the **actual token usage Gemini returned** is printed
  at the end of a real run (`real Gemini API usage (reported by Gemini)`).

### What the suite covers (A–F)

| Group | Tests |
|---|---|
| A — authentication | valid key authenticates; invalid key handled safely and never leaked; missing key rejected before any network call |
| B — basic request | minimal prompt → real normalized response; unknown model id → explicit error (no substitution) |
| C — model metadata | selected model, `provider_request_id`, `modelVersion`, latency, real token usage; `models.list` includes the configured model |
| D — streaming | real SSE ordering + reconstruction; interrupted stream reported (real early-close + deterministic fake) |
| E — error handling | missing key, invalid key (controlled test value), invalid model id, rate-limit classification, real socket timeout, connection-refused unavailable |
| F — runtime integration | session → model task → route to Gemini → real response → normalize → persist metadata → task result (no side-effect tools); invalid model fails safely |

The invalid key used in negative tests is a harmless non-credential string
(`invalid-real-gemini-test-key-not-a-credential-0000`), never a real key.

## 6. Usage and cost controls

- Prompts are tiny single-word pings; `max_output_tokens` is low (32–256).
- The live runtime container sets `AGENT_CORE_MODEL_MAX_RETRIES=0` (one
  attempt, no retry storm) and `thinking_level=low` for the test prompts so
  a small output cap is not consumed by thinking tokens.
- No loops, no batch calls, no automatic scheduling; each test makes at most
  one provider request.
- `models.list` (Group C2) is free; no tokens are consumed.
- The token counts the API reports are recorded and summarized; default Gemini
  catalog rates apply when routed through `ModelRouter`, while uncataloged
  models keep `estimated_cost_usd: null`.

## 7. Limits and known gaps

- **Legacy `generateContent` API surface only** — the newer Interactions API
  and Live API (WebSocket, audio) are not implemented; speech/vision/embedding
  endpoints are not exposed.
- **No thought-signature round-trip** — Gemini 3/4 models attach
  `thoughtSignature` fields to parts. This provider does not send them back,
  so multi-turn **function-calling** continuations that require signature
  validation across steps are out of scope. Single-shot generation and
  proposals work; the runtime does not feed tool results back to the model in
  Phase 2 anyway (there is no autonomous loop).
- **Model catalogue is a snapshot** — it was verified on 2026-12-14 and will
  drift; confirm with `available_model_names()` and override via
  `AGENT_CORE_GEMINI_MODELS`.
- **Default pricing catalog is overrideable** — built-in Gemini rates (Dec 2026)
  can be overridden or extended via `PricingCatalog(entries=...)` and
  `set_pricing(...)`; uncataloged models remain `unknown`.
- **Streaming falls back only before the first chunk** — a stream failure before any output is rerouted to the next compatible candidate like `generate()`; a failure after partial output is `provider_stream_interrupted` and never retried (shared router rule).
- **Live tests are manual and token-consuming** — they never run in CI.

## 8. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `provider_authentication_failed` | Key missing/invalid/revoked, or an unrestricted standard key rejected by Google. Restrict the key to the Gemini API, or create a new auth key in AI Studio. |
| `provider_rate_limited` (HTTP 429) | Quota exhausted; wait `retry_after_seconds` or check your AI Studio quota/billing. |
| `provider_invalid_request` on a model id | The model id is not available to your key or is misspelled. Run `available_model_names()` and set `AGENT_CORE_GEMINI_MODELS` / `AGENT_CORE_MODEL`. |
| `no_compatible_provider` | `AGENT_CORE_MODEL_PROVIDER=gemini` (or `AGENT_CORE_MODEL`) is set but `GEMINI_API_KEY` is absent, so no `gemini` provider is registered. |
| Empty `text` with `finish_reason: "length"` | `maxOutputTokens` was consumed by thinking tokens. Raise `max_output_tokens` or set `AGENT_CORE_GEMINI_THINKING_LEVEL=low` (or `minimal` where supported). |
| Real tests all `SKIPPED` | Both `GEMINI_API_KEY` **and** `AGENT_CORE_REAL_GEMINI_TESTS=1` are required. |
| `test_c2_model_discovery...` fails | The configured model is not in your account's model list; pick one from `available_model_names()`. |
| TLS/connection error | Egress to `generativelanguage.googleapis.com` is blocked or a proxy is required; check `AGENT_CORE_GEMINI_BASE_URL`. |

## 9. Rotating or revoking the key

1. In Google AI Studio (<https://aistudio.google.com/apikey>) delete the old
   key or create a new one — do this immediately in case of suspected leakage.
2. Update your local environment (`GEMINI_API_KEY`) or the GitHub Actions
   secret `GEMINI_API_KEY` (Settings → Secrets and variables → Actions) with
   the new value.
3. No code or repository change is needed — the key is never stored in the
   repo. Restart any running `agent-core` process so it reads the new value.
4. Because the provider is stateless and reads the key at construction time,
   a rotation takes effect on the next container build / process start.
5. Old keys are not cached or persisted anywhere in Agent Core; confirm that
   no log or `model_invocations` row contains the secret (they never should).
