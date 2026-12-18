# Test Verification Report

> **Historical report:** the counts below describe an earlier snapshot (1,633 passed). They are not
> the Mission 4 result. Current exact-tree results and CI evidence are in
> [`MISSION4_FINAL_REPORT.md`](MISSION4_FINAL_REPORT.md).

## Scope & Environment
- **Execution Mode**: 100% offline deterministic test suite using local SQLite databases, stub/mock providers, and `ApiServer` in-process HTTP dispatch.
- **External APIs**: Zero live calls to Gemini, Anthropic, OpenAI, or any external service; no real API keys used or required.

## Command & Results
- **Command**: `python3 scripts/run_pytest_compat.py`
- **Result**: `TEST_SUMMARY: PASSED=1633 FAILED=0 SKIPPED=1`

## Hardening & Security Regression Coverage
Added `tests/integration/test_hardening_and_security_repairs.py` verifying:
- **Priority 1**: Removal of `agent:run` bypass on memory, workflow, observability, and token endpoints; cross-agent ownership denial across tasks, sessions, memory, and evaluation reports; token revocation, expiration, and malformed-token rejection.
- **Priorities 2 & 5**: Cooperative timeout/cancellation propagation, `execution_uncertain` retry/compensation suppression, late completion tracking, interrupted `"running"` step reconciliation, and resume version compatibility.
- **Priority 3**: Input/output/cached token cost accounting via `PricingCatalog`, unknown pricing (`None` vs `fail_on_unknown_pricing`), `BudgetExceededError` enforcement, failure release, and `request_id` deduplication.
- **Priority 4**: `ReasoningOrchestrationBridge` `ToolSpec.input_schema` validation, schema-defined defaults, rejection of missing/invalid arguments and unknown/unauthorized tools without echo fallback.
- **Priority 6**: `HybridMemoryRetriever` lexical fallback on embedder failure, `embedding_mode` reporting, permission filtering, deduplication, and `MemoryConsolidator.rollback_last`.
- **Priority 7**: Evidence-based `SystemEvaluator.evaluate_execution` separating `operational_health_score` from `quality_score` (`None` when answer evidence is absent).
