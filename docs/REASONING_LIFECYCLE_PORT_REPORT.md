# Reasoning Lifecycle Port Report

## Status and source evidence

This is an in-progress port; it is **not validated for merge or publication**. The source inspected was the latest Drive archive `agent-core-reasoning-lifecycle.zip` (item `1tMM-wzRU4xMOJjbRulMfjEzbOdbdPD8_`, 4,017,257 bytes; SHA-256 `8ad8b09dc01ccf07967c9db342d4763519feb8706c3b0f7b81039b207a107c8c`). Its embedded Git repository identifies branch `feat/reasoning-intelligence-lifecycle`, head `5c297488dc71d0144686dc20d15d06a03677d3b9`; the feature branch contains commits `dce3827` (engine/store/tool feedback), `3de70e8` (v24 and bootstrap), `e69140d` (tests/docs), `5c29748` (fail-closed approval fix). A second archive download overwrote the same Drive-local filename; the latest archive was downloaded again and hashed as above. Source is evidence, not a directly mergeable history.

The branch also contains a second inspected source tree from Priority 2 history that had evolved the lifecycle with model adapter, service, API, mission coordinator, audit regression tests, and migration integration. Those compatible lifecycle modules were used as reference. Existing goal/planning APIs and migrations v24/v25 were retained.

## Source-to-current matrix

| Area | Source capability | Current port status |
|---|---|---|
| Durable sessions | Snapshot state, transitions, optimistic revisions, interruption recovery | Added SQLite store and lifecycle engine over existing v24 schema; focused tests pass |
| Planning/execution | Iterative plans, dependency ordering, revisions, action selection, tool feedback | Added engine/model types and tests; source's legacy goal/planning layer remains intact |
| Model/provider | Structured decision adapter, timeout and budget handling | Added `ModelRouterDecisionModel`; mypy findings remain unresolved |
| Tools/evidence | Canonical registry, normalized results, evidence, duplicate/idempotency handling | Added executor; mypy finds idempotency interface and cached-result typing mismatches needing integration work |
| Approvals | Canonical approval record binding and fail-closed approval gate; deny blocks session | Added; focused approval tests pass |
| Lifecycle operations | Clarification, cancellation, resume, recovery, deadline and completion verification | Added; lifecycle tests pass (20 scenarios) |
| API/security | Session routes, ownership checks, operator approval, scopes, OpenAPI entries | Routes, route inventory and scopes added; full auth-handler inventory test still fails because its source scanner only inspects the original routes modules |
| Events | Lifecycle event types | Added event constants; focused session tests pass |
| Bootstrap/shutdown | Container wiring for store/executor/engine/model/service | Added; store shares existing database connection and is intentionally not separately closed |
| Migration | Reasoning sessions | Existing migration v24 preserved byte-for-byte; migration v25 token revocation preserved. No new migration introduced |
| Mission bridge | Bind durable mission to reasoning session | Source-compatible bridge added, but it is not wired into current mission routes/container yet |
| Documentation | Detailed API and route integration | OpenAPI route specs added. API reference text and derived route-count claims still need updating |

## Changed files

- Runtime: `agent_core/reasoning/{completion,lifecycle,lifecycle_models,model_adapter,service,session_store,tool_feedback}.py`, `agent_core/reasoning/__init__.py`
- API/security: `agent_core/api/reasoning.py`, `agent_core/api/routes.py`, `agent_core/api/openapi.py`, `agent_core/permissions/authorization.py`
- Composition/events/bridge: `agent_core/bootstrap.py`, `agent_core/events/contracts.py`, `agent_core/multi_agent/reasoning_bridge.py`
- Tests: `tests/unit/test_reasoning_lifecycle.py`, `tests/unit/test_reasoning_approval_gate.py`, `tests/unit/test_reasoning_final_audit_regressions.py`

## Persistence, migration, API

`SqliteReasoningSessionStore` persists the serialized session snapshot plus indexed session/task/agent/state/revision/attempt/deadline fields using migration v24 (`reasoning_sessions`). The existing v24 schema is unchanged and remains ordered before v25 (`revoked_tokens`). No migration is needed for this implementation. The adapter and routes use the existing provider router, tool registry, approval service, budget ledger, event bus, identity ownership, and SQLite unit-of-work instead of establishing parallel canonical services.

Session endpoints are under `/v1/reasoning/sessions`: create/list/get, continue, clarify, approve/deny, cancel, recover, tools, iterations, events, budget, and progress. Session ownership is checked against caller agent identity; approval decisions require operator authorization. OpenAPI route definitions and authorization scopes are registered. Existing `/v1/goals` and `/v1/plans` routes remain unchanged.

## Validation evidence (current working tree)

- Focused lifecycle + approval + audit regression tests: **28 passed**.
- Authorization-scope focused test: **1 passed**.
- OpenAPI route-table and endpoint-inventory checks: **2 passed**.
- Full `pytest -q`: **not passing**. It completed with **7 failures**, 161+ seconds. Failures include handler-source inventory not recognizing the newly separate reasoning route module, route-count assertions in README/MULTI_AGENT_ACCEPTANCE, missing `/v1/reasoning/sessions` text in `docs/API.md`, and operator-route metadata expectation (approval route intentionally operator-only). These must be reconciled and rerun.
- Ruff on the ported/integration files: **not passing**, 91 findings (including long lines and style findings in imported source and tests). Ruff `--fix` applied only safe changes before the remaining issues were enumerated.
- Mypy `agent_core`: **not passing**, 13 errors in five files; chiefly cached tool-result typing/idempotency interface mismatches, an optional plan assignment, mission bridge optional status, and missing route helper return annotations.
- Migration fresh-upgrade/idempotency/record-preservation verification, API end-to-end authorization tests, compatibility suite and CI: **not yet completed**.

## Security observations and remaining work

Positive: model output is parsed/validated; tool calls use the registered tool path, permission checks and fail-closed approval; session ownership is enforced; approval IDs are bound to the persisted session/task/agent; data snapshots redact sensitive values. Approval decisions are explicitly operator-scoped.

Before merge: fix all mypy and Ruff findings; make endpoint/authorization inventory tooling aware of the new API module; update API reference and derived route counts; wire or explicitly remove/defer mission bridge; add HTTP-level authorization/ownership tests; verify migration on fresh and existing databases, idempotent reapply and preservation of v24/v25 data; run full compatibility/pytest suites and record exact green counts; complete CI.

## Publication limitation

The active Arena branch is fixed as `arena/b206179e-agent-core` and already backs open PR #14. A second focused PR to `main` cannot be opened from a different branch under the current branch restriction, while reusing this branch would update PR #14 rather than create a distinct PR. No commit, push, merge, or PR update was performed. The port is not ready for publication given the validation failures above. PR #14 remains unmerged and was not modified on the remote.
