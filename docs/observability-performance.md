# Observability performance report

## Measured bottleneck and change

The SQLite telemetry path must write a span completion and its duration/count metrics. Separate transactions for each write are expensive. The implemented `finish_span` batches the span update and its metrics in one transaction. This avoids speculative changes to existing agent execution, retrieval, or routing algorithms; the only cross-subsystem changes are explicit context propagation and two optional scheduling fields on `TaskRequest`.

`python benchmarks/observability.py 200` compares a **reconstructed unbatched reference** (span start, span finish, then two separate metric writes) with the implemented batched finish (span start, then a combined finish and two metrics). Both use the same SQLite store and synthetic values. One local sandbox run on Linux x86_64, Python 3.11.2, 200 iterations:

| Path | Median per span | Total |
|---|---:|---:|
| Unbatched reference | 5.359 ms | 1,122.670 ms |
| Batched completion | 2.846 ms | 583.411 ms |

The benchmark checked equal span counts, successful status counts, and metric names/values. This is not a comparison to a previous repository release, a full equivalence proof, or a production capacity guarantee. It excludes events, memory sampling, concurrent traffic, provider work and network latency. Filesystem, SQLite/WAL configuration and load affect results. No timing threshold is enforced in CI; the functional tests and deterministic fixture comparison are the regression gates.

## Evaluation benchmark

`python benchmarks/evaluations.py` runs six synthetic cases against `benchmarks/datasets/observability-baseline.json`; the current fixture result is 6/6, mean score 1.0, with no regression. It checks deterministic rubric implementation and baseline comparison only. It does **not** measure production model quality, real agents, tool accuracy, or real-world task completion. A changed dataset fingerprint or lower per-case score is reported; timing is intentionally excluded from the deterministic report.
