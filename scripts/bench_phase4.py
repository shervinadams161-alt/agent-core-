#!/usr/bin/env python3
"""Small, offline Phase 4 microbenchmarks using only the Python stdlib.

These figures characterize this local development sandbox, not production
hardware, real provider latency, or a network deployment. Example:
  python3 scripts/bench_phase4.py --repetitions 3 --tasks 500
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import platform
import statistics
import tempfile
import threading
import time
import tracemalloc
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.config import AgentConfig
from agent_core.memory import MemoryManager
from agent_core.orchestration import Orchestrator, TaskStatus
from agent_core.persistence import FileStore


def percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int((len(ordered) - 1) * p))]


def run_once(task_count: int) -> dict:
    max_workers = 4
    cfg = AgentConfig(
        max_workers=max_workers,
        max_queue_size=max(task_count, 1),
        max_task_history=max(task_count + 10, 100),
        default_timeout=10.0,
    )
    orch = Orchestrator(cfg)
    submit_start = time.perf_counter()
    tasks = [orch.submit(lambda: "ok") for _ in range(task_count)]
    submit_seconds = time.perf_counter() - submit_start
    completion_start = time.perf_counter()
    completed = orch.wait_all(timeout=20.0)
    completion_seconds = time.perf_counter() - completion_start
    if len(completed) != task_count or any(t.status != TaskStatus.SUCCEEDED for t in completed):
        raise RuntimeError("no-op task benchmark did not complete successfully")
    orch.shutdown()

    # Concurrency saturation; the counter is updated around a short local sleep.
    concurrent_count = min(task_count, 200)
    counter_lock = threading.Lock()
    active = 0
    peak_active = 0

    def short_work() -> str:
        nonlocal active, peak_active
        with counter_lock:
            active += 1
            peak_active = max(peak_active, active)
        time.sleep(0.005)
        with counter_lock:
            active -= 1
        return "done"

    orch2 = Orchestrator(cfg)
    concurrent_start = time.perf_counter()
    concurrent_tasks = [orch2.submit(short_work) for _ in range(concurrent_count)]
    orch2.wait_all(timeout=20.0)
    concurrent_seconds = time.perf_counter() - concurrent_start
    if any(t.status != TaskStatus.SUCCEEDED for t in concurrent_tasks):
        raise RuntimeError("concurrency benchmark task failed")
    orch2.shutdown()

    gc.collect()
    tracemalloc.start()
    baseline_current, _ = tracemalloc.get_traced_memory()
    memory = MemoryManager(max_entries=10_000)
    for i in range(10_000):
        memory.store("benchmark-agent", f"key-{i}", f"value-{i:05d}")
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    save_load_samples = []
    with tempfile.TemporaryDirectory() as directory:
        store = FileStore(os.path.join(directory, "state.json"))
        payload = {"payload": "x" * 4096, "sequence": list(range(100))}
        for _ in range(30):
            started = time.perf_counter()
            store.save(payload)
            store.load()
            save_load_samples.append(time.perf_counter() - started)

    return {
        "task_count": task_count,
        "noop_submit_ms": submit_seconds * 1000,
        "noop_wait_ms": completion_seconds * 1000,
        "noop_end_to_end_ms": (submit_seconds + completion_seconds) * 1000,
        "noop_submit_us_per_task": submit_seconds * 1_000_000 / task_count,
        "noop_end_to_end_us_per_task": (submit_seconds + completion_seconds) * 1_000_000 / task_count,
        "noop_throughput_tasks_per_s": task_count / (submit_seconds + completion_seconds),
        "concurrent_task_count": concurrent_count,
        "concurrent_elapsed_ms": concurrent_seconds * 1000,
        "observed_peak_active": peak_active,
        "configured_workers": max_workers,
        "memory_entries": memory.count(),
        "tracemalloc_current_delta_bytes": current - baseline_current,
        "tracemalloc_peak_delta_bytes": peak - baseline_current,
        "persistence_save_load_median_ms": statistics.median(save_load_samples) * 1000,
        "persistence_save_load_p95_ms": percentile(save_load_samples, 0.95) * 1000,
    }


def summarize(samples: list[dict]) -> dict:
    summary = {}
    for key in samples[0]:
        values = [item[key] for item in samples]
        if isinstance(values[0], (int, float)):
            summary[key] = statistics.median(values)
        else:
            summary[key] = values[0]
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--tasks", type=int, default=500)
    args = parser.parse_args()
    if args.repetitions < 1 or args.tasks < 1 or args.tasks > 9000:
        parser.error("repetitions must be >=1; tasks must be in [1, 9000]")
    samples = [run_once(args.tasks) for _ in range(args.repetitions)]
    print(json.dumps({
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "cpu_count_reported": os.cpu_count(),
        },
        "repetitions": args.repetitions,
        "samples": samples,
        "median": summarize(samples),
        "scope_note": "local stdlib-only microbenchmark; no external provider/network calls",
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
