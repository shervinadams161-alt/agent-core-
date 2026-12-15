# Hybrid Memory Architecture

`HybridMemoryRetriever` and `MemoryConsolidator` (`agent_core/memory/hybrid.py`) provide layered, permission-filtered memory retrieval and reversible consolidation over `MemoryService`.

## Retrieval & Fallback Behavior
- **Embedding Mode Transparency**: `MemoryProvenance` and `HybridScoredMemory` record `embedding_mode` (`"deterministic_hash"` for `DeterministicHashEmbedding`, `"neural_semantic"` when `EmbeddingProvider.is_neural_semantic` is `True`).
- **Reliable Lexical Fallback**: If semantic embedding computation fails or returns no candidates, `HybridMemoryRetriever` and `ModelTaskRunner` (`agent_core/runtime/model_executor.py`) fall back cleanly to lexical `MemoryService.search(...)` results without raising.
- **Permission & Deduplication**: Both semantic and lexical paths enforce `MemoryActor` scope/ownership permissions and deduplicate candidates by `record.id` before `ContextOptimizer` enforces token budgets.

## Consolidation Audit & Reversibility
- `MemoryConsolidator.consolidate(...)` protects critical records, records every consolidation pass in `audit_history()`, and supports `rollback_last(actor=...)` to restore superseded records.
