# Agent Core

**Status: local components and host-composed demonstrations; not an integrated production agent platform.** No reasoning/decomposition engine, collaboration supervisor, typed message bus, authenticated API or complete identity/lifecycle layer is included. Phase 13 acceptance remains blocked. See [architecture](ARCHITECTURE.md), [integration](docs/system-integration.md), and [readiness](docs/PHASE13_READINESS_REPORT.md).

## Memory

A dependency-free Python 3.10+ layered memory library with SQLite persistence, owner-scoped operations, optimistic concurrency, lifecycle controls, and hybrid retrieval with a deterministic offline fallback.

```python
from agent_memory import SQLiteMemoryStore, HybridRetriever, Layer, SearchQuery

store = SQLiteMemoryStore('agent-memory.db')
record = store.create('agent-1', Layer.EPISODIC, 'Resolved timeout using backoff',
                      metadata={'outcome': 'success'}, provenance={'source': 'task-123'})
store.promote('agent-1', record.id, Layer.LONG_TERM, expected_revision=record.revision)
results = HybridRetriever(store).search('agent-1', SearchQuery('timeout backoff'))
```

Run `python -m unittest discover -s tests -v`, `python -m examples.basic`, and `python benchmarks/benchmark.py 1000`. See [architecture, security, migration and benchmark notes](docs/memory-architecture.md).

## Extensible tools

`agent_tools` provides a declarative versioned registry, strict JSON contracts, host-owned governance, approvals, audit hooks, and pluggable runtime interfaces. The included local subprocess adapter is **not a sandbox** and requires an explicit unsafe opt-in; production execution requires a trusted isolated adapter and governance integration. Run `python -m examples.tools` for a local demonstration. See [tool architecture and security](docs/tool-ecosystem.md).

## Durable workflows

`agent_workflow` adds declarative typed workflows, SQLite checkpoints, approvals, bounded local parallelism, recovery, fan-out, nested workflows, and governed tool-task routing. Run `python -m examples.workflows`. The coordinator is single-host, not distributed; external side effects require idempotent task adapters and careful recovery. See [workflow specification and API](docs/workflows.md).

## Knowledge and research

`agent_knowledge` provides scoped local ingestion, versioned chunk indexing, lexical/semantic retrieval, research plans, evidence tracking, and a structured RAG pipeline. Run `python -m examples.knowledge`. Sources are untrusted data; citation validation does not prove factual correctness. No live web research is included. See [knowledge and research documentation](docs/knowledge.md).

## Model intelligence and routing

`agent_models` provides provider/model metadata, capability-aware routing, budgets, circuit breakers and sanitized performance history. It includes a bridge to the knowledge RAG answer interface. Run `python -m examples.models` for a synthetic local example. **No real provider connectivity has been verified.** See [model routing documentation](docs/model-routing.md).

## Observability and evaluation

`agent_observability` provides opt-in scoped traces, content-minimized logs and metrics, failure analytics, deterministic evaluation, and baseline comparison. Run `python -m examples.observability` and `python benchmarks/evaluations.py`. See [observability documentation](docs/observability.md) and the [performance report](docs/observability-performance.md).
