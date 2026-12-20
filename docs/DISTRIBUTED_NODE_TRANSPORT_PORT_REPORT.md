# Distributed Node Transport Port Report

## Reconciliation matrix (inspection completed before mission edits)

Inspected open PRs and current main before implementation. PR #14 is the only open PR and targets `main`; it is titled “Port persistent token revocation and schema upgrades.” No separate open Reasoning Lifecycle PR appeared in `gh pr list`. Current branch is `arena/b206179e-agent-core` at `ead53c47751b231edabec21b5ff56d6bd66e80bf`; fetched `origin/main` is `0467ea318c493819a016f52af8788a07d4b50cc6`. The Priority 2 source checkout at `/tmp/p2-port/agent-core--main` contains history through `a030bd5`, including branch `feat/priority-2-orchestration-core`.

| Capability / integration | Priority 2 source | Current branch before mission edits | Reconciliation decision |
|---|---|---|---|
| Durable transport | `distributed/transport.py`: SQLite queue, leases, fencing, backoff, dead letters, hashed node credentials | Already present and tracked from main; migration and mission dispatch also present | Preserve the canonical SQL implementation/schema; do not replace or add a parallel queue |
| Mission dispatch | `distributed/mission_dispatch.py` coordinates mission requests and durable transport; result application is transactional | Already present | Reuse it from HTTP routes for canonical mission queue operations |
| Transport contract/types | `distributed/interface.py`: `MessageTransport`, metadata, broker envelope, health, local test broker | Absent | Ported; local in-memory adapter is for tests/local simulation, not durable or production-hosted broker |
| HTTP node API | `api/nodes.py`, 10 requested endpoints | Absent | Ported and registered in the existing router; required endpoints are inventoried in OpenAPI |
| API auth | Source route specifications and operator/bearer policies | Node API missing | Added explicit authorization scopes; operator-only node registration/capacity/health; worker routes require `missions:write` bearer plus node credential |
| Mission security | Binding-aware canonical mission dispatch | Existing SQL transport had binding support, but source HTTP API bypassed mission dispatcher | Improved route adapter: mission queue dispatch, heartbeat, completion, and failure call `DistributedMissionDispatch`; registration accepts operator-configured `agent_ids` bindings |
| Bootstrap/config | Existing `distributed_dispatch_enabled` and SQL transport wiring | Already present; disabled by default unless configured | Reused current `MissionService._distributed`; no duplicate dispatch loop or migration |
| Reliability tests | Source offline infra tests and current transport/process tests | Durable SQL transport and process tests already existed | Added focused HTTP API and local broker lifecycle tests; current SQL/process tests remain authoritative for fencing/retry/isolation |
| PR compatibility | Source's v25 changes overlap existing token-revocation PR | PR #14 open with v25; current branch includes it | No migration changes; PR #14 was inspected and not merged or modified remotely |

## Source and changed files

Priority 2 source files inspected: `agent_core/distributed/interface.py`, `agent_core/api/nodes.py`, OpenAPI and authorization route definitions, and offline infrastructure tests. Current canonical files inspected included `distributed/transport.py`, `distributed/mission_dispatch.py`, migration `distributed_transport`, bootstrap, API route assembly and authorization.

Mission 2 additions/changes:

- `agent_core/distributed/interface.py`, `agent_core/distributed/__init__.py` — protocol, DeliveryMetadata, BrokerMessage, TransportHealth, InMemoryBrokerTransport, and backend factory.
- `agent_core/api/nodes.py`, `agent_core/api/routes.py` — 10 HTTP node routes. Mission queue calls are routed through canonical mission dispatch, retaining persistent assignment state and node-agent binding checks. Generic explicit queues use SQL transport directly.
- `agent_core/api/openapi.py`, `agent_core/permissions/authorization.py` — all 10 route specs and explicit scopes.
- `agent_core/distributed/mission_dispatch.py` — exposes canonical queue identifier for API integration.
- `tests/integration/test_distributed_node_api.py`, `tests/unit/test_openapi.py`, `tests/unit/test_authorization.py` — HTTP/broker route coverage and route security/inventory expectations.
- `docs/API.md`, `README.md`, `docs/MULTI_AGENT_ACCEPTANCE.md` — API/docs index and recalculated endpoint counts.

The workspace also has unfinished, uncommitted Reasoning Lifecycle changes and its report from the previous mission. Those are not part of the distributed transport source port, though this branch test/static-check results include them. They must not be mistaken for work already accepted by PR #14.

## API and canonical integration

Routes registered and described in OpenAPI:

- `POST /v1/nodes/register`
- `POST /v1/nodes/heartbeat`
- `POST /v1/nodes/capacity`
- `POST /v1/nodes/dispatch`
- `POST /v1/nodes/ack`
- `POST /v1/nodes/lease/renew`
- `POST /v1/nodes/complete`
- `POST /v1/nodes/fail`
- `POST /v1/nodes/disconnect`
- `GET /v1/nodes/health`

Node credentials are required in `X-Node-Token` (or accepted body compatibility field); they are independently validated against the transport's stored token digest. Operator operations require configured operator authorization. Worker endpoints require the existing API bearer policy and node credential. Operator registration can establish per-agent node bindings; canonical mission dispatch always checks them. The complete/fail/renew operations on the canonical queue invoke `DistributedMissionDispatch`, not just the transport, so assignment state/reporting and transport state remain coordinated in the canonical transaction path. No schema or migration was added; the existing distributed transport migration remains unchanged. Distributed dispatch remains opt-in through existing `AGENT_CORE_DISTRIBUTED_DISPATCH_ENABLED` (default false).

## Reliability and security findings

- Message delivery is **at-least-once**, not exactly-once execution. Stable idempotency keys, duplicate suppression, fenced lease commits, and persistent assignment state reduce duplicate side effects and stale result writes; they do not guarantee a worker's external side effect executes once.
- Retry/backoff, retry exhaustion/dead letters, lease expiry, fence rejection, worker disconnection/recovery, capacity, and node binding are supplied by the existing SQL transport/mission dispatch and existing tests.
- The in-memory broker checks duplicate message/idempotency keys, delayed retries, fence advancement, exhaustion/dead-lettering, duplicate acknowledgements, publish failure and graceful shutdown. It is volatile local simulation only.
- HTTP route testing rejects unauthenticated operator registration and exercises authenticated register/heartbeat/capacity/dispatch/ack/renew/complete/duplicate-complete/disconnect/health behavior. Existing distributed dispatch/fencing/process suites cover task result persistence, worker failure, and cross-node assignment restrictions.
- No external message broker, multi-host deployment, failure-domain test, or production distributed database deployment was performed. Multi-host production readiness is therefore **not established**.

## Validation evidence

- Focused distributed reliability, mission dispatch/process, HTTP node, OpenAPI, and authorization command: **495 tests collected; all passed**.
- Full `.venv/bin/python -m pytest -q`: **exit code 0**; **2,894 tests collected**, with project-configured skips (the run completed at 100%).
- `tests/unit/test_docs_consistency.py`, OpenAPI and authorization suites passed after route docs/count reconciliation.
- Ruff on the distributed transport/API/auth/route tests: **passed** (`All checks passed!`).
- Full `ruff check .`: **fails** due to existing/unresolved Reasoning Lifecycle port findings (91 findings in imported lifecycle/test code plus line/style findings; this is broader branch work, not transport module findings).
- Full `mypy agent_core`: **fails with 13 errors in five Reasoning Lifecycle files**; none in the new distributed interface/node API modules. Findings are documented in the separate Reasoning Lifecycle report.
- CI has **not** been run for this working tree because changes have not been committed/pushed; no CI result is claimed.

## Publication and limitations

The current Arena branch is fixed as `arena/b206179e-agent-core` and already backs open PR #14. A separate focused PR cannot be opened from a different branch under the current branch restriction; using this branch would instead update PR #14, broadening its unrelated token-revocation scope. No commit, push, or PR update was performed. PR #14 remains open and unmerged. The code is implemented and local tests pass for transport, but a focused PR and required remote CI remain outstanding because of the branch/PR constraint and full Ruff/Mypy blockers from the unfinished lifecycle work. No claim of production multi-host readiness is made.
