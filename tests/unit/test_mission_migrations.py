"""Schema tests for migrations 14 (recovery events) and 15 (mission requests)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agent_core.persistence import migrations
from agent_core.persistence.database import SqliteDatabase


@pytest.fixture
def db(tmp_path: Path) -> SqliteDatabase:
    database = SqliteDatabase(tmp_path / "m.db")
    migrations.apply_migrations(database)
    return database


def _columns(db: SqliteDatabase, table: str) -> set[str]:
    return {row["name"] for row in db.query_all(f"PRAGMA table_info({table})")}


def test_migration_14_creates_coordination_recovery_events(db: SqliteDatabase) -> None:
    assert {"mission_id", "action", "detail_json"} <= _columns(db, "coordination_recovery_events")


def test_migration_15_creates_request_tables(db: SqliteDatabase) -> None:
    assert {
        "request_id",
        "mission_id",
        "step_id",
        "kind",
        "state",
        "correlation_id",
        "request_hash",
        "expires_at",
        "version",
    } <= _columns(db, "mission_requests")
    assert {"request_id", "seq", "from_state", "to_state", "actor"} <= _columns(
        db, "mission_request_events"
    )
    assert {"mission_id", "step_id", "definition_json"} <= _columns(db, "mission_steps")


def test_history_rows_cannot_be_updated_or_deleted(db: SqliteDatabase) -> None:
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO coordination_missions (mission_id, trace_id, status, version, state_json, "
            "created_at, updated_at) VALUES ('m1', 't', 'active', 1, '{}', 'x', 'x')"
        )
        conn.execute(
            "INSERT INTO mission_requests (request_id, mission_id, step_id, kind, state, agent_id, "
            "correlation_id, request_hash, payload_json, expires_at, version, created_at, "
            "updated_at) VALUES ('r1', 'm1', 's', 'clarification', 'open', 'a', 'c1', 'h', '{}', "
            "'x', 1, 'x', 'x')"
        )
        conn.execute(
            "INSERT INTO mission_request_events (event_id, request_id, seq, from_state, to_state, "
            "actor, detail_json, created_at) VALUES ('e1', 'r1', 1, NULL, 'open', 'a', '{}', 'x')"
        )
    with pytest.raises(sqlite3.IntegrityError, match="append-only"), db.transaction() as conn:
        conn.execute("UPDATE mission_request_events SET actor = 'forged' WHERE event_id = 'e1'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"), db.transaction() as conn:
        conn.execute("DELETE FROM mission_request_events WHERE event_id = 'e1'")
