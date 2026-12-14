# Phase 7 — Advanced Memory Architecture

Phase 7 adds an offline-first, modular memory subsystem while preserving the
legacy `MemoryManager` key/value API. The implementation is divided into
records and query types (`memory_types.py`), storage (`memory_storage.py`),
retrieval (`memory_retrieval.py`), consolidation (`memory_consolidation.py`),
auditing (`memory_audit.py`), and the compatibility facade
(`memory_manager.py` / `memory.py`). It adds no runtime dependencies and makes
no provider or network calls by default.

## Memory layers

All records have one validated `owner_id`; reads and searches always require
that owner. The storage key is `(owner, layer, key)` for durable knowledge and
procedures, and `(owner, layer, task_id, key)` for working and episodic
records. Thus two tasks may use the same scratch key without overwriting or
retrieving each other's active state.

| Layer | Use | Default retention |
|---|---|---|
| `working` | Active task context and temporary execution state; requires `task_id` | 1 hour |
| `episodic` | Prior task experiences, ordered `MemoryEvent`s, outcomes and timestamps; requires `task_id` | 30 days |
| `semantic` | Facts and concepts with typed subject/predicate/object relationships | Until deleted |
| `procedural` | Reusable instructions with an independent `procedure_version` | Until deleted |
| `long_term` | Persistent owner-scoped information and the legacy key/value namespace | Until deleted |

`RetentionPolicy` changes the default per-layer TTL. A call may provide a
positive `ttl_seconds`, an absolute `expires_at`, or `ttl_seconds=0` to
explicitly retain that record without expiry. `purge_expired(owner_id)` performs
an auditable sweep; expired records are already excluded from reads and
retrieval even before the sweep. When an expired key is reused, only that
expired record is removed. Capacity is still bounded by the `MemoryManager`
`max_entries` setting and uses global least-recently-used eviction; evictions
are audited without recording content.

Example typed records:

```python
from agent_core.memory import MemoryEvent, MemoryLayer, MemoryManager, MemoryRelation

memory = MemoryManager()
working = memory.remember_working("agent-1", "task-7", "draft", "outline in progress")
episode = memory.record_episode(
    "agent-1", "task-7", "task-7-result", "Report completed",
    event_sequence=("started", "source_checked", "completed"), outcome="success",
    provenance={"source": "task-runner", "run_id": "run-7"},
)
fact = memory.remember_fact(
    "agent-1", "warsaw-capital", "Warsaw is the capital of Poland",
    relationships=(MemoryRelation("Warsaw", "capital_of", "Poland"),),
    provenance={"source": "verified-reference"},
)
procedure = memory.remember_procedure(
    "agent-1", "release-checklist", "run tests; review changes; publish release"
)
```

`MemoryRecord` is immutable and versioned. It carries timestamps, tags,
relationships, episode events, task/outcome fields, importance/confidence,
procedure version and structured provenance. Returned mappings and sequences
are detached/immutable; `to_dict()` produces a detached JSON representation.

## Backward compatibility and updates

The original calls remain available from `agent_core.memory` and top-level
`agent_core`:

- `store(agent_id, key, value)` writes a non-expiring `long_term` entry and
  retains the historical overwrite behavior.
- `recall`, `recall_all`, `delete`, `clear`, and `count` continue to work.
  `recall`/`recall_all` address the `long_term` compatibility layer; `clear`
  removes all layers for the owner.
- `snapshot()` and `restore()` remain available, with a versioned v2 format
  for full metadata.

New `remember(...)` writes reject a conflicting key by default. Select
`ConflictPolicy.REPLACE`, `KEEP_EXISTING`, or `MERGE` deliberately. An
`expected_version` supplies compare-and-set semantics; stale writes/deletes
raise `MemoryConflictError`. Replacements increment the record version and
preserve its stable ID and original creation time. Procedure updates also
advance `procedure_version`; callers should use an explicit update policy.
Semantic relationship conflicts are reported by
`memory.consolidator.detect_conflicts(owner_id)` and are not automatically
resolved.

## Storage interfaces and migration

`MemoryStorage` is the owner-scoped repository protocol. The default
`InMemoryMemoryStorage` is bounded and thread-safe. `FileMemoryStorage(path)`
implements the same contract by storing a v2 JSON snapshot using the existing
`FileStore` atomic, mode-0600 replacement. A failed file publish rolls back the
in-memory change. This file adapter is single-process; it does not provide
cross-process coordination or database-style incremental writes. Applications
can provide another `MemoryStorage` implementation without changing the
manager or retriever.

Snapshot migration is append-only and loss-aware:

1. Current snapshots use `{"version": 2, "records": [...]}`.
2. A v1 flat snapshot (`{"version": 1, "entries": [...]}`) or the original
   nested `{agent_id: {key: value}}` snapshot migrates each old value to a
   non-expiring `long_term` record with the same owner, key, and content.
   Migrated records carry `legacy_snapshot_v1` / `legacy_nested_snapshot`
   provenance and deterministic legacy IDs.
3. `FileMemoryStorage` atomically rewrites a successfully migrated old file as
   v2. `MemoryManager.restore()` also accepts either old format and emits a
   metadata-only restore audit event.
4. `MemoryManager.restore()` preserves the historical in-memory behavior of
   retaining the newest entries when input exceeds capacity; its restore audit
   reports `records_dropped_by_capacity`. `FileMemoryStorage` is stricter: it
   refuses to open or restore an oversized snapshot and leaves the existing
   file untouched. Increase `max_entries` before opening it if every record
   must remain available.

A migration dry-run is available through
`migrate_memory_snapshot(snapshot)`, which returns parsed records and whether
the format was upgraded without mutating storage.

## Retrieval

`MemoryQuery` requires an `owner_id` and non-empty query text or context. It
supports:

- layer, task ID, source, tag (`all`/`any`), key-prefix, and creation-time
  filters;
- separate query text and context text, so the caller can rank against both
  the current question and active task context;
- a result limit, time-decay half-life, and `max_context_chars` budget;
- configurable lexical, semantic, context and recency weights.

`HybridMemoryRetriever` combines deterministic lexical relevance, optional
embedding similarity, context relevance, and recency. Lexical scoring uses
IDF-weighted token coverage with a phrase bonus. Semantic scoring is cosine
similarity over vectors returned by the injected `EmbeddingProvider`. Recency
uses `2 ** (-age / half_life_seconds)`. Active weights are normalized before
combination. Exact normalized duplicate content is collapsed in results; the
winning result lists the other record IDs in `duplicate_ids` without deleting
stored records.

If no embedding provider is configured, or it raises/returns an invalid
vector, the retriever records an `embedding_fallback` audit event and
redistributes the semantic weight to deterministic lexical scoring. Thus
retrieval remains available and stable during an embedding outage. The
built-in `DeterministicHashEmbedding` demonstrates the interface offline but
is **not** a learned semantic model. A production embedding implementation
must be injected explicitly; this implementation currently embeds candidate
records during a query and does not persist a vector index.

```python
from agent_core.memory import MemoryLayer, MemoryManager, MemoryQuery

query = MemoryQuery(
    owner_id="agent-1",
    text="Warsaw capital Poland",
    context="geography verification",
    layers=(MemoryLayer.SEMANTIC, MemoryLayer.EPISODIC),
    limit=5,
    max_context_chars=4000,
)
results = memory.retrieve(query)
context = memory.build_context(query, max_chars=4000)
```

The context builder includes ranked records only when the rendered entry fits
its character budget; it does not mutate or truncate the stored record.

## Consolidation

`MemoryConsolidator` provides explicit, auditable building blocks:

- `detect_duplicates` groups exact normalized text by default; an explicit
  similarity threshold enables token-Jaccard near-duplicate candidates.
- `consolidate_duplicates` only reports by default. Deleting all but the
  chosen oldest/newest item requires `delete_duplicates=True`.
- `MemorySummarizer` is an interface for caller-supplied summarizers.
  `DeterministicMemorySummarizer` deduplicates source lines and truncates to a
  caller limit; it is a predictable offline baseline, not abstractive
  summarization.
- `summarize` records source record IDs and summarizer name in provenance.
- `promote(owner, record_id, to_layer, move=False)` copies a record into a
  different layer with a promotion chain. The source remains unless
  `move=True` is explicitly requested.
- semantic relationship conflicts are surfaced for explicit operator or
  application resolution; no fact is silently overwritten.
- promotion or summarization into `working` / `episodic` memory accepts an
  explicit target `task_id`; procedural promotion and summaries receive a
  monotonic `procedure_version` like any other controlled procedure update.

## Privacy and reliability

- Every repository read/list/delete is owner-scoped; task-scoped layers also
  require the same task ID. Retrieval and summaries reject another owner's
  record IDs. No implicit shared/global search exists.
- Content, keys, relationships and string metadata pass through the existing
  `SecretRedactor`; metadata fields named like credentials are replaced. This
  is best-effort redaction, not a guarantee—do not store secrets or credentials
  in memory.
- `MemoryAuditLog` is a bounded, thread-safe, process-local default. Audit
  events contain operation, owner, record IDs, hashes/counts and score/query
  metadata only—never record contents or raw query text. Applications needing
  durable audit history should inject a `MemoryAuditSink` implementation.
- File snapshots use `FileStore`'s restrictive mode and atomic replacement,
  but are plaintext and have no encryption-at-rest. Back up and protect the
  containing directory. Multiple processes must not independently write the
  same JSON snapshot.
- The in-memory implementation is bounded and serializes writes under a lock;
  expected-version updates are atomic within the configured storage instance.
  Use a transactional storage adapter for multi-process writers.

## Tests, example, and benchmark

Run the offline validation from the repository root:

```sh
python3 -m unittest tests.test_memory_architecture -v
python3 -m unittest discover -v
python3 -m compileall -q agent_core tests scripts examples
PYTHONPATH=. python3 examples/layered_memory.py
python3 scripts/bench_phase7_memory.py --repetitions 3 --records 1000 --queries 20
```

Tests cover all five layers, timestamped episodes and procedure versions,
lexical/semantic ranking, metadata and time filters, context budgets,
deterministic embedding fallback, deduplication, provenance, promotion and
summarization, retention, persistence and v1/nested migration, optimistic and
concurrent updates, concurrent distinct writes, deletion, owner/task isolation,
conflicting semantic relationships, secret redaction, and metadata-only
auditing.

The benchmark uses 1,000 in-process records and 20 lexical queries per
repetition, with three repetitions. Captured in this workspace on Python 3.11.2,
Linux x86_64 (`glibc 2.36`), two reported CPUs:

| Metric | Median |
|---|---:|
| Insert 1,000 records | 873.82 ms |
| Insert time per record | 873.82 µs |
| Query latency median (20 queries) | 13.14 ms |
| Query latency p95 (per repetition, median across runs) | 13.63 ms |
| Results per query | 10 |
| Traced retained allocation after insertion | 1,397,622 bytes |
| Traced peak allocation during insertion | 1,399,844 bytes |

This is a local microbenchmark, not an SLO or production capacity claim. It
measures the pure-Python lexical in-memory path, includes bounded audit records,
and excludes embedding calls, file I/O, external providers, contention across
processes, and host-level RSS.
