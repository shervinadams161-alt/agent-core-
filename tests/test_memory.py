import concurrent.futures
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_memory import (ConflictError, DuplicateError, HybridRetriever, Layer, NotFoundError,
                          SQLiteMemoryStore, SearchQuery, find_conflicts, find_duplicates, summarize)


class Clock:
    def __init__(self): self.value = datetime(2025, 1, 1, tzinfo=timezone.utc)
    def __call__(self): return self.value


class MockEmbedding:
    def embed(self, texts):
        return [[float('cat' in t.lower()), float('dog' in t.lower()), 0.1] for t in texts]


class BrokenEmbedding:
    def embed(self, texts): raise RuntimeError('offline')


class InvalidEmbedding:
    def embed(self, texts): return [[float('nan')]] * len(texts)


class MockSummarizer:
    def summarize(self, memories): return ' / '.join(m.content for m in memories)


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / 'memory.db')
        self.clock = Clock()
        self.store = SQLiteMemoryStore(self.path, clock=self.clock, working_context_limit=30)

    def test_layers_persistence_and_provenance(self):
        a = self.store.create('a', Layer.EPISODIC, 'task completed', metadata={'outcome': 'success', 'events': ['start', 'finish']}, provenance={'source': 'task-1'})
        self.assertEqual(SQLiteMemoryStore(self.path, clock=self.clock).get('a', a.id), a)
        copy = self.store.promote('a', a.id, Layer.LONG_TERM, expected_revision=1)
        self.assertEqual(copy.provenance['promoted_from']['id'], a.id)
        self.assertEqual(copy.provenance['source'], 'task-1')
        self.assertEqual(len(find_duplicates(self.store, 'a')), 1)
        self.assertEqual(self.store.get('a', a.id), a)
        with self.assertRaises(ConflictError): self.store.promote('a', a.id, Layer.SEMANTIC, expected_revision=2)

    def test_update_cas_conflict_and_secret_guard(self):
        a = self.store.create('a', Layer.SEMANTIC, 'blue', metadata={'subject': 'sky', 'predicate': 'color'})
        with self.assertRaises(ConflictError):
            self.store.create('a', Layer.SEMANTIC, 'green', metadata={'subject': 'sky', 'predicate': 'color'})
        b = self.store.create('a', Layer.SEMANTIC, 'green', metadata={'subject': 'sky', 'predicate': 'color'}, allow_conflicts=True)
        self.assertEqual(len(find_conflicts(self.store, 'a')), 1)
        updated = self.store.update('a', b.id, 1, content='gray', allow_conflicts=True)
        self.assertEqual(updated.revision, 2)
        with self.assertRaises(ConflictError): self.store.update('a', b.id, 1, content='orange')
        with self.assertRaises(ValueError): self.store.update('a', a.id, 1, content='password=hunter2')
        with self.assertRaises(ValueError): self.store.create('a', Layer.WORKING, 'hello', metadata={'api_key': 'abc'})
        self.assertEqual(self.store.get('a', a.id), a)

    def test_duplicates_working_limit_and_procedure_version(self):
        self.store.create('a', Layer.WORKING, '  Some text  ')
        with self.assertRaises(DuplicateError): self.store.create('a', Layer.WORKING, 'some   TEXT')
        with self.assertRaises(ValueError): self.store.create('a', Layer.WORKING, 'x' * 30)
        p1 = self.store.create('a', Layer.PROCEDURAL, 'step one', logical_key='workflow')
        p2 = self.store.create('a', Layer.PROCEDURAL, 'step two', logical_key='workflow')
        self.assertEqual((p1.procedure_version, p2.procedure_version), (1, 2))
        with self.assertRaises(ValueError): self.store.update('a', p1.id, 1, content='change')
        self.store.delete('a', p2.id)
        p3 = self.store.create('a', Layer.PROCEDURAL, 'step three', logical_key='workflow')
        self.assertEqual(p3.procedure_version, 3)

    def test_expiration_and_retention_promotion(self):
        expiry = self.clock.value + timedelta(hours=1)
        a = self.store.create('a', Layer.EPISODIC, 'temporary', expires_at=expiry)
        b = self.store.promote('a', a.id, Layer.LONG_TERM, expected_revision=1)
        self.assertEqual(b.expires_at, expiry)
        self.clock.value = expiry
        self.assertIsNone(self.store.get('a', a.id))
        self.assertEqual(self.store.list('a'), [])
        self.assertEqual(self.store.purge_expired('a'), 2)
        self.assertEqual(self.store.purge_expired('a'), 0)
        self.assertEqual(len([e for e in self.store.audit_log('a') if e['action'] == 'expire']), 2)

    def test_isolation_delete_and_audit(self):
        a = self.store.create('a', Layer.LONG_TERM, 'private', provenance={'source': 'note'})
        self.assertIsNone(self.store.get('b', a.id))
        self.assertFalse(self.store.delete('b', a.id))
        with self.assertRaises(NotFoundError): self.store.update('b', a.id, 1, content='new')
        with self.assertRaises(NotFoundError): self.store.promote('b', a.id, Layer.EPISODIC, expected_revision=1)
        self.assertEqual(self.store.list('b'), [])
        self.assertTrue(self.store.delete('a', a.id))
        self.assertIsNone(SQLiteMemoryStore(self.path, clock=self.clock).get('a', a.id))
        self.assertNotIn('private', str(self.store.audit_log('a')))
        self.assertTrue(all('owner' not in e for e in self.store.audit_log('b')))
        with self.assertRaises(ValueError): self.store.list('')

    def test_search_ranking_metadata_context_time_and_dedup(self):
        a = self.store.create('a', Layer.SEMANTIC, 'cat facts', metadata={'topic': 'pets'}, provenance={'source': 'book'})
        self.clock.value += timedelta(days=1)
        b = self.store.create('a', Layer.EPISODIC, 'dog facts', metadata={'topic': 'pets'})
        self.store.create('a', Layer.LONG_TERM, 'cat facts', metadata={'topic': 'pets'})
        self.store.create('b', Layer.SEMANTIC, 'cat facts', metadata={'topic': 'pets'})
        search = HybridRetriever(self.store, MockEmbedding(), clock=self.clock)
        results = search.search('a', SearchQuery('cat', metadata={'topic': 'pets'}, layers=(Layer.SEMANTIC, Layer.EPISODIC)))
        self.assertEqual(results[0].memory.id, a.id)
        self.assertEqual(results[0].memory.provenance['source'], 'book')
        self.assertEqual(sum(r.memory.content == 'cat facts' for r in search.search('a', SearchQuery('cat'))), 1)
        self.assertTrue(all(r.memory.owner == 'a' and r.retrieval_method == 'provider' for r in results))
        self.assertEqual(search.search('a', SearchQuery('facts', layers=(Layer.EPISODIC,)))[0].memory.id, b.id)
        self.assertEqual(search.search('a', SearchQuery('facts', context='dog'))[0].memory.id, b.id)
        timed = search.search('a', SearchQuery('facts', layers=(Layer.SEMANTIC, Layer.EPISODIC), half_life_seconds=3600))
        self.assertEqual(timed[0].memory.id, b.id)
        earlier = search.search('a', SearchQuery('cat', as_of=a.created_at, metadata={'topic': 'pets'}))
        self.assertEqual([r.memory.id for r in earlier], [a.id])
        self.assertEqual(search.search('a', SearchQuery('cat', metadata={'topic': 'none'})), [])

    def test_embedding_failures_fallback_deterministically(self):
        self.store.create('a', Layer.SEMANTIC, 'caterpillar habitat')
        query = SearchQuery('caterpillar')
        expected = HybridRetriever(self.store, clock=self.clock).search('a', query)
        for provider in (BrokenEmbedding(), InvalidEmbedding()):
            actual = HybridRetriever(self.store, provider, clock=self.clock).search('a', query)
            self.assertEqual(actual, expected)
            self.assertEqual(actual[0].retrieval_method, 'deterministic-fallback')

    def test_summarizer_is_explicit_and_owner_scoped(self):
        a = self.store.create('a', Layer.EPISODIC, 'one')
        b = self.store.create('b', Layer.EPISODIC, 'two')
        self.assertEqual(summarize(self.store, 'a', [a.id], MockSummarizer()), 'one')
        with self.assertRaises(LookupError): summarize(self.store, 'a', [a.id, b.id], MockSummarizer())
        self.assertEqual(len(self.store.list('a')), 1)

    def test_concurrent_duplicate_and_versions(self):
        def duplicate(_):
            try: return self.store.create('a', Layer.EPISODIC, 'same event').id
            except DuplicateError: return None
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(duplicate, range(8)))
        self.assertEqual(sum(result is not None for result in results), 1)
        def procedure(i):
            return self.store.create('a', Layer.PROCEDURAL, f'procedure step {i}', logical_key='release').procedure_version
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            versions = list(pool.map(procedure, range(8)))
        self.assertEqual(sorted(versions), list(range(1, 9)))

    def test_purge_is_scoped_and_invalid_time_is_rejected(self):
        expiry = self.clock.value + timedelta(seconds=1)
        a = self.store.create('a', Layer.LONG_TERM, 'a data', expires_at=expiry)
        b = self.store.create('b', Layer.LONG_TERM, 'b data', expires_at=expiry)
        with self.assertRaises(ValueError): self.store.create('a', Layer.EPISODIC, 'invalid', expires_at=datetime(2025, 1, 2))
        self.clock.value = expiry
        self.assertEqual(self.store.purge_expired('a'), 1)
        self.assertEqual(self.store.purge_expired('b'), 1)
        self.assertEqual([e['memory_id'] for e in self.store.audit_log('a') if e['action'] == 'expire'], [a.id])
        self.assertEqual([e['memory_id'] for e in self.store.audit_log('b') if e['action'] == 'expire'], [b.id])

    def test_concurrent_writes_and_cas(self):
        def create(i): return self.store.create('a', Layer.EPISODIC, f'event {i}')
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            records = list(pool.map(create, range(40)))
        self.assertEqual(len({x.id for x in records}), 40)
        self.assertEqual(len(self.store.list('a')), 40)
        def change(i):
            try: return self.store.update('a', records[0].id, 1, content=f'change {i}').revision
            except ConflictError: return None
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(change, range(8)))
        self.assertEqual(results.count(2), 1)
        self.assertEqual(results.count(None), 7)


if __name__ == '__main__': unittest.main()
