"""Migration v3 tests: a pre-Phase-3 database upgrades in place and keeps working."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.models import TaskPriority, TaskStatus
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import MIGRATIONS, apply_migrations, current_schema_version

_NOW = "2026-01-01T00:00:00Z"


def _legacy_database(path: Path) -> None:
    """Create a database at schema v2 with one queued task (no Phase 3 columns)."""
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            """
            CREATE TABLE schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            )
            """
        )
        for migration in MIGRATIONS:
            if migration.version >= 3:
                continue
            for statement in migration.sql:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
                (migration.version, migration.name),
            )
        conn.execute(
            "INSERT INTO agents (id, name, description, version, status, capabilities,"
            " allowed_tools, max_tool_calls_per_task, metadata, created_at, updated_at)"
            " VALUES ('agt_legacy', 'legacy', '', '0.1.0', 'ready', '[]',"
            " '[\"echo\"]', 10, '{}', ?, ?)",
            (_NOW, _NOW),
        )
        conn.execute(
            "INSERT INTO sessions (id, agent_id, status, title, metadata, created_at, updated_at)"
            " VALUES ('ses_legacy', 'agt_legacy', 'active', 'legacy', '{}', ?, ?)",
            (_NOW, _NOW),
        )
        conn.execute(
            "INSERT INTO tasks (id, agent_id, session_id, title, input, status, tool_calls,"
            " metadata, created_at, updated_at)"
            " VALUES ('tsk_legacy', 'agt_legacy', 'ses_legacy', 'legacy',"
            ' \'{"tool": "echo", "arguments": {"message": "hi"}}\', \'queued\', 0, \'{}\', ?, ?)',
            (_NOW, _NOW),
        )
        conn.commit()
    finally:
        conn.close()


class TestMigrationV3:
    def test_upgrade_backfills_defaults_and_adds_tables(self, tmp_path: Path) -> None:
        path = tmp_path / "legacy.db"
        _legacy_database(path)
        db = SqliteDatabase(path)
        try:
            assert current_schema_version(db) == 2
            assert apply_migrations(db) == MIGRATIONS[-1].version
            row = db.query_one("SELECT * FROM tasks WHERE id = 'tsk_legacy'")
            assert row is not None
            assert row["priority"] == "normal"
            assert row["depends_on"] == "[]"
            assert row["timeout_seconds"] is None
            assert row["max_attempts"] == 1
            assert row["attempt"] == 0
            assert row["next_attempt_at"] is None
            assert row["not_before"] is None
            tables = {
                r["name"] for r in db.query_all("SELECT name FROM sqlite_master WHERE type='table'")
            }
            assert {"task_attempts", "task_steps"} <= tables
        finally:
            db.close()

    def test_upgrade_is_idempotent(self, tmp_path: Path) -> None:
        path = tmp_path / "legacy.db"
        _legacy_database(path)
        db = SqliteDatabase(path)
        try:
            apply_migrations(db)
            assert apply_migrations(db) == MIGRATIONS[-1].version
            assert [
                int(r["version"]) for r in db.query_all("SELECT version FROM schema_migrations")
            ] == [m.version for m in MIGRATIONS]
        finally:
            db.close()

    def test_legacy_task_still_executes_after_upgrade(self, tmp_path: Path) -> None:
        path = tmp_path / "legacy.db"
        _legacy_database(path)
        container = build_container(
            Settings(db_path=str(path), api_token="t", log_level="ERROR"), env={}
        )
        try:
            task = container.tasks.get("tsk_legacy")
            assert task.status is TaskStatus.QUEUED
            assert task.priority is TaskPriority.NORMAL
            assert task.max_attempts == 1
            report = container.runtime.execute(task.id)
            assert report.task.status is TaskStatus.SUCCEEDED
            assert report.task.result == {"steps_executed": 1, "outputs": [{"message": "hi"}]}
            # checkpoints are created for the upgraded row
            assert [s.status.value for s in container.steps.list(task.id)] == ["succeeded"]
            assert [(a.attempt, a.status) for a in container.tasks.attempts(task.id)] == [
                (1, "succeeded")
            ]
        finally:
            container.close()
