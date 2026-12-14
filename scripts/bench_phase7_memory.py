#!/usr/bin/env python3
"""Offline layered-memory insertion and lexical retrieval microbenchmark.

This measures the in-process standard-library implementation only. It makes
no embedding, provider, or network requests. Example:
  python3 scripts/bench_phase7_memory.py --repetitions 3 --records 1000 --queries 20
"""
from __future__ import annotations

import argparse
import gc
import json
import os
import platform
import statistics
import sys
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.memory import MemoryLayer, MemoryManager


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, int((len(ordered) - 1) * fraction))
    return ordered[index]


def one_sample(record_count: int, query_count: int) -> dict[str, float | int]:
    gc.collect()
    tracemalloc.start()
    baseline, _ = tracemalloc.get_traced_memory()
    manager = MemoryManager(max_entries=record_count + 1)
    started = time.perf_counter()
    for index in range(record_count):
        manager.remember(
            "bench-agent",
            f"memory-{index}",
            f"shared cluster topic-{index % 20} reference-{index % 100} record-{index}",
            layer=(MemoryLayer.SEMANTIC if index % 3 == 0 else MemoryLayer.EPISODIC),
            task_id=f"task-{index}",
            tags=(f"cluster-{index % 10}",),
            provenance={"source": "phase7-benchmark", "fixture": index % 5},
            ttl_seconds=0,
        )
    insert_seconds = time.perf_counter() - started
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    latencies: list[float] = []
    result_count = 0
    for index in range(query_count):
        query = f"shared cluster topic-{index % 20} reference-{index % 100}"
        query_start = time.perf_counter()
        result_count += len(manager.search(
            "bench-agent",
            query,
            layers=(MemoryLayer.SEMANTIC, MemoryLayer.EPISODIC),
            limit=10,
            half_life_seconds=None,
        ))
        latencies.append(time.perf_counter() - query_start)
    return {
        "records": record_count,
        "queries": query_count,
        "insert_ms": insert_seconds * 1000,
        "insert_us_per_record": insert_seconds * 1_000_000 / record_count,
        "retrieval_median_ms": statistics.median(latencies) * 1000,
        "retrieval_p95_ms": percentile(latencies, 0.95) * 1000,
        "retrieval_results_per_query": result_count / query_count,
        "tracemalloc_current_delta_bytes": current - baseline,
        "tracemalloc_peak_delta_bytes": peak - baseline,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--records", type=int, default=1000)
    parser.add_argument("--queries", type=int, default=20)
    args = parser.parse_args()
    if args.repetitions < 1 or not 1 <= args.records <= 10_000 or args.queries < 1:
        parser.error("repetitions and queries must be >= 1; records must be in [1, 10000]")
    samples = [one_sample(args.records, args.queries) for _ in range(args.repetitions)]
    keys = samples[0]
    median = {
        key: statistics.median(sample[key] for sample in samples)
        for key in keys
    }
    print(json.dumps({
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "cpu_count_reported": os.cpu_count(),
        },
        "repetitions": args.repetitions,
        "samples": samples,
        "median": median,
        "scope_note": "local in-process memory only; no embedding, provider, or network call",
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
