# Hybrid Memory Architecture

`HybridMemoryRetriever` and `MemoryConsolidator` (`agent_core/memory/hybrid.py`) provide permission-filtered retrieval and reversible consolidation over `MemoryService`.

## Retrieval and fallback behavior

- The built-in `DeterministicHashEmbedding` is a local, dependency-free 128-dimensional feature hash over lowercase word unigrams and character trigrams. It is not a learned or pretrained semantic model and should not be treated as synonym or cross-lingual understanding.
- With the default `AGENT_CORE_EMBEDDING_PROVIDER=deterministic_hash`, retrieval combines BM25 results with embedding-similarity candidates. Both candidate searches go through `MemoryService.search`, which enforces the actor's scope and ownership permissions. Candidates are deduplicated by record ID before `ContextOptimizer` applies the token budget.
- Setting `AGENT_CORE_EMBEDDING_PROVIDER=none` leaves BM25 retrieval enabled but disables embedding computation and embedding-based duplicate consolidation. `embedding_mode` is reported as `lexical_only` for this setting.
- If embedding computation raises, retrieval retains the permission-filtered lexical results and reports `lexical_fallback`; no live provider or network call is made by the built-in embedder.
- A caller-supplied provider may set `is_neural_semantic = True`, which is reflected in provenance as `neural_semantic`. The repository does not ship a neural or hosted embedding provider; applications that inject one are responsible for its implementation and data-handling boundary.

## Consolidation audit and reversibility

- `MemoryConsolidator.consolidate(...)` uses the configured local embedding implementation to find potential duplicates, protects critical records, and records removed snapshots in `audit_history()`.
- `rollback_last(actor=...)` attempts to restore those snapshots using the supplied actor. When embeddings are disabled, consolidation still performs expiry cleanup but does not cluster or delete records as embedding duplicates.
