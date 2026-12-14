# Agent Core — Offline Validation Baseline

This repository began Phase 4 with only a 14-byte README: there was no agent implementation, package metadata, test suite, or CI configuration. The current branch contains a small, stdlib-only core and offline regression suite for orchestration, lifecycle, memory, tools, API, persistence, provider boundaries, security, concurrency, configuration, and the Phase 5 goal-oriented reasoning subsystem. This is not a claim that real provider connectivity or a production network API has been validated.

## Phase 5 reasoning core

The additive `agent_core.reasoning` package separates goal lifecycle, pluggable planning, dependency/resource validation, structured decisions, deterministic self-evaluation, and plan execution. `GoalRunner` adapts those layers to the existing `Orchestrator` and optionally a running `Agent`; existing `AgentConfig` and APIs remain compatible. The deterministic default planner only splits explicit newlines, semicolons, or `then`—it is not general natural-language understanding. No provider keys or network access are needed for the built-in workflows.

See [`docs/PHASE5_REASONING.md`](docs/PHASE5_REASONING.md) for architecture, public contracts, configuration, integration, and limitations. Runnable workflows are in [`examples/goal_workflow.py`](examples/goal_workflow.py) and [`examples/constrained_plan.py`](examples/constrained_plan.py). The offline microbenchmark and its recorded environment/results are documented in [`docs/PHASE5_PERFORMANCE_BASELINE.md`](docs/PHASE5_PERFORMANCE_BASELINE.md).

## Phase 7 layered memory

The backward-compatible `MemoryManager` now supports working, episodic, semantic, procedural, and long-term records; owner/task-scoped storage; hybrid lexical and optional embedding retrieval with deterministic fallback; retention, provenance, audit, promotion, deduplication, and controlled updates. `FileMemoryStorage` uses atomic JSON snapshots and migrates legacy key/value snapshots to the v2 record format without expiring those values. No embedding service is required by the offline path.

See [`docs/PHASE7_MEMORY_ARCHITECTURE.md`](docs/PHASE7_MEMORY_ARCHITECTURE.md), run [`examples/layered_memory.py`](examples/layered_memory.py), and use [`scripts/bench_phase7_memory.py`](scripts/bench_phase7_memory.py) for the reproducible memory microbenchmark.

## Run offline validation

```sh
python3 -m unittest discover -v
python3 -m unittest tests.test_memory_architecture -v
python3 -m compileall -q agent_core tests scripts examples
PYTHONPATH=. python3 examples/goal_workflow.py
PYTHONPATH=. python3 examples/constrained_plan.py
PYTHONPATH=. python3 examples/layered_memory.py
python3 scripts/bench_phase4.py --repetitions 3 --tasks 500
python3 scripts/bench_phase5.py --repetitions 3 --tasks 100
python3 scripts/bench_phase7_memory.py --repetitions 3 --records 1000 --queries 20
```

The provider implementation is an abstract interface plus `MockProvider` / `FakeTransport`; it never makes network calls. API authentication is disabled by default for local/offline use. Enable `AgentConfig(require_api_key=True, api_key=...)` before any future network adapter exposes the facade. Tool permissions are strict by default.

Historical Phase 4 findings remain in [`docs/PHASE4_VALIDATION_REPORT.md`](docs/PHASE4_VALIDATION_REPORT.md), [`docs/PHASE4_SECURITY_REPORT.md`](docs/PHASE4_SECURITY_REPORT.md), [`docs/PHASE4_PERFORMANCE_REPORT.md`](docs/PHASE4_PERFORMANCE_REPORT.md), and [`docs/PHASE4_TEST_MATRIX.md`](docs/PHASE4_TEST_MATRIX.md).
