# Agent Core memory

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
