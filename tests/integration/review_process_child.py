"""Runs one review coordination against a real SQLite file, for restart tests.

``python -m tests.integration.review_process_child <db_path> crash`` runs the scenario and
terminates the process with ``os._exit`` at the first revision step of resolution round 1.
That is a real process death: no exception handlers, no ``finally`` blocks, no cleanup. The
parent process then resumes the same mission with :func:`run`.
"""

from __future__ import annotations

import sys
from pathlib import Path

from agent_core.multi_agent import AgentMessageBus, DelegatedStep, SupervisorAgent
from agent_core.multi_agent.decision import DecisionPolicy
from agent_core.multi_agent.durable import MissionStore
from agent_core.multi_agent.review import ReviewKind, ReviewPolicy
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations
from tests.integration.review_harness import (
    REVIEWER_CAP,
    ScriptedWorkers,
    build_registry,
    report,
)

MISSION_ID = "rev-process"
SRC_A = ["https://ex.test/a1", "https://ex.test/a2"]
SRC_B = ["https://ex.test/b1", "https://ex.test/b2"]
SRC_C = ["https://ex.test/c1", "https://ex.test/c2"]
SRC_D = ["https://ex.test/d1", "https://ex.test/d2"]
SRC_E = ["https://ex.test/e1", "https://ex.test/e2"]

DECISION = DecisionPolicy(min_specialists=2, min_voters=2, min_sources_per_key=2)
REVIEW = ReviewPolicy(
    kinds=(ReviewKind.FACTUAL,),
    reviewers_per_kind=2,
    quorum=2,
    reviewer_capability=REVIEWER_CAP,
    max_resolution_rounds=2,
)


def steps() -> list[DelegatedStep]:
    return [
        DelegatedStep(
            step_id="s1",
            required_capability="cap-a",
            payload={"tool": "report.emit"},
            idempotent=True,
        ),
        DelegatedStep(
            step_id="s2",
            required_capability="cap-b",
            payload={"tool": "report.emit"},
            idempotent=True,
        ),
    ]


def configure(workers: ScriptedWorkers, *, rv2_rejects: bool) -> None:
    """Consensus agrees on X. Reviewer rv-2 disputes it on ``market`` in the first review."""
    workers.specialists["sp-a"] = report("X", SRC_A)
    workers.specialists["sp-b"] = report("X", SRC_B)
    workers.revisions["sp-b"] = report("X", SRC_E)
    workers.reviewers["rv-1"] = {"stance": "approve", "sources": SRC_C}
    if rv2_rejects:
        workers.reviewers["rv-2"] = {
            "stance": "reject",
            "sources": SRC_D,
            "findings": [{"severity": "medium", "message": "weak sourcing", "key": "market"}],
        }
    else:
        workers.reviewers["rv-2"] = {"stance": "approve", "sources": SRC_D}


def run(db_path: str, workers: ScriptedWorkers, *, resume: bool):
    database = SqliteDatabase(db_path)
    apply_migrations(database)
    try:
        store = MissionStore(database)
        sup = SupervisorAgent(
            "sup",
            build_registry(
                {
                    "sp-a": {"cap-a"},
                    "sp-b": {"cap-b"},
                    "rv-1": {REVIEWER_CAP},
                    "rv-2": {REVIEWER_CAP},
                }
            ),
            AgentMessageBus(),
            mission_store=store,
        )
        if resume:
            return sup.coordinate(
                steps(),
                workers,
                resume_mission_id=MISSION_ID,
                decision_policy=DECISION,
                review_policy=REVIEW,
            )
        return sup.coordinate(
            steps(),
            workers,
            coordination_id=MISSION_ID,
            decision_policy=DECISION,
            review_policy=REVIEW,
        )
    finally:
        database.close()


def main(argv: list[str]) -> None:
    db_path, mode = argv[1], argv[2]
    if mode != "crash":
        raise SystemExit(f"unknown mode {mode!r}")
    if not Path(db_path).parent.exists():
        raise SystemExit("database directory must exist")
    workers = ScriptedWorkers()
    configure(workers, rv2_rejects=True)
    workers.crash_prefix = "revise-r1"  # die during round 1, after round 0's review is recorded
    run(db_path, workers, resume=False)
    # Not reached: the crash prefix terminates the process first.
    raise SystemExit(0)


if __name__ == "__main__":
    main(sys.argv)
