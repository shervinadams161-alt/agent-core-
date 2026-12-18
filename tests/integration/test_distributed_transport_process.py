"""Multi-process tests: independent worker processes share one durable transport database.

Each worker is a separate OS process with its own SQLite connection. The guarantees under
test are enforced by the database (BEGIN IMMEDIATE transactions), not by in-process locks.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from agent_core.distributed import SqlTransport, generate_node_token
from agent_core.persistence import migrations
from agent_core.persistence.database import SqliteDatabase

ROOT = Path(__file__).resolve().parents[2]
QUEUE = "missions"
TOTAL = 12
GLOBAL_LIMIT = 2

WORKER = r"""
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
from agent_core.distributed import SqlTransport, StaleLeaseError
from agent_core.persistence.database import SqliteDatabase

db_path, node, token, mode, total, queue, global_limit = sys.argv[2:9]
total, global_limit = int(total), int(global_limit)
db = SqliteDatabase(db_path)
t = SqlTransport(db, lease_seconds=1.5, max_attempts=5,
                 backoff_base_seconds=0.05, backoff_cap_seconds=0.2)
max_seen, stale, completed, crashed_once = 0, 0, 0, False
deadline = time.time() + 90
while time.time() < deadline:
    counts = t.counts(queue)
    if counts.get("done", 0) + counts.get("dead", 0) >= total:
        break
    leases = t.lease(queue, node, token=token, limit=1, global_limit=global_limit)
    observed = db.query_one(
        "SELECT COUNT(*) AS n FROM transport_messages WHERE state = 'leased'"
    )["n"]
    max_seen = max(max_seen, int(observed))
    if not leases:
        time.sleep(0.02)
        continue
    lease = leases[0]
    if mode == "crash" and not crashed_once:
        os._exit(3)  # die while holding the lease: no ack, no nack
    time.sleep(0.05)

    def apply(lease=lease):
        db.execute(
            "INSERT INTO test_results (message_id, node) VALUES (?, ?)",
            (lease.message_id, node),
        )

    try:
        t.complete(lease.message_id, node, token=token, fence=lease.fence, apply=apply)
        completed += 1
    except StaleLeaseError:
        stale += 1
print(json.dumps({"node": node, "max_seen": max_seen, "stale": stale, "completed": completed}))
"""


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def _setup(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    path = tmp_path / "shared.db"
    db = SqliteDatabase(path)
    migrations.apply_migrations(db)
    db.execute("CREATE TABLE test_results (message_id TEXT PRIMARY KEY, node TEXT NOT NULL)")
    transport = SqlTransport(db)
    tokens: dict[str, str] = {}
    for node in ("node-1", "node-2", "node-3", "node-crash"):
        tokens[node] = generate_node_token()
        transport.register_node(node, token=tokens[node], capacity=1)
    for i in range(TOTAL):
        transport.enqueue(QUEUE, {"step": i}, message_id=f"m-{i:02d}")
    db.close()
    return path, tokens


def test_workers_in_separate_processes_complete_each_message_once(tmp_path):
    path, tokens = _setup(tmp_path)

    crash = subprocess.run(
        [
            sys.executable,
            "-c",
            WORKER,
            str(ROOT),
            str(path),
            "node-crash",
            tokens["node-crash"],
            "crash",
            str(TOTAL),
            QUEUE,
            str(GLOBAL_LIMIT),
        ],
        env=_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert crash.returncode == 3, crash.stderr  # it died holding a lease

    workers = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                WORKER,
                str(ROOT),
                str(path),
                node,
                tokens[node],
                "work",
                str(TOTAL),
                QUEUE,
                str(GLOBAL_LIMIT),
            ],
            env=_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for node in ("node-1", "node-2", "node-3")
    ]
    reports = []
    for proc in workers:
        out, err = proc.communicate(timeout=150)
        assert proc.returncode == 0, err
        reports.append(json.loads(out.strip().splitlines()[-1]))

    # The shared global limit held in every process's view of the database.
    assert max(report["max_seen"] for report in reports) <= GLOBAL_LIMIT
    # Every message completed exactly once: one result row per message, no duplicates.
    db = SqliteDatabase(path)
    rows = db.query_all("SELECT message_id FROM test_results")
    assert sorted(row["message_id"] for row in rows) == [f"m-{i:02d}" for i in range(TOTAL)]
    assert sum(report["completed"] for report in reports) == TOTAL
    # The crashed attempt was recovered by lease expiry and retried.
    transport = SqlTransport(db)
    counts = transport.counts(QUEUE)
    assert counts == {"done": TOTAL}
    attempts = [row["attempts"] for row in db.query_all("SELECT attempts FROM transport_messages")]
    assert max(attempts) == 2
    assert sum(attempts) == TOTAL + 1
    db.close()
