"""Run with: python -m examples.basic"""
from tempfile import TemporaryDirectory
from pathlib import Path
from agent_memory import HybridRetriever, Layer, SearchQuery, SQLiteMemoryStore

with TemporaryDirectory() as directory:
    store = SQLiteMemoryStore(str(Path(directory) / 'memory.db'))
    event = store.create('agent-1', Layer.EPISODIC, 'Resolved a timeout by retrying with backoff',
                         metadata={'outcome': 'success'}, provenance={'source': 'task-123'})
    store.promote('agent-1', event.id, Layer.LONG_TERM, expected_revision=event.revision)
    for result in HybridRetriever(store).search('agent-1', SearchQuery('timeout backoff')):
        print(f'{result.score:.3f} {result.memory.layer.value}: {result.memory.content}')
