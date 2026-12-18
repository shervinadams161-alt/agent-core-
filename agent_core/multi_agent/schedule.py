"""Durable mission schedule primitives: wake, enqueue, timestamps.

One row per mission in ``mission_schedule`` says when the mission is next due. These helpers
are plain SQL run on a caller's connection, so a wake commits in the *same transaction* as the
state change that caused it. A state change and its wake therefore cannot be separated by a
crash: either both happen or neither does.

They live here, not in the scheduler, so that the request and mission stores can wake a mission
without importing the scheduler (which imports them).
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from typing import Any

from ..clock import format_iso
from .durable import _parse_stamp

#: Due time of a quarantined mission. Far enough away that nothing claims it; an event
#: (``wake``) re-arms it.
QUARANTINED_AT = "9999-12-31T23:59:59Z"


def shift(stamp: str, seconds: float) -> str:
    """``stamp`` moved forward by ``seconds``, in the canonical format."""
    return format_iso(_parse_stamp(stamp) + timedelta(seconds=seconds))


def wake(conn: sqlite3.Connection | Any, mission_id: str, now: str) -> None:
    """Make an *active* mission due now.

    Never moves a due time later, and never touches a terminal or unknown mission. Each wake
    bumps ``wake_seq``; a scheduler that was running the mission sees the bump and re-runs it
    when its run ends, so an event that arrives mid-run is not lost.
    """
    conn.execute(
        "INSERT INTO mission_schedule (mission_id, priority, due_at, attempts, poll_count, "
        "updated_at) SELECT mission_id, 0, ?, 0, 0, ? FROM coordination_missions "
        "WHERE mission_id = ? AND status = 'active' AND true "
        "ON CONFLICT(mission_id) DO UPDATE SET "
        "due_at = CASE WHEN excluded.due_at < mission_schedule.due_at "
        "THEN excluded.due_at ELSE mission_schedule.due_at END, "
        "wake_seq = mission_schedule.wake_seq + 1, poll_count = 0, attempts = 0, "
        "updated_at = excluded.updated_at",
        (now, now, mission_id),
    )


def enqueue(
    conn: sqlite3.Connection | Any,
    mission_id: str,
    *,
    now: str,
    priority: int,
    deadline_at: str | None,
) -> None:
    """Add a newly created mission to the schedule, due now."""
    conn.execute(
        "INSERT INTO mission_schedule (mission_id, priority, due_at, deadline_at, attempts, "
        "poll_count, updated_at) VALUES (?, ?, ?, ?, 0, 0, ?)",
        (mission_id, priority, now, deadline_at, now),
    )


__all__ = ["QUARANTINED_AT", "enqueue", "shift", "wake"]
