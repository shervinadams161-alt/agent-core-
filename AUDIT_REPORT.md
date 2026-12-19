# Architecture Audit, Integration & Reliability Hardening Report

**Date:** 2026-12-19  
**Source Archive:** `agent-core--main.zip` (`shervinadams161-alt/agent-core-`)  
**Git Environment:** No `.git` metadata, remote, or GitHub credentials were present in the archive/environment. A local git repository was initialized on `main` (`1be8b59`), prior audit consolidation landed on `audit/architecture-consolidation` (`1c77187`), and this follow-up hardening round is committed on branch `fix/reliability-hardening-integration`. No GitHub PR was opened.

## 1. Discovered Issues & Root Causes

### Prior Audit Consolidation (`audit/architecture-consolidation`, `1c77187`)
1. **Duplicate `EventType.TASK_CREATED` emission (`agent_core/reasoning/bridge.py`)** — `ReasoningOrchestrationBridge.materialize_task()` emitted `TASK_CREATED` after `TaskService.create()` had already emitted it atomically inside the DB transaction.
2. **Post-hoc timeout & static retry counter (`agent_core/reasoning/bridge.py`)** — `ThreadPoolPlanOrchestrator.submit()` checked elapsed time only after `fn()` returned and never updated `TaskHandle.attempts`.
3. **Snapshot-before-delete & silent swallowing (`agent_core/memory/hybrid.py`)** — `MemoryConsolidator.consolidate()` appended rollback snapshots before `self._service.delete()` succeeded and swallowed exceptions silently.
4. **Silent cancellation failure (`agent_core/planning/service.py`)** — `PlanningService.cancel()` used `except Exception: pass` when cancelling linked tasks.
5. **HTTP error stream leak (`agent_core/providers/http.py`)** — `_ErrorStream.__exit__()` returned `None` instead of calling `self.close()`.

### Follow-Up Reliability Hardening (`fix/reliability-hardening-integration`)
6. **Overlapping retries after timeout (`agent_core/reasoning/bridge.py`)** — After a daemon thread timed out, the retry loop could immediately start a second concurrent execution of the same callable while the first was still alive.
7. **Ambiguous in-flight state & unvalidated timeout values (`agent_core/reasoning/bridge.py`)** — `TaskHandle` could not distinguish a stopped task from one still running after timeout/cancellation, late results from timed-out/cancelled threads were not guarded by an `aborted` flag, and negative timeouts silently bypassed deadline enforcement.
8. **`handle_box` initialization race (`agent_core/reasoning/bridge.py`)** — `_pool.submit(_run)` could begin executing before `handle_box.append(handle)` ran, skipping thread registration (`in_flight` falsely reporting `False`), attempt tracking, and `timed_out_while_running`. Caught by `test_bridge_timeout_while_active_reports_in_flight_and_discards_late_result` and eliminated with a `handle_ready` `threading.Event` gate.
9. **Lossy rollback on failure & unlocked audit state (`agent_core/memory/hybrid.py`)** — `MemoryConsolidator.rollback_last()` popped `_audit_log` *before* confirming restoration succeeded, losing snapshots on error, risking duplicates on partial retry, and lacking thread-safety locks or deep copies in `audit_history()`.
10. **Mutable dict aliasing in approval binding (`agent_core/multi_agent/approval_binding.py`)** — When `arguments` was `None`, `binding["arguments"]` and `binding["payload"]` referenced the same dict object; fixed with `_plain(payload)`.

## 2. Exact Files Changed (This Hardening Round)
- `agent_core/reasoning/bridge.py`
- `agent_core/memory/hybrid.py`
- `agent_core/multi_agent/approval_binding.py`
- `tests/unit/test_reliability_hardening.py` (new)
- `AUDIT_REPORT.md` (updated)

## 3. Verification Evidence

Environment tools available: `python3` (3.11.2), `git`.  
Tools **not installed** in this offline sandbox: `pytest`, `ruff`, `mypy`.

| Run | Command | Result |
| --- | --- | --- |
| Baseline (`main`, `1be8b59`) | `python3 scripts/run_pytest_compat.py` | `PASSED=2752 FAILED=0 SKIPPED=1` |
| Audit consolidation (`1c77187`) | `python3 scripts/run_pytest_compat.py` | `PASSED=2757 FAILED=0 SKIPPED=1` |
| Reliability hardening (`fix/reliability-hardening-integration`) | `python3 scripts/run_pytest_compat.py` | `PASSED=2766 FAILED=0 SKIPPED=1` |

*Skipped test*: 1 optional live-provider test (no credentials/network in offline sandbox).

## 4. Remaining Limitations & Honest Scope
- **Process isolation trade-off**: Python cannot forcibly terminate an arbitrary running thread; `ThreadPoolPlanOrchestrator` uses cooperative cancellation + `in_flight`/`state_detail` reporting + non-overlapping retries rather than subprocess isolation to preserve offline determinism and low overhead.
- **Process-local state (v23 preserved)**: `TokenAuthority` revocation (`_revoked_jtis`) and `ToolRegistry` enable/disable state remain in-memory to keep schema compatibility at v23.
- **Live providers & multi-host transport**: Anthropic/Gemini live API calls and multi-host distributed transport remain unverified in this offline environment.
- **Production deployment**: No OS-level tool sandbox, DB encryption, external telemetry collector, or HA/backup automation is included.
- **Benign cycle**: `agents <-> tasks` remains.
