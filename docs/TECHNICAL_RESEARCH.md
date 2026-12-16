# Technical Research

The reasoning and the alternatives that were considered for each remediation
item identified in [`REPOSITORY_INVESTIGATION.md`](REPOSITORY_INVESTIGATION.md).
The implementation itself is recorded in
[`REMEDIATION_PLAN.md`](REMEDIATION_PLAN.md).

## R-1 — How a budget refusal should surface (B-1)

**Question.** The ledger exists to refuse a model call before it is sent. When
it refuses, what should the task and the invocation record say?

**Options considered.**

1. *Leave it as an unexpected exception.* Rejected: `runtime_error` is the code
   for defects, not for a deliberate policy decision. Operators cannot alert on
   it (it overlaps every crash) and the invocation record showed
   `classification = "runtime_error"` for a request that was never sent.
2. *Retry after a delay.* Rejected: the ledger is deterministic state; a retry
   would fail identically until an operator clears it or raises the ceiling.
   The runtime's retry table (`RETRYABLE_ERROR_CODES`) does not include
   `budget_exceeded`, and a retry would also consume attempts of the task.
3. *A dedicated exception and a dedicated catch.* Chosen:
   `BudgetExceededError` already existed with `code = "budget_exceeded"` and
   HTTP 429. Catching it explicitly in `ModelTaskRunner._invoke_model` lets the
   task fail with the real code and lets the invocation be recorded truthfully.

**Decision.** Catch `BudgetExceededError` before the generic `ProviderError`
handler. Record the invocation with `request_status = "not_sent"`,
`response_status = "not_received"`, `classification = "budget"`,
`attempts = 0`, `retries = 0`, and fail the task terminally with
`error.code = "budget_exceeded"` and `details.classification = "budget"`. No
retry. The error carries `details.reason` (`token_budget`, `cost_budget`,
`unknown_pricing`) from the ledger so operators can tell which ceiling was
hit.

**Verification.** `tests/unit/test_model_runtime.py::TestModelBudgetFailure`
asserts task status, error code, invocation fields and that the ledger wiring
reads `Settings`.

## R-2 — Budget configuration, observability and clearing (B-2)

**Question.** How should deployment limits reach the ledger and the operator?

**Options considered.**

1. *Keep the compiled-in defaults and document them.* Rejected: the limits are
   operational policy; the dollar ceiling and the unknown-pricing policy in
   particular depend on which providers are configured.
2. *Read `BudgetLimits` values from `os.environ` inside `BudgetLedger`.*
   Rejected: the composer parses configuration once, validates it and fails
   fast. `Settings` already owns every other knob and `GET /v1/config` is
   derived from it; a second reading path would not appear in `to_public_dict`
   and would be invisible to the documentation gate.
3. *Three `Settings` fields, wired in `bootstrap.py`.* Chosen:

   | Field | Env var | Default | Bound |
   |---|---|---|---|
   | `budget_max_tokens` | `AGENT_CORE_BUDGET_MAX_TOKENS` | `100 000` | `0..1 000 000 000` |
   | `budget_max_cost_usd` | `AGENT_CORE_BUDGET_MAX_COST_USD` | `10.0` | finite `0..1 000 000` |
   | `budget_fail_on_unknown_pricing` | `AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING` | `false` | boolean |

   Defaults preserve the previous compiled-in behaviour exactly
   (`BudgetLimits(100 000, 10.0, False)`), so no existing deployment changes
   behaviour until it sets a variable. Booleans reject `bool` disguised as
   int; the cost ceiling rejects `nan`/`inf`; `0` is accepted and means "refuse
   every call", which is how an operator can pause provider spend without
   removing credentials.

**Unknown pricing policy.** The default pricing catalog has no entries for
Anthropic or Gemini. With `fail_on_unknown_pricing = false` the dollar ceiling
cannot bound spend on those models; only the token ceiling applies. That is
acceptable by default (a deployment without pricing still has a token cap) but
must be stated in plain words: the documentation now describes the dollar
ceiling as advisory without pricing and provides the fail-closed switch. This
is the same trade-off the earlier audit raised as W-6; the remediation does not
invent pricing data.

**Observability.** `BudgetSnapshot.to_dict()` makes the snapshot
JSON-serialisable. `Diagnostics` takes an optional `budget_ledger` and adds a
`budget` block (`limits` + snapshot fields) to `GET /v1/diagnostics`; the block
is `null` when the database is unreachable, like `recent_errors`, so the
"failing" response stays consistent. `to_public_dict()` exposes the limits
under `budget`.

**Clearing the ledger.** Options: automatic reset on a schedule (rejected:
silently erases audit-relevant accounting and makes the ceiling a rate limit),
a `DELETE` without confirmation (rejected: destructive, no guard against an
accidental call). Chosen: `POST /v1/budget/reset` requires
`X-Operator-Key` and `{"confirm": true}`, returns `{"removed": n, "budget":
{...limits, ...snapshot}}` and emits `budget.reset` (aggregate `budget`,
payload includes `removed_records`, `actor`, `limits`). The event is included
in the audit trail as an eighth category, `budget`, so the reset itself is
auditable and `GET /v1/audit?category=budget` shows it.

**Ledger reset semantics.** `BudgetLedger.reset()` returns the number of
removed records. In SQLite mode it deletes every row of
`provider_budget_ledger` in one transaction; in memory mode it clears every
counter, map and list. Limits are untouched. `limits` is exposed as a read-only
property.

## R-3 — Registry-aware default routing (B-3)

**Question.** With no `AGENT_CORE_MODEL_PROVIDER`/`AGENT_CORE_MODEL` and a
request that names neither, what should the router choose?

**Options considered.**

1. *Keep failing.* Rejected: the mock provider is registered automatically in
   development and production configurations with a single real provider are
   common; failing routing for "whatever provider is there" is a needless
   failure mode, and `POST /v1/models/route` showed no reason other than an
   empty candidate list.
2. *First registered provider unconditionally.* Rejected for two or more real
   providers: the selection would depend on registration order, which is not a
   documented contract and would change silently when a provider is added.
3. *Prefer `mock`, else a single provider, else fail.* Chosen:

   - if a provider named `mock` is registered, use it and its `default_model`
     (then its first exposed model if the config has no default);
   - otherwise, if exactly one provider is registered, use it and its
     `default_model` (then its first exposed model);
   - otherwise the choice is ambiguous and routing raises
     `no_compatible_provider` with `configured_providers` listed, as before;
   - an empty registry still raises `no_compatible_provider`.

   A pinned provider without a model and a default provider without a model
   also fall back to the provider's configured default model or first exposed
   model. A configured default pair (`default_provider`, `default_model`) is
   unchanged and still wins.

**Why "prefer mock".** The `mock` provider is the only one that is ever
registered implicitly and it is deterministic and offline; choosing it when
present cannot send data to an external service. Choosing an arbitrary real
provider could.

**Verification.** Four new tests in
`tests/unit/test_router.py::TestRegistryAwareDefaults` cover the mock
preference, the single-provider case, the ambiguous case and the provider
without a configured default model. The existing tests for an empty registry
and for explicit requests are unchanged and still pass.

## R-4 — Authorization scope table cleanup (B-4)

**Question.** The scope table is used by `TokenAuthority`-verified scoped
tokens; the static bearer token bypasses it (identity `None`). What should it
contain?

**Options considered.**

1. *Leave the stale keys and rely on tests.* Rejected: dead entries hide real
   regressions and make the table useless as a reference; nothing prevented
   adding a route that falls through to `operator:admin`.
2. *Make the fallback deny.* Rejected as a breaking change: 11 existing bearer
   routes relied on the default and tests call them with the static token only.
3. *Exact table, one entry per non-public route, with a test pinning it.*
   Chosen. All 11 stale keys were removed and the 11 bearer routes that used
   the `operator:admin` fallback were given explicit non-operator scopes:

   | Routes | Scope |
   |---|---|
   | `GET /v1/docs`, `/v1/openapi.json`, `/v1/config`, `/v1/metrics`, `/v1/metrics/prometheus`, `/v1/diagnostics`, `/v1/queue`, `/v1/worker`, `/v1/models`, `/v1/traces`, `POST /v1/models/route` | `operator:admin` (explicit; these expose instance configuration, routes or operational state) |
   | `POST /v1/budget/reset` (new) | `operator:admin` — and the handler calls `require_operator` like every other operator route |

   The meta/operational group keeps `operator:admin` semantics (they always
   required it through the fallback) but is now written out explicitly, so the
   table is a complete description of the surface. The distinction is
   documented: operator routes demand the static operator key and reject any
   scoped token (`require_operator` → 403 / 401), while these bearer routes
   accept the static token or a scoped token that carries `operator:admin`.

   Three tests prevent regression:
   `test_every_scope_entry_is_a_live_route` (no stale key),
   `test_every_non_public_route_has_an_explicit_scope` (no unlisted route) and
   `test_admin_only_scopes_are_not_granted_to_bearer_routes`, which pins the
   exact 11 bearer routes that use `operator:admin`; behaviour tests with
   scoped tokens are in `TestScopedTokenOnBearerRoutes`.

## R-5 — Session transition actor (B-5)

**Question.** Which actor should the event record for a session transition?

**Decision.** `SessionService.activate/idle/close/fail` accept
`actor: str = "operator"` and pass it to `transition()`. The default keeps the
library behaviour and existing tests unchanged. The API computes the actor
with `_request_actor`: `agent:<id>` when the request was authenticated with a
scoped agent token, `operator` otherwise (static bearer token). `expire_due`
keeps `"system"`.

## R-6 — Idempotency key includes the arguments (B-6)

**Question.** What identifies "the same tool invocation"?

**Decision.** `SequentialRuntime._idempotency_key(agent_id, task_id, step,
arguments)` = `"{agent}:{task}:{position}:{tool}:{sha256[:16]}"` where the hash
is over `json.dumps(arguments, sort_keys=True, separators=(",", ":") ,
default=str)`. Key differences from the previous format:

- the arguments are canonicalised (sorted keys, compact separators) so the
  same mapping always hashes identically;
- non-JSON values fall back to `default=str`, and an unencodable structure to
  `repr`, so the key never raises and remains deterministic;
- the key length is bounded (16 hex characters), preventing unbounded keys in
  the primary key column.

`tests/integration/test_deep_integration_repairs.py` was updated to compute
the key through the same helper (instead of a hard-coded format) and asserts
that a different argument mapping produces a cache miss. The assertion that a
restart still hits the cache is preserved.

**Trade-off.** A cached entry is now per exact argument set. A retried step
whose upstream reference resolved to the same value hits the cache; one whose
input changed runs again — which is the intended behaviour, because it is not
the same invocation.

## R-7 — Streaming fallback (B-7)

**Question.** `stream()` should follow the same fallback rule as `generate()`
or the documentation should say it does not. Which is simpler and safer?

**Decision: implement pre-output fallback, bounded by the existing rule.**

- A failure before any chunk is delivered and whose error is
  `fallback_eligible` (authentication, rate limit, timeout, unavailable,
  invalid response — the same `ProviderError.fallback_eligible` flag
  `generate()` uses) moves to the next compatible candidate, up to the
  candidate list.
- A `ProviderInvalidRequestError` is not `fallback_eligible` and fails
  immediately (it is a property of the request, not of the provider).
- A failure after any chunk has been yielded raises `ProviderStreamError`
  with `partial_output: True` — never rerouted, so partial output cannot be
  duplicated.
- `allow_stream_fallback: bool = True` now controls the behaviour (set to
  `False` for the old first-candidate-only mode).
- `RoutedStream` becomes mutable (plain `@dataclass(slots=True)`) so the
  generator can update `attempts` and `decision` as candidates are tried. The
  returned object is the same one the caller already holds: after consuming
  the stream, `meta.attempts` is the number of candidates tried and
  `meta.decision` names the provider/model that served (with
  `source = "fallback"` and an explanation listing earlier failures).

**Budget interaction.** Each attempt reserves and either commits (success),
releases (pre-output failure), or marks uncertain (post-output failure, early
close). The reservation id is the same request id, and `reserve` is idempotent
for the same values; the failed attempt releases before the next reserves, so
a fallback attempt is not charged for the failed one. The `finally` block
releases a reservation if the generator is closed before the outcome; the
explicit paths set `release_on_exit = False` once they have settled the ledger
themselves.

**Verification.** Four new tests in `tests/unit/test_router.py::TestStreamFallback`
and the pre-existing partial-output test now cover fallback success, no
reroute after partial output, non-eligible error, and the disable switch.

## R-8 — Documentation policy (B-8, B-9)

The documentation gate is the contract; changes were made to satisfy it and to
correct verified drift, not to restate the code:

- counts were recomputed from `ROUTES`, `AUDIT_CATEGORIES` and the test
  collection rather than guessed;
- historical sections (`MANAGEMENT_CORE_AUDIT.md`, `MANAGEMENT_CORE_ROADMAP.md`,
  `FINAL_REPOSITORY_AUDIT.md`) keep their original "increment N" framing and
  append the remediation outcome, so the history remains truthful;
- the three new documents follow the same rules: routes are written as
  `METHOD /v1/...` only when they exist in `ROUTES`, environment variables only
  when the runtime names them, relative links only to existing files.

## R-9 — Rate-limit reset seconds on a fresh window (B-10)

**Question.** CI's Python 3.12 `unit` job failed on
`tests/unit/test_api_hardening.py::TestRateLimiting::test_headers_are_present_on_every_response`,
which asserted `int(X-RateLimit-Reset) == 60` for a fresh one-minute window.
Was the limiter wrong, or was the test timing-dependent?

**Investigation.** `FixedWindowRateLimiter.check` computed
`max(0, math.ceil(started + self._window - now))`. On the first request of a
window `started == now`, so the expression is `(now + 60.0) - now` in IEEE-754
double arithmetic. For some `time.monotonic()` values — for example
`1000.0869388326295` — that evaluates to `60.000000000000114`, and `ceil`
turns it into `61`. The affected values cluster just below powers of two
(roughly a quarter of the timestamps in `[512, 1024)` and `[1024, 2048)`),
which is where a GitHub runner's host uptime lands; smaller monotonic values
such as the local sandbox's `~267 s` are unaffected, so the test passed
locally and failed in CI. A `Retry-After: 61` (or `X-RateLimit-Reset: 61`) on a
brand-new 60-second window is a real API defect, not only a flaky test.

**Options considered.**

1. *Relax or sleep the test.* Rejected: the contract is that a fresh window
   reports exactly the window length; a `61` value would still be emitted.
2. *Round with `round()` instead of `ceil`.* Rejected: `ceil` is the intended
   ceiling-based contract (a caller waiting `reset_seconds` must be past the
   window end); changing it to `round` would break the `159.2 → 1` countdown
   case.
3. *Compute the remainder as `window - elapsed`.* Chosen:
   `elapsed = now - started; reset_seconds = max(0, math.ceil(self._window - elapsed))`.
   When `started == now` the subtraction is exact (`60.0`); a positive elapsed
   time can only round the difference down towards `60`, never above it, so the
   ceiling contract is preserved.

**Decision.** Keep the ceiling contract and the headers unchanged; change only
the arithmetic. Add deterministic regression tests with `_Clock` values that
failed under the old expression (`1000.0869388326295`,
`1000.4679077429008`, `2000.7135759691644`) asserting `reset_seconds == 60`
and `X-RateLimit-Reset == "60"`, plus a near-zero-elapsed case. The existing
`test_headers_are_present_on_every_response` assertion is left intact.

**Verification.** The new tests fail against the old expression (3 failures)
and pass with the fix; the full suite passes on Python 3.11.2 and on a locally
built Python 3.12.16 (`1 737 passed, 19 skipped`).
