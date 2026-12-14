# Agent Core (Phase 4 validation baseline)

This repository started Phase 4 with only a 14-byte README: there was no agent implementation, package metadata, test suite, or CI configuration. The current branch now contains a small, stdlib-only baseline and offline regression suite so the requested orchestration, lifecycle, memory, tool, API, persistence, provider-boundary, security, concurrency, and configuration checks can execute deterministically. This is not a claim that real provider connectivity or a production network API has been validated.

## Run offline validation

```sh
python3 -m unittest discover -v
python3 -m compileall -q agent_core tests
python3 scripts/bench_phase4.py --repetitions 3 --tasks 500
```

The provider implementation supplied here is an abstract interface plus `MockProvider` / `FakeTransport`; it never makes network calls. API authentication is disabled by default for local/offline use. Enable `AgentConfig(require_api_key=True, api_key=...)` before any future network adapter exposes the facade. Tool permissions are strict by default.

See `docs/PHASE4_VALIDATION_REPORT.md`, `docs/PHASE4_SECURITY_REPORT.md`, `docs/PHASE4_PERFORMANCE_REPORT.md`, and `docs/PHASE4_TEST_MATRIX.md` for findings, evidence, limitations, and readiness assessment.
