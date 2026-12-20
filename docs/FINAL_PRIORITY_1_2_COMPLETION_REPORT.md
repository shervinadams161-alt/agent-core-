# Priority 1 & 2 Integration Report

**Repository:** `shervinadams161-alt/agent-core-`  
**Main baseline:** `0467ea318c493819a016f52af8788a07d4b50cc6` (confirmed from `origin/main`)  
**Current branch:** `arena/b206179e-agent-core` (Arena-bound open-PR branch)  
**Integrated PR head:** `1b7739bb2bca252dfc7dd0b32f8d5a209374de81`  
**Post-merge main:** `f362de3ef4c4014a1c6381341d355f94ef9ec960` (merge commit for PR #14).
**Archive:** `agent-core-priority2-core.zip`, Drive file `1o60Dgw6NszLjJI5MKoHIpvKcdHt2zQtv`, extracted source HEAD `a030bd5aab9f4e28b41c851cf67a55d58248058d` on `feat/priority-2-orchestration-core`.

## Archive verification

Downloaded through the Google Drive connector. Observed size: **5,327,222 bytes**. SHA-256: **`3360f53916190d1360aa5ad539d0effc692ed6c636533d0f5793af588be799e9`**. `python3 -m zipfile -t` returned `Done testing`. Extracted outside the repository at `/tmp/p2-archive-audit` for inspection; the extracted archive identified the stated branch and commit.

## Reconciliation

- The latest fetched `main` remains `0467ea318c493819a016f52af8788a07d4b50cc6`.
- PR #14 (`Port persistent token revocation and schema upgrades`) was open on branch `arena/b206179e-agent-core`, head `ead53c47751b231edabec21b5ff56d6bd66e80bf`, and targeted `main`. Its published change is the persistent revocation slice and migrations v24/v25. Its seven recorded CI checks passed on that published head only.
- The archive and PR #14 both use migration v24 `reasoning_sessions` and v25 `revoked_tokens`. The integrated tree keeps a single sequential history 1–25 and a single SQLite revocation store using SHA-256 token/JTI digests; no plaintext token is persisted. The remote PR #14 history was merged into this branch for reconciliation, preserving its published changes rather than discarding or closing it.
- PR #13 reliability fixes remain in baseline main. No change was made directly to `main`.
- The nested `agent-core-hardened-v2.zip` was removed; repository tests contain no references to that filename.
- The integration includes durable reasoning sessions, lifecycle/service/model adapter/tool feedback/completion, fail-closed approval verification, budget attribution, reasoning API routes, mission-reasoning coordinator, node interface/routes, observability export and deployment templates, and docs/tests. The OpenAPI and exact-authorization route test suites are included.
- Tool execution/idempotency remains a replay safeguard under at-least-once execution; it is not an exactly-once transport guarantee.

## Commits on the current integration branch

- `7ba78f2` — persistence migrations and persistent token revocation tests/store
- `7b88b14` — durable reasoning lifecycle, service, approval-gated execution, and tests
- `4f7ed57` — Priority 2 node transport and telemetry export
- `c3b2324` — API/auth/OpenAPI/bootstrap wiring
- `e0e3146` — integration docs and removal of nested legacy archive
- `152754b` — merge of the published PR #14 branch history for reconciliation
- `da8f688` — formatting correction after merge conflict resolution

The branch was Arena-bound; no new branch was created. PR #14 was merged via GitHub after all checks passed; no direct commit was pushed to `main`.

## Local validation

- `pytest -q`: **exit 0** after integration; full configured suite passed. Collection reported 2,902 tests, with optional marked tests skipped.
- `python3 scripts/run_pytest_compat.py`: **`TEST_SUMMARY: PASSED=2885 FAILED=0 SKIPPED=1`**.
- `ruff format --check .`: **320 files already formatted** after fixing one merge-resolution formatting issue.
- `ruff check .`: **All checks passed!**
- `mypy agent_core`: **Success: no issues found in 174 source files**.
- `git diff --check`: passed.
- Targeted authorization, OpenAPI, migration v21/v23-to-latest tests passed. The full test suite also passed after reconciliation.

One early post-merge Ruff check identified `tests/unit/test_openapi.py` needing formatting; it was formatted in `da8f688`, then all Ruff and Mypy checks passed. A prior full-suite run had a transient concurrent DAG timing failure and a documentation-link failure; targeted reruns and the final full run passed. No tests were deleted or skipped to obtain a pass; optional skips are existing suite markers.

## PR and merge status

PR #14 URL: https://github.com/shervinadams161-alt/agent-core-/pull/14

PR #14 was updated to reflect the integration, pushed at head `1b7739bb2bca252dfc7dd0b32f8d5a209374de81`, and merged to `main` at `f362de3ef4c4014a1c6381341d355f94ef9ec960` on 2026-12-20. Current-head CI run `50615662538` passed all seven checks: dependency surface/secrets, format/lint, integration Python 3.11, Mypy, unit tests Python 3.11 and 3.12, and vertical-slice E2E. The local full suite also passed. The post-merge `origin/main` fetch verified the merge commit as its HEAD. No direct commit was pushed to `main`; merge used `gh pr merge 14 --merge`.

The Arena session fixed the working branch to `arena/b206179e-agent-core`, so a separate branch was not created. PR #14 was the existing PR updated to represent the integrated scope.

## Limitations / follow-up

No live provider, production database, multi-host network deployment, OTel collector, or Grafana service was started or verified. Production readiness and cross-host behavior therefore remain unverified. Update the PR description with the reconciliation and exact baseline; push only this branch; wait for current-head CI; then merge only if all required checks/protections pass. Verify resulting `main` SHA after merge.
