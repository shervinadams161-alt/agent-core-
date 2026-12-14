# Phase 4 — Test Matrix

**Date:** 2026-12-14 (UTC)
**Branch:** `arena/ad77635c-agent-core`
**Test policy:** deterministic local tests only; no real provider calls or destructive external tests. The initial repository contained no existing tests, so the suite listed here was created with the Phase 4 baseline. No tests were removed or weakened to get a pass.

## Commands and aggregate results

```sh
python3 -m unittest discover -v
# Final local run: 71 passed, 0 failed, 0 skipped

python3 -m compileall -q agent_core tests scripts
# exit 0

python3 -m pip check
# No broken requirements found.

.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
# editable installation succeeded in venv; agent_core.__version__ == 0.1.0

python3 scripts/bench_phase4.py --repetitions 3 --tasks 500
# local benchmark completed; details in PHASE4_PERFORMANCE_REPORT.md
```

The direct system Python installation command was blocked by the OS's PEP 668 externally-managed environment; using a virtual environment succeeded. The test runner itself uses only `unittest` and the standard library.

## Scope-to-test matrix

| Scope | Offline checks | Primary evidence | Result |
|---|---|---|---|
| **A. Task orchestration** | Submit/success; provider task; failure isolation; retry success/exhaustion; duplicate/invalid IDs; bounded pending queue/history; unknown task; callable result validation; wait timeout | `tests/test_orchestration.py` | PASS |
| **B. Agent lifecycle** | Created/running/paused/resumed/stopped transitions; illegal transitions; only-running execution; prompt/timeout validation; bounded history; concurrent run turn assignment | `tests/test_agent_memory_providers.py::TestAgentLifecycle` | PASS |
| **C. Memory management** | Agent namespace isolation; global LRU; capacity; delete/clear/count; ordered snapshot; valid/legacy recovery; invalid restore leaves old state intact; concurrent writes | `tests/test_agent_memory_providers.py::TestMemoryManager` | PASS |
| **D. Tool governance & authorization** | Strict grant/revoke; caller denial before handler; unknown tool; malformed/missing/wrong-type/extra args; bool-vs-int; schema validation/copy; bounded audit; concurrent grant/revoke | `tests/test_security_tools.py::TestToolGovernance` | PASS |
| **E. Multi-agent execution** | Registry; point-to-point inbox routing; unknown/invalid IDs; broadcast capacity and atomicity; inbox bounds/clear; delegation success/failure; concurrent sends | `tests/test_multi_agent.py` | PASS |
| **F. API behavior** | Health; auth missing/wrong/right; task submit/get/cancel; invalid/unknown task mapping; fixed API principal; tool errors mapped without handler details | `tests/test_api_config.py::TestAgentAPI` | PASS (in-process facade only) |
| **G. Persistence & recovery** | Missing file; atomic save/load; owner-only mode; injected replace failure preserves old state and cleans temp; malformed JSON/UTF-8/non-object; strict JSON; concurrent saves; memory snapshot round-trip | `tests/test_persistence.py` | PASS for explicit memory snapshots/local filesystem; task/agent state recovery not implemented |
| **H. Provider abstraction** | Deterministic fake response, fallback echo, scripted provider failure, fake timeout, provider input validation | `tests/test_agent_memory_providers.py::TestMockProvider`, `tests/test_orchestration.py` | PASS for mocks |
| **I. Security boundaries** | Control and length rejection; constant-time key compare API; key length; secret redaction; tool input bounds; no client caller spoof; no network imports in package | `tests/test_security_tools.py`, `tests/test_api_config.py`; source grep | PASS for listed checks; residuals documented |
| **J. Concurrency & reliability** | 80 simultaneous task submissions; concurrent agent runs; 800 memory writes; 150 message deliveries; permission churn; running/pending cancellation; timeout/thread bound; atomic file writes | Orchestration, agent-memory, tool, multi-agent and persistence tests above | PASS for deterministic local stress |
| **K. Configuration & error handling** | Safe defaults; invalid config types/bounds/NaN/infinity; env parsing/unknown keys; typed validation/not-found/auth/provider/timeout/persistence behavior; API status codes; package export contract | `tests/test_api_config.py`, `tests/test_orchestration.py`, `tests/test_public_api.py`, module-level tests | PASS |

## Required path coverage

| Path | Result | Test evidence |
|---|---|---|
| Successful task/provider/tool/agent run | PASS | orchestration, provider, tool, lifecycle tests |
| Task/provider/tool failures | PASS | failure-isolation, scripted provider error, tool handler 500 tests |
| Timeout | PASS | task timeout, fake transport timeout, wait timeout; timeout has distinct `TIMED_OUT` status |
| Cancellation | PASS with limitation | pending/running cancellation and late-result discard tests |
| Retry and exhaustion | PASS | retry-then-succeed and retry-exhausted tests |
| Recovery | PASS | memory snapshot restore and file-store readback tests |
| Invalid input | PASS | invalid identifiers, prompt, env/config, tool schemas/args, corrupt data |
| Authorization boundary | PASS in-process | tool grant/revoke and API auth/principal tests |
| Concurrency/races | PASS for tested local cases | concurrent submissions, memory writes, agent turns, inbox messages, grant/revoke |
| Real provider request | **NOT RUN / BLOCKED** | No real provider adapter or credentials are available; no real API connectivity is claimed |

## CI matrix

Workflow: `.github/workflows/ci.yml` (`Offline validation`). It installs the editable package and runs compile checks, the offline unittest suite, and a small benchmark smoke test on Ubuntu with Python **3.11** and **3.12**. The workflow is configured to run on branch pushes and pull requests to `main`. Remote CI results are recorded in the final delivery summary after push.

## Unresolved issues and explicit exclusions

- No real provider credentials or client; provider integration is **NOT RUN / BLOCKED**.
- No network API server is present; HTTP status behavior is tested through an in-process method facade only.
- No database, cross-process writer, container/production deployment, external service, or destructive test was run.
- No fuzzing/property-based suite or test coverage percentage was produced; no external testing dependency was installed.
- The suite verifies bounded timeouts/cancellation state, but cannot prove termination of arbitrary Python functions. A timed-out/cancelled callable may keep running; the implementation caps detached call threads at worker count.
- No production threat model, fuzz campaign, dependency CVE scan, performance SLO, real provider integration, or multi-tenant network authorization test was performed.
- API keys map to one shared principal and auth defaults off for local use; the in-process API and multi-agent registry are not remote identity-isolated services.
