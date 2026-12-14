# Phase 5 performance baseline

This is a reproducible local microbenchmark for the deterministic planning and orchestration path. It is a comparison baseline, not a production SLO or a provider/model benchmark.

## Method

Run from the repository root:

```sh
python3 scripts/bench_phase5.py --repetitions 3 --tasks 100
```

The script uses only the standard library. Each repetition plans and runs 100 independent CPU-1 tasks with a four-task parallel limit and a no-op local handler. Planning timing is the median of ten plans per repetition while `tracemalloc` is active. Execution timing includes the local `Orchestrator`, task dispatch, result aggregation, and deterministic evaluation. It makes no provider or network calls. The reported memory delta is Python traced allocation during the planning sample; it is not process RSS and does not include execution.

## Recorded result

Captured in this workspace on **2026-12-14**:

| Metric | Median |
|---|---:|
| Plan time (100 tasks) | 6.99 ms |
| Planning time per task | 69.87 µs |
| Goal execution time (100 no-op tasks) | 37.27 ms |
| Execution time per task | 372.67 µs |
| Execution throughput | 2,683.32 tasks/s |
| Scheduled batches | 25 |
| Maximum batch width | 4 |
| Traced current allocation delta after planning | 32,724 bytes |
| Traced peak allocation delta during planning | 65,843 bytes |

Environment reported by the script: Python 3.11.2, Linux x86_64 (`glibc 2.36`), two CPUs reported by the container. Per-repetition wall-clock values varied; small changes in machine load, interpreter, and scheduling can materially affect this small workload.

## Interpretation and limits

- These measurements show that the bounded, deterministic local path completes the 100-task smoke workload in this environment. They do **not** establish throughput for model calls, network I/O, long-running handlers, real resource contention, or production hardware.
- Task outputs are intentionally short; memory does not approximate large artifacts or long-lived application histories.
- The time estimate used for planning is caller-supplied metadata. The benchmark does not infer task duration or demonstrate deadline accuracy.
- For a meaningful comparison, keep Python version, host, task count, concurrency, and repetition count fixed, retain the raw JSON output, and compare multiple runs. The script prints environment metadata and per-repetition samples for that purpose.

To smoke-test the benchmark in CI, use a smaller workload such as `python scripts/bench_phase5.py --repetitions 1 --tasks 50`.
