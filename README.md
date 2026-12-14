# Agent Core — Offline Validation Baseline

This repository began Phase 4 with only a 14-byte README: there was no agent implementation, package metadata, test suite, or CI configuration. The current branch contains a small, stdlib-only core and offline regression suite for orchestration, lifecycle, memory, tools, API, persistence, provider boundaries, security, concurrency, configuration, and the Phase 5 goal-oriented reasoning subsystem. This is not a claim that real provider connectivity or a production network API has been validated.

## Phase 5 reasoning core

The additive `agent_core.reasoning` package separates goal lifecycle, pluggable planning, dependency/resource validation, structured decisions, deterministic self-evaluation, and plan execution. `GoalRunner` adapts those layers to the existing `Orchestrator` and optionally a running `Agent`; existing `AgentConfig` and APIs remain compatible. The deterministic default planner only splits explicit newlines, semicolons, or `then`—it is not general natural-language understanding. No provider keys or network access are needed for the built-in workflows.

See [`docs/PHASE5_REASONING.md`](docs/PHASE5_REASONING.md) for architecture, public contracts, configuration, integration, and limitations. Runnable workflows are in [`examples/goal_workflow.py`](examples/goal_workflow.py) and [`examples/constrained_plan.py`](examples/constrained_plan.py). The offline microbenchmark and its recorded environment/results are documented in [`docs/PHASE5_PERFORMANCE_BASELINE.md`](docs/PHASE5_PERFORMANCE_BASELINE.md).

## Run offline validation

```sh
python3 -m unittest discover -v
python3 -m compileall -q agent_core tests scripts examples
python3 examples/goal_workflow.py
python3 examples/constrained_plan.py
python3 scripts/bench_phase4.py --repetitions 3 --tasks 500
python3 scripts/bench_phase5.py --repetitions 3 --tasks 100
```

The provider implementation is an abstract interface plus `MockProvider` / `FakeTransport`; it never makes network calls. API authentication is disabled by default for local/offline use. Enable `AgentConfig(require_api_key=True, api_key=...)` before any future network adapter exposes the facade. Tool permissions are strict by default.

Historical Phase 4 findings remain in [`docs/PHASE4_VALIDATION_REPORT.md`](docs/PHASE4_VALIDATION_REPORT.md), [`docs/PHASE4_SECURITY_REPORT.md`](docs/PHASE4_SECURITY_REPORT.md), [`docs/PHASE4_PERFORMANCE_REPORT.md`](docs/PHASE4_PERFORMANCE_REPORT.md), and [`docs/PHASE4_TEST_MATRIX.md`](docs/PHASE4_TEST_MATRIX.md).
