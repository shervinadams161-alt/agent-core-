"""Restart recovery for independent review, with a real process that is killed mid-run.

The child process is terminated with ``os._exit`` during a revision round (no cleanup
runs). The parent then resumes the same mission from SQLite. A completed review is
replayed from the trail, so reviewers are not asked again.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from agent_core.multi_agent.durable import MissionStatus, MissionStore
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations
from tests.integration import review_process_child as child
from tests.integration.review_harness import ScriptedWorkers

ROOT = Path(__file__).resolve().parents[2]
CRASH_EXIT = 17


def test_process_killed_mid_resolution_resumes_without_repeating_the_review(tmp_path=None):
    directory = tempfile.mkdtemp()
    db_path = os.path.join(directory, "review-process.db")

    proc = subprocess.run(
        [sys.executable, "-m", "tests.integration.review_process_child", db_path, "crash"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    # The child really terminated (os._exit), mid-coordination.
    assert proc.returncode == CRASH_EXIT, proc.stderr

    database = SqliteDatabase(db_path)
    apply_migrations(database)
    store = MissionStore(database)
    mission = store.get(child.MISSION_ID)
    assert mission.status == MissionStatus.ACTIVE  # not terminal: resumable
    checkpoint = store.latest_checkpoint(child.MISSION_ID)
    assert checkpoint is not None
    trail = checkpoint.payload["state"]["resolution"]["trail"]
    # Round 0's review (rv-2 disputed) was committed before the crash; round 1 was not.
    assert [entry["type"] for entry in trail] == ["review"]
    assert trail[0]["round"] == 0
    database.close()

    # The parent process resumes with reviewers that now approve.
    workers = ScriptedWorkers()
    child.configure(workers, rv2_rejects=False)
    rep = child.run(db_path, workers, resume=True)

    # Round 0 was replayed from the trail: no reviewer was asked again for it.
    assert workers.called("review-r0") == []
    # Round 1 re-ran its revisions (not recorded before the crash) and reviewed again.
    assert sorted(c for c in workers.called("revise-r1")) == [
        ("sp-a", "revise-r1-s1"),
        ("sp-b", "revise-r1-s2"),
    ]
    assert len(workers.called("review-r1")) == 2
    assert rep.decision.accepted is True
    assert rep.decision.review["status"] == "approved"
    assert rep.decision.review["resolution_rounds"] == 1

    database = SqliteDatabase(db_path)
    apply_migrations(database)
    final = MissionStore(database).get(child.MISSION_ID)
    assert final.status == MissionStatus.COMPLETED
    database.close()
