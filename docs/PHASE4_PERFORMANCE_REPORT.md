# Phase 4 — Local Performance Report

**Date:** 2026-12-14 (UTC)
**Branch:** `arena/ad77635c-agent-core`
**Environment:** Python 3.11.2; Linux `6.1.158+` x86_64 / glibc 2.36; 2 CPUs reported by `os.cpu_count()`; local sandbox filesystem. Measurements characterize this sandbox only.

## Method and command

All measurements use the stdlib-only script `scripts/bench_phase4.py`; no provider, network endpoint, database, or external service is contacted.

```sh
python3 scripts/bench_phase4.py --repetitions 3 --tasks 500
```

The script measures task submit/wait/end-to-end overhead for 500 no-op tasks; 200 tasks containing a 5 ms local sleep to observe concurrency saturation; `tracemalloc` growth for 10,000 memory entries; and 30 save+load pairs per repetition using a 4 KiB JSON payload on a temporary local filesystem. Values below are medians across three repetitions unless otherwise stated.

## Measured results

| Metric | Measured result | Interpretation |
|---|---:|---|
| No-op task submissions (500) | 24.96 ms total; **49.92 µs/task** | Submission/admission overhead only, includes Python and local scheduler setup |
| No-op task wait/dispatch (500) | 72.90 ms total | Time from after submission until task completion collection |
| No-op submit + wait | 97.86 ms total; **195.72 µs/task** | End-to-end local task overhead, not provider latency |
| No-op task throughput | **5,109 tasks/s** | Derived from measured batch elapsed time; 3-run range 4,081–5,510 tasks/s |
| Concurrent short tasks | 200 tasks in **281.17 ms** median; range 275.01–288.58 ms | Each callable sleeps 5 ms; 4 workers configured |
| Observed active callables | **4** peak with 4 workers | Confirms local concurrency reaches configured bound in this test |
| Memory for 10,000 entries | **3,134,682 B current / 3,135,018 B peak** traced delta (~313.5 B/entry) | `tracemalloc` only; not process RSS or persisted storage |
| Persistence save+load | **0.853 ms median / 1.084 ms p95** per pair | 4 KiB JSON, local temporary filesystem, file fsync + atomic replace + load |

The submission samples ranged from 19.86–34.03 ms; full no-op batch elapsed time ranged 90.74–122.52 ms. These variations are expected for a shared sandbox and are not treated as SLOs.

## Queue and scheduling overhead

Queue admission is protected by a lock and capped at configured `max_queue_size` for not-yet-started tasks. The measured 500-task test uses a capacity of 500 and a four-worker `ThreadPoolExecutor`; the 24.96 ms submit result includes task object creation, ID generation, queue admission and executor submission. The 72.90 ms wait/dispatch result includes helper-thread startup and task completion. This is a combined measurement, not a standalone benchmark of the Python queue implementation. Queue-bound and task-history behavior is also covered by `tests/test_orchestration.py::test_bounded_queue` and `::test_task_history_is_bounded_and_old_terminal_records_evicted`.

## Memory and persistence notes

- The 3.13 MB result is Python-heap allocation attributed by `tracemalloc` while adding 10,000 short string entries to `MemoryManager`; it excludes interpreter baseline, native allocations not tracked by `tracemalloc`, allocator fragmentation, RSS, and disk data.
- A linear **estimate only** would be roughly 31 MB traced memory for 100,000 similarly sized entries. This is not a measurement or guarantee; value lengths and dictionary/allocator behavior change the result.
- Persistence latency is sensitive to filesystem cache, fsync behavior, container overlay storage, and payload size. Production disk/DB latency was not measured.

## Not measured / limitations

- **Real provider latency and throughput: NOT RUN / BLOCKED.** No real provider client/credentials are present; no API connectivity claim is made.
- No production hardware comparison, long-duration soak, tail-latency SLO, CPU-bound workload, memory RSS, GC pause, cross-process contention, database benchmark, network benchmark, or external load test was performed.
- Python threads cannot be forcefully stopped safely. A blocked/timed-out callable can occupy one bounded call slot indefinitely. The code caps this at `max_workers`; later calls may time out waiting for capacity. The benchmark's successful short callables do not model that failure mode's lifetime.
- The configured worker count was 4 while the sandbox reports 2 CPUs; results should not be extrapolated to a different CPU quota.
- CI runs only a small benchmark smoke test (`--repetitions 1 --tasks 50`) to verify the script; its timing is intentionally not a performance gate.

## Unresolved performance issues

- No production workload profile or performance SLO was supplied, so there is no target against which to declare a pass/fail threshold.
- Real-provider latency, remote API throughput, database persistence latency, large-prompt memory growth, CPU-bound task scaling, and long-run leak/soak behavior remain unmeasured.
- `max_workers=4` is a baseline default, not a tuned production value. A production deployment must benchmark its own quota and provider characteristics.
- Timeout/cancellation cannot stop arbitrary Python callables; although detached calls are bounded, permanently blocked functions can exhaust the bounded call slots. Process isolation or cooperative provider cancellation is a future design decision.

## Reproducibility

Run the command above from the repository root. The script prints environment details, per-run samples and medians as JSON. For comparisons, use the same Python build, CPU quota, filesystem, payload sizes and repetition count; do not compare these sandbox figures directly with production service targets.
