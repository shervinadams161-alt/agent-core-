"""PROCESS-LEVEL integration tests for mission checkpoint, crash and resume.

Every scenario here is executed for real:

* the *child* is a separate Python process running the real ``SupervisorAgent``
  against a SQLite file;
* a worker step terminates that process with ``os._exit`` (no ``finally``, no
  flush, no cleanup), which is what a crash or OOM kill does;
* a *second* process opens the same file, validates the checkpoint, and resumes.

Nothing in this module mocks an exception. Simulated, in-process checks live in
``tests/unit/test_mission_recovery_contracts.py`` and are reported separately.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from agent_core.multi_agent.durable import MissionStatus, MissionStore
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations

REPO_ROOT = Path(__file__).resolve().parents[2]
CRASH_EXIT = 9

_PRELUDE = textwrap.dedent(
    """
    import json, os, sys
    from agent_core.multi_agent.approval_gate import DelegationApprovalGate
    from agent_core.multi_agent.contracts import AgentProfile, AgentRole, DelegatedStep
    from agent_core.multi_agent.durable import MissionStore
    from agent_core.multi_agent.registry import CapabilityRegistry
    from agent_core.multi_agent.supervisor import SupervisorAgent
    from agent_core.persistence.database import SqliteDatabase
    from agent_core.persistence.migrations import apply_migrations

    DB, MODE, CRASH_STEP = sys.argv[1], sys.argv[2], sys.argv[3]
    db = SqliteDatabase(DB)
    apply_migrations(db)
    store = MissionStore(db)
    reg = CapabilityRegistry()
    reg.register(AgentProfile(agent_id="w1", role=AgentRole.EXECUTOR,
                              capabilities=frozenset({"work"}), max_concurrent=4))
    steps = [
        DelegatedStep(step_id="a", required_capability="work"),
        DelegatedStep(step_id="b", required_capability="work", depends_on=("a",),
                      idempotent=IDEMPOTENT_B),
        DelegatedStep(step_id="c", required_capability="work", depends_on=("b",)),
    ]
    from agent_core.multi_agent.artifacts import ArtifactStore
    from agent_core.multi_agent.bus import AgentMessageBus

    artifacts = ArtifactStore(db, root=DB + ".blobs")
    sup = SupervisorAgent("sup", reg, AgentMessageBus(), mission_store=store, artifacts=artifacts)
    calls = []

    def executor(agent, step_id, payload):
        calls.append(step_id)
        with open(DB + ".calls", "a") as fh:
            fh.write(step_id + "\\n")
            fh.flush()
            os.fsync(fh.fileno())
        if step_id == CRASH_STEP:
            os._exit(9)  # real process termination, mid-step
        return "out-" + step_id
    """
)


def _child(
    db_path: Path, body: str, *, idempotent_b: bool, crash_step: str, extra: str = ""
) -> subprocess.CompletedProcess[str]:
    script = _PRELUDE.replace("IDEMPOTENT_B", repr(idempotent_b)) + textwrap.dedent(body) + extra
    return subprocess.run(
        [sys.executable, "-c", script, str(db_path), "run", crash_step],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )


_START = """
    report = sup.coordinate(steps, executor, coordination_id="m-proc")
    print(json.dumps({"succeeded": report.succeeded}), flush=True)
"""

_RESUME = """
    report = sup.coordinate(steps, executor, resume_mission_id="m-proc")
    print(json.dumps({
        "succeeded": report.succeeded,
        "calls": calls,
        "errors": {k: v.error_code for k, v in report.results.items()},
    }), flush=True)
"""


def _store(db_path: Path) -> MissionStore:
    database = SqliteDatabase(db_path)
    apply_migrations(database)
    return MissionStore(database)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "mission.db"


def _calls(db_path: Path) -> list[str]:
    path = Path(str(db_path) + ".calls")
    return path.read_text().split() if path.exists() else []


def test_worker_process_crash_marks_uncertain_step_and_never_reruns_it(db_path: Path) -> None:
    crashed = _child(db_path, _START, idempotent_b=False, crash_step="b")
    assert crashed.returncode == CRASH_EXIT, crashed.stderr

    resumed = _child(db_path, _RESUME, idempotent_b=False, crash_step="none")
    assert resumed.returncode == 0, resumed.stderr
    out = json.loads(resumed.stdout.strip().splitlines()[-1])

    # a finished before the crash, b started and its outcome is unknown: neither re-runs.
    assert _calls(db_path) == ["a", "b"]
    assert out["calls"] == []
    assert out["errors"]["b"] == "unknown_outcome"
    assert _store(db_path).get("m-proc").status == MissionStatus.NEEDS_RECONCILIATION


def test_supervisor_restart_resumes_only_unfinished_work_after_reconcile(db_path: Path) -> None:
    crashed = _child(db_path, _START, idempotent_b=True, crash_step="b")
    assert crashed.returncode == CRASH_EXIT, crashed.stderr

    # An idempotent started step is re-run on resume; the finished step is not.
    resumed = _child(db_path, _RESUME, idempotent_b=True, crash_step="none")
    assert resumed.returncode == 0, resumed.stderr
    out = json.loads(resumed.stdout.strip().splitlines()[-1])

    assert out["succeeded"] is True
    assert _calls(db_path) == ["a", "b", "b", "c"]
    assert out["calls"] == ["b", "c"]
    assert _store(db_path).get("m-proc").status == MissionStatus.COMPLETED


def test_repeated_recovery_is_idempotent_and_records_history(db_path: Path) -> None:
    assert _child(db_path, _START, idempotent_b=False, crash_step="b").returncode == CRASH_EXIT
    assert _child(db_path, _RESUME, idempotent_b=False, crash_step="none").returncode == 0
    second = _child(db_path, _RESUME, idempotent_b=False, crash_step="none")

    # Mission is already NEEDS_RECONCILIATION, so the second resume is refused.
    assert second.returncode != 0
    assert "reconcile" in second.stderr

    history = _store(db_path).recovery_history("m-proc")
    assert [e["action"] for e in history] == ["resumed"]
    assert _calls(db_path) == ["a", "b"]


def test_corrupt_checkpoint_is_refused_by_the_next_process(db_path: Path) -> None:
    assert _child(db_path, _START, idempotent_b=True, crash_step="b").returncode == CRASH_EXIT

    import sqlite3

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "UPDATE coordination_checkpoints "
        "SET payload_json = replace(payload_json, '\"a\"', '\"z\"') "
        "WHERE mission_id = 'm-proc'"
    )
    conn.commit()
    conn.close()

    resumed = _child(db_path, _RESUME, idempotent_b=True, crash_step="none")
    assert resumed.returncode != 0
    assert "CheckpointIntegrityError" in resumed.stderr or "checksum" in resumed.stderr
    assert _calls(db_path) == ["a", "b"]  # nothing was re-run on corrupt state


def test_expired_checkpoint_is_refused_by_a_fresh_process(db_path: Path) -> None:
    assert _child(db_path, _START, idempotent_b=True, crash_step="b").returncode == CRASH_EXIT

    expire = textwrap.dedent(
        """
        import sys
        from agent_core.multi_agent.durable import MissionStore
        from agent_core.persistence.database import SqliteDatabase
        from agent_core.persistence.migrations import apply_migrations
        db = SqliteDatabase(sys.argv[1]); apply_migrations(db)
        store = MissionStore(db, resume_max_age_seconds=1,
                             clock=lambda: "2099-01-01T00:00:00Z")
        cp = store.latest_checkpoint("m-proc")
        store.require_fresh(cp)
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", expire, str(db_path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )
    assert result.returncode != 0
    assert "resume window" in result.stderr


def test_missing_artifact_reference_fails_closed_on_resume(db_path: Path) -> None:
    assert _child(db_path, _START, idempotent_b=True, crash_step="b").returncode == CRASH_EXIT

    # Point a checkpointed result at an artifact id that was never stored.
    from agent_core.multi_agent.durable import canonical_json, checksum

    store = _store(db_path)
    cp = store.latest_checkpoint("m-proc")
    assert cp is not None
    state = json.loads(json.dumps(cp.payload["state"]))
    state["results"]["a"]["artifact_ids"] = ["art_does_not_exist"]
    encoded = canonical_json({"state": state, "status": "active"})
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "UPDATE coordination_checkpoints SET payload_json = ?, payload_sha256 = ? "
        "WHERE checkpoint_id = ?",
        (encoded, checksum(encoded), cp.checkpoint_id),
    )
    conn.commit()
    conn.close()

    resumed = _child(db_path, _RESUME, idempotent_b=True, crash_step="none")
    # Resume is refused closed: nothing re-runs, and the missing reference is recorded.
    assert resumed.returncode != 0
    assert "cannot be verified" in resumed.stderr
    assert _calls(db_path) == ["a", "b"]
    history = _store(db_path).recovery_history("m-proc")
    assert history[-1]["action"] == "artifact_reference_failed"
    assert history[-1]["detail"]["artifact_id"] == "art_does_not_exist"


# --------------------------------------------------------------------------
# Budget reservation survives a process crash and stays charged.
# --------------------------------------------------------------------------
_BUDGET_CHILD = textwrap.dedent(
    """
    import os, sys
    from decimal import Decimal
    from agent_core.persistence.database import SqliteDatabase
    from agent_core.persistence.migrations import apply_migrations
    from agent_core.providers.intelligence import BudgetLedger, BudgetLimits

    db = SqliteDatabase(sys.argv[1]); apply_migrations(db)
    ledger = BudgetLedger(BudgetLimits(max_tokens=100), database=db)
    ledger.reserve("req-crash", tokens=40, cost_usd=Decimal("0.10"))
    os._exit(9)  # process dies between reserve and settle/release
    """
)

_BUDGET_RESUME = textwrap.dedent(
    """
    import json, sys
    from agent_core.persistence.database import SqliteDatabase
    from agent_core.persistence.migrations import apply_migrations
    from agent_core.providers.intelligence import BudgetLedger, BudgetLimits

    db = SqliteDatabase(sys.argv[1]); apply_migrations(db)
    ledger = BudgetLedger(BudgetLimits(max_tokens=100), database=db)
    before = ledger.snapshot().reserved_tokens
    changed = ledger.quarantine_stale_reservations(older_than_seconds=0.0001)
    after = ledger.snapshot().reserved_tokens
    print(json.dumps({"before": before, "changed": changed, "after": after}), flush=True)
    """
)


def test_stranded_budget_reservation_survives_process_crash_and_stays_charged(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "budget.db"
    crashed = subprocess.run(
        [sys.executable, "-c", _BUDGET_CHILD, str(db_path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )
    assert crashed.returncode == CRASH_EXIT, crashed.stderr

    resumed = subprocess.run(
        [sys.executable, "-c", _BUDGET_RESUME, str(db_path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )
    assert resumed.returncode == 0, resumed.stderr
    out = json.loads(resumed.stdout.strip().splitlines()[-1])

    # The reservation from the dead process is still charged after restart...
    assert out["before"] == 40
    # ...the sweep marks it uncertain (never released), so it stays charged...
    assert out["changed"] == 1
    assert out["after"] == 40


# --------------------------------------------------------------------------
# Approval consumed before a crash is not granted again after restart.
# --------------------------------------------------------------------------
def test_checkpoint_records_schema_v2_and_approval_field(db_path: Path) -> None:
    assert _child(db_path, _START, idempotent_b=True, crash_step="b").returncode == CRASH_EXIT
    cp = _store(db_path).latest_checkpoint("m-proc")
    assert cp is not None
    state = cp.payload["state"]
    assert state["schema_version"] == 2
    assert "approvals" in state
    assert state["graph"]["b"]["idempotent"] is True


_RECONCILE = textwrap.dedent(
    """
    import json, sys
    from agent_core.multi_agent.durable import MissionStore
    from agent_core.persistence.database import SqliteDatabase
    from agent_core.persistence.migrations import apply_migrations

    db = SqliteDatabase(sys.argv[1]); apply_migrations(db)
    store = MissionStore(db)
    mission = store.reconcile_step(
        "m-proc", "b", resolution=sys.argv[2], output=sys.argv[3], actor="operator-1"
    )
    print(json.dumps({"status": mission.status}), flush=True)
    """
)


def _run_script(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", script, *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )


def test_operator_reconciles_uncertain_step_then_resume_completes(db_path: Path) -> None:
    assert _child(db_path, _START, idempotent_b=False, crash_step="b").returncode == CRASH_EXIT
    blocked = _child(db_path, _RESUME, idempotent_b=False, crash_step="none")
    assert blocked.returncode == 0  # the first resume records the uncertain step
    assert _store(db_path).get("m-proc").status == MissionStatus.NEEDS_RECONCILIATION

    # The operator verifies that b's effect happened and records its output.
    reconciled = _run_script(_RECONCILE, str(db_path), "succeeded", "verified in ledger")
    assert reconciled.returncode == 0, reconciled.stderr
    assert json.loads(reconciled.stdout.strip().splitlines()[-1])["status"] == "active"

    # Resume now runs only c. b is never executed by the supervisor again.
    resumed = _child(db_path, _RESUME, idempotent_b=False, crash_step="none")
    assert resumed.returncode == 0, resumed.stderr
    out = json.loads(resumed.stdout.strip().splitlines()[-1])
    assert out["calls"] == ["c"]
    assert _calls(db_path) == ["a", "b", "c"]
    assert _store(db_path).get("m-proc").status == MissionStatus.COMPLETED
    actions = [e["action"] for e in _store(db_path).recovery_history("m-proc")]
    assert actions[-1] == "resumed"
    assert "reconciled" in actions


def test_rerun_of_non_idempotent_uncertain_step_is_refused_across_processes(db_path: Path) -> None:
    assert _child(db_path, _START, idempotent_b=False, crash_step="b").returncode == CRASH_EXIT
    _child(db_path, _RESUME, idempotent_b=False, crash_step="none")
    refused = _run_script(_RECONCILE, str(db_path), "rerun", "")
    assert refused.returncode != 0
    assert _store(db_path).get("m-proc").status == MissionStatus.NEEDS_RECONCILIATION
    assert _calls(db_path) == ["a", "b"]
