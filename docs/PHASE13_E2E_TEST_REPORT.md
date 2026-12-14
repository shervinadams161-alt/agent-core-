# Phase 13 test report

## New deterministic integration tests

`tests/test_system_integration.py` tests a locally composed, manually specified workflow with two concurrent test adapters synchronized by a barrier. One retrieves scoped source-backed evidence and invokes a compatible mock provider; the other retrieves authorized memory using a mock embedding provider. A downstream retry-safe step returns a transient result once, an approval gate persists a waiting checkpoint, a fresh engine instance resumes after approval, and a governed mock tool supplies the final output. Assertions cover citation attribution, retry bounds, no repeated completed work, cross-owner/project wrapper rejections, direct governance denial, worker trace context and privacy of fixture source text in spans. Trace roots are separate for the pre-approval and resumed runs.

A second test cancels a workflow during a governed tool call, verifies the cooperative mock runtime receives cancellation and a bounded timeout, and checks the cancelled checkpoint. Neither test establishes isolation: the runtime's isolation flag is a fixture assertion, not a sandbox. No network, real providers or production agents are involved.

## Existing regression coverage

`tests/test_workflow.py` additionally covers branch/join, partial failure, fan-out limits, concurrent execution, real subprocess crash/recovery, interrupted unsafe work, cancellation races, timeout uncertainty and compensation. `tests/test_tools.py` covers governance, sensitive-action approvals, schema and resource limits and concurrent idempotency. Model tests cover concurrent reservation and unconfirmed timeout; knowledge/memory tests cover scope, untrusted sources, deterministic fallback and concurrent writes. Observability tests cover best-effort telemetry and cross-thread trace propagation. These are primarily component tests: they do **not** prove end-to-end resource isolation, shared deadline enforcement, durable cross-store consistency, or hostile multi-tenant security.

Run `python -m unittest discover -s tests -v` and `python scripts/audit_imports.py`. Python 3.10–3.13 validation is performed by CI for the committed branch. Objective decomposition, agent supervision, typed messaging, authenticated requests, full cancellation/deadline propagation, and complete lifecycle tracing cannot be tested because those integrations do not exist; they remain acceptance blockers.
