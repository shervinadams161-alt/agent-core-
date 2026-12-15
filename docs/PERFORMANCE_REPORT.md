# Performance Benchmark Report

Measured via `PYTHONPATH=. python3 scripts/benchmark_unified.py` on Python 3.11.2 (stdlib-only, temporary SQLite DB):

| Benchmark | Workload | Measured Time | Per-Op Average |
| :--- | :--- | ---: | ---: |
| Reasoning Plan Generation | 100 plans (`DeterministicPlanningStrategy`) | 10.23 ms | 0.10 ms/plan |
| Memory Writes (SQLite) | 100 `MemoryService.remember()` calls | 65.76 ms | 0.66 ms/write |
| Hybrid Memory Search | 20 `HybridMemoryRetriever.search()` over 100 records | 67.28 ms | 3.36 ms/query |
| Workflow Parallel DAG | 20 runs x 10-step diamond DAG (`WorkflowEngine`) | 10.56 ms | 0.53 ms/workflow |
| Multi-Agent Supervisor | 20 runs x 3 delegated steps (`SupervisorAgent`) | 14.30 ms | 0.72 ms/run |
| Scoped Token Auth | 1,000 `TokenAuthority.issue()` + `verify()` | 12.62 ms | 0.013 ms/op |
