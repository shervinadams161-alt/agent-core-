# Phase 4 — Defensive Security Report

**Date:** 2026-12-14 (UTC)
**Branch:** `arena/ad77635c-agent-core`
**Assessment boundary:** local stdlib-only validation baseline created during Phase 4. The initial repository had no implementation or network server. This is a defensive code review and unit test pass, not a penetration test or certification.

## Summary

The baseline has no network transport and no runtime third-party dependencies. Unit coverage verifies configured API-key behavior, constant-time key comparison contract, strict tool grants, input/schema rejection, secret redaction, persistence file permissions, memory isolation, and bounded in-process queues. **No external system was contacted or destructively tested.**

No unresolved critical defect was observed in the tested in-process baseline after the fixes listed below. This does **not** mean the design is safe to expose as a production multi-tenant service. Important residual deployment risks are listed explicitly.

## Evidence and test commands

```sh
python3 -m unittest discover -v
# 71 passed, 0 failed, 0 skipped (offline)

python3 -m compileall -q agent_core tests scripts
# exit 0

python3 -m pip check
# No broken requirements found.

grep -RInE '(^| )import (requests|httpx|urllib|socket)|from (requests|httpx|urllib|socket)' agent_core tests scripts
# no matches: no real HTTP/socket client is present
```

Focused evidence:

- `tests/test_api_config.py`: missing/wrong/valid key behavior; caller spoof attempt is not accepted by the API signature; task errors and tool-handler errors do not expose recognizable credentials/handler details.
- `tests/test_security_tools.py`: control characters, length/type validation, redaction patterns, strict authorization, revoke, malformed schemas, JSON-like argument constraints, immutable schema copy, bounded audit log, concurrent permission churn.
- `tests/test_orchestration.py`: task error redaction, queue/history bounds, cancellation race, timeout classification, bounded detached calls.
- `tests/test_persistence.py`: owner-only file mode, atomic replace failure, corrupt bytes/JSON/type handling, recovery round-trip.
- `tests/test_agent_memory_providers.py` and `tests/test_multi_agent.py`: per-agent memory namespace tests, atomic recovery, inbox routing/capacity and concurrent message delivery.

## Findings by boundary

### Authentication and authorization

**Implemented and verified**

- `AgentConfig` does not expose the configured API key in its dataclass representation (`repr=False`); key values are bounded to 4096 characters.
- `keys_match` uses `hmac.compare_digest` for string keys. Oversized/non-string input returns false.
- `AgentAPI` returns a generic 401 for missing or incorrect keys; it does not echo the supplied credential.
- When API-key auth is enabled, the facade maps every valid key to the fixed `api-key` principal; a request cannot choose an `admin`/other caller identity. When auth is disabled for local use, the principal is `anonymous`.
- `ToolRegistry` is strict by default. A caller must be explicitly granted a tool; unknown tools, missing grants, invalid types, missing required arguments, and extra schema-bound arguments are rejected before handler invocation.
- Tool permissions are checked before argument-tree traversal. Revocation prevents new executions after it linearizes.

**Residual risk / severity: HIGH before any remote exposure**

- API auth defaults off for offline/local use. It must be enabled before a network adapter is introduced. No server, TLS termination, request throttling, replay defense, rate limiting, audit export, user identity, or key rotation exists.
- A single key is a shared principal: any holder can access every task/result and every tool granted to `api-key`. There is no per-task ownership or per-user authorization.
- `ToolRegistry.execute(caller=...)` is a trusted Python interface. Direct code can supply any caller string; only `AgentAPI` prevents client-supplied identity selection.
- `MultiAgentSystem` methods take agent IDs as trusted in-process arguments. Any code holding the object can address any registered inbox or send as a registered sender. This is not an isolation boundary for mutually untrusted tenants.
- `health()` is intentionally unauthenticated and exposes only liveness/version. `submit_fn` takes a callable and is in-process only; never expose it to a remote client.

### Secret handling and accidental logging

**Implemented and verified**

- API keys are omitted from `repr(AgentConfig)`.
- Task failure messages, API error payloads, and audit text pass through heuristic `SecretRedactor` patterns for credential assignments, Bearer tokens, common token prefixes, and sensitive mapping key names.
- Tool argument values and handler results are not written to the audit log. The audit log has a configurable fixed maximum.
- The API returns a generic 500 for unknown tool-handler exceptions; task errors are redacted before being surfaced.
- FileStore creates temporary files via `mkstemp` and publishes mode-0600 JSON files on the tested Linux filesystem; saved/loaded JSON has type, depth, node, character and 100 MB file bounds.

**Residual risk / severity: MEDIUM**

- Redaction is heuristic, not a secrets detector. An unlabelled credential or unfamiliar token format can pass through. Do not put secrets in prompts, task results, agent history, or exception strings unless the caller is prepared to handle them securely.
- Provider completion results and successful task results are returned verbatim by design; callers must control access to them.
- Persistence stores raw JSON in plaintext. File permissions are not encryption; disk snapshots/backups and host access remain in scope for the deployer. Only explicit memory snapshots are currently recovered; task state, agent lifecycle, tool grants/audit, and message inboxes are not persisted.
- `SecretRedactor.redact_mapping` is a utility, not a substitute for structured secret storage. Avoid logging API keys or raw request/response bodies in adapters.

### Input validation and tool payloads

- User strings and identifiers are type/length checked; C0/C1 control characters (except tab/newline/carriage return) are rejected.
- Timeouts must be finite positive numbers and are capped at 600 seconds. Worker, queue, history, and memory capacities have hard maxima. Retry count is bounded.
- Tool arguments must be plain dictionaries containing bounded JSON-like primitive/list/dict values; non-finite floats, custom Python objects, excessive nesting, and excessive node/character totals are rejected. Registered schemas are copied and validated.
- No shell, SQL, browser, filesystem tool execution, URL fetcher, or external side-effect tool exists in this baseline. Tool handler implementations are trusted application code; the registry cannot sandbox them.

### Data isolation and concurrency

- Memory is partitioned by exact agent ID and uses a lock around store/recall/restore; tests verify cross-agent reads return no result and concurrent writes are retained.
- Message bus and tool registry mutations use locks; broadcast capacity checks and delivery are atomic. Queue admission and task state transitions are synchronized.
- Task history, pending queue, detached function calls, tool audit entries, memory entries, and inbox sizes are bounded.
- A permission check is an admission-time decision. Revoke does not kill a handler already admitted.

### Unsafe defaults and dependency risks

- Network is absent; API auth default-off is explicitly local-only. Strict tool permissions default on; persistence is explicit via `FileStore` construction.
- Runtime dependency list is empty (`pyproject.toml`); `pip check` found no broken requirements. Packaging requires setuptools at build time. No `pip-audit`, SBOM, CVE database scan, dependency pin/lockfile, or supply-chain audit was run because there are no application runtime dependencies and this phase used offline validation.
- The GitHub workflow uses current version tags (`actions/checkout@v7.0.1`, `actions/setup-python@v7.1.0`); these were refreshed after the first CI run warned that older Node.js 20 action runtimes were deprecated. Tags are still not pinned to immutable commit hashes, which remains a CI supply-chain hardening opportunity.

## Risk register / unresolved issues

| ID | Severity | Issue | Current disposition |
|---|---|---|---|
| SEC-01 | High before network exposure | Auth disabled by default and single-key/shared-principal model | Explicit local-only default; enable key auth before any adapter; per-user identities/rate limits remain unimplemented |
| SEC-02 | High for hostile multi-tenant use | `MultiAgentSystem` and direct `ToolRegistry` are trusted in-process APIs, not identity-isolated | Documented limitation; require a separate authenticated boundary for remote tenants |
| SEC-03 | Medium | Redaction cannot detect arbitrary/unlabelled secrets | Best-effort mitigation; structured secret handling and no-raw-logging policy required |
| SEC-04 | Medium | Memory persistence is plaintext and inter-process writers are last-writer-wins | Mode-0600 + atomic replacement; encryption/database/locking not implemented |
| SEC-05 | Medium | An authorized tool handler can cause external side effects and cannot be sandboxed | Only trusted handlers may be registered; no destructive external tests were performed |
| SEC-06 | Medium | Python cannot kill a blocked callable after timeout/cancel | Detached threads capped to `max_workers`; blocked calls can occupy all slots and later work may time out |
| SEC-07 | Low | CI actions use version tags, not immutable commit SHAs | Node runtime warning addressed with current action versions; immutable pinning recommended for hardened supply chain |

## Real provider / external validation status

**NOT RUN / BLOCKED.** There is no real provider implementation or network client in the repository; no provider credentials were supplied, and this audit used only `MockProvider` / `FakeTransport`. No real API connectivity, remote authorization, provider-side data handling, or third-party service security has been verified.

## Security readiness

**Suitable only as a local/offline reference baseline. Not approved for production or untrusted multi-tenant exposure.** Close SEC-01/02 design gaps and define secret/persistence policy before adding a network API or real provider integration.
