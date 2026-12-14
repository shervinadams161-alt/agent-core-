"""Small reproducible local benchmark, not a substitute for production load tests."""
import platform
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_memory import HybridRetriever, Layer, SearchQuery, SQLiteMemoryStore


def main():
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 1000
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteMemoryStore(str(Path(directory) / 'bench.db'))
        start = time.perf_counter()
        for i in range(count):
            store.create('benchmark', Layer.EPISODIC, f'task {i} completed with outcome group {i % 10}')
        write = time.perf_counter() - start
        retriever = HybridRetriever(store)
        timings = []
        for _ in range(20):
            start = time.perf_counter()
            retriever.search('benchmark', SearchQuery('task outcome group 3', limit=10))
            timings.append((time.perf_counter() - start) * 1000)
        print(f'Python {platform.python_version()}, {platform.system()} {platform.machine()}, records={count}')
        print(f'create total={write:.3f}s mean={write/count*1000:.2f}ms')
        print(f'search n=20 median={statistics.median(timings):.2f}ms p95={sorted(timings)[18]:.2f}ms max={max(timings):.2f}ms')


if __name__ == '__main__': main()
