"""Migration v4 tests: session expiry columns and the memories table."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.memory.permissions import MemoryActor
from agent_core.models import MemoryScope, MemoryStatus, SessionStatus, TaskStatus
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import MIGRATIONS, apply_migrations, current_schema_version

_NOW = "2026-01-01T00:00:00Z"
_MEMORY_COLUMNS = {
    "id",
    "agent_id",
    "session_id",
    "scope",
    "kind",
    "key",
    "key_namespace",
    "content",
    "data",
    "tags",
    "importance",
    "confidence",
    "source",
    "status",
    "version",
    "supersedes_id",
    "created_at",
    "updated_at",
    "expires_at",
}


def _database_at_v3(path: Path) -> None:
    """Create a database at schema v3 with one agent, session and queued task."""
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
            if migration.version >= 4:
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


def _memory_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "mem_1",
        "agent_id": "agt_legacy",
        "session_id": None,
        "scope": "agent",
        "kind": "fact",
        "key": None,
        "key_namespace": "agent:",
        "content": "content",
        "data": "{}",
        "tags": "[]",
        "importance": 0.5,
        "confidence": 1.0,
        "source": "test",
        "status": "active",
        "version": 1,
        "supersedes_id": None,
        "created_at": _NOW,
        "updated_at": _NOW,
        "expires_at": None,
    }
    row.update(overrides)
    return row


def _insert_memory(db: SqliteDatabase, **overrides: Any) -> None:
    row = _memory_row(**overrides)
    columns = ", ".join(row)
    db.execute(
        f"INSERT INTO memories ({columns}) VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )


class TestMigrationV4:
    def test_upgrade_adds_session_columns_and_memory_table(self, tmp_path: Path) -> None:
        path = tmp_path / "v3.db"
        _database_at_v3(path)
        db = SqliteDatabase(path)
        try:
            assert current_schema_version(db) == 3
            assert apply_migrations(db) == MIGRATIONS[-1].version
            session_columns = {row["name"] for row in db.query_all("PRAGMA table_info(sessions)")}
            assert {"expires_at", "last_activity_at"} <= session_columns
            row = db.query_one("SELECT * FROM sessions WHERE id = 'ses_legacy'")
            assert row is not None
            assert row["expires_at"] is None and row["last_activity_at"] is None

            memory_columns = {row["name"] for row in db.query_all("PRAGMA table_info(memories)")}
            assert memory_columns == _MEMORY_COLUMNS
            indexes = {
                row["name"]
                for row in db.query_all(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='memories'"
                )
            }
            assert {"idx_memories_agent", "idx_memories_session", "idx_memories_key"} <= indexes
        finally:
            db.close()

    def test_upgrade_is_idempotent(self, tmp_path: Path) -> None:
        path = tmp_path / "v3.db"
        _database_at_v3(path)
        db = SqliteDatabase(path)
        try:
            apply_migrations(db)
            assert apply_migrations(db) == MIGRATIONS[-1].version
            assert [
                int(row["version"]) for row in db.query_all("SELECT version FROM schema_migrations")
            ] == [migration.version for migration in MIGRATIONS]
        finally:
            db.close()

    def test_fresh_database_is_at_the_latest_version(self, tmp_path: Path) -> None:
        db = SqliteDatabase(tmp_path / "fresh.db")
        try:
            assert apply_migrations(db) == MIGRATIONS[-1].version
        finally:
            db.close()

    def test_only_one_active_record_per_key(self, tmp_path: Path) -> None:
        path = tmp_path / "v3.db"
        _database_at_v3(path)
        db = SqliteDatabase(path)
        try:
            apply_migrations(db)
            _insert_memory(db, id="mem_1", key="k")
            with pytest.raises(sqlite3.IntegrityError):
                _insert_memory(db, id="mem_2", key="k")
            # history and unkeyed records never collide
            _insert_memory(db, id="mem_3", key="k", status="superseded")
            _insert_memory(db, id="mem_4", key=None)
            _insert_memory(db, id="mem_5", key=None)
            # another key namespace (session scope) is independent
            _insert_memory(
                db, id="mem_6", key="k", scope="session", key_namespace="session:ses_legacy"
            )
            assert db.query_one("SELECT COUNT(*) AS n FROM memories")["n"] == 5
        finally:
            db.close()

    def test_owners_must_exist(self, tmp_path: Path) -> None:
        path = tmp_path / "v3.db"
        _database_at_v3(path)
        db = SqliteDatabase(path)
        try:
            apply_migrations(db)
            with pytest.raises(sqlite3.IntegrityError):
                _insert_memory(db, id="mem_orphan", agent_id="agt_missing")
            with pytest.raises(sqlite3.IntegrityError):
                _insert_memory(db, id="mem_orphan", session_id="ses_missing")
        finally:
            db.close()


class TestUpgradedDatabase:
    def test_legacy_rows_keep_working_and_memory_persists(self, tmp_path: Path) -> None:
        path = tmp_path / "v3.db"
        _database_at_v3(path)
        settings = Settings(db_path=str(path), api_token="t", log_level="ERROR")
        container = build_container(settings, env={})
        try:
            session = container.sessions.get("ses_legacy")
            assert session.status is SessionStatus.ACTIVE
            assert session.expires_at is None and session.last_activity_at is None
            assert session.is_expired(now=container.clock.now()) is False
            assert container.tasks.get("tsk_legacy").status is TaskStatus.QUEUED

            agent = container.agents.register(RegisterAgentRequest(name="post-upgrade"))
            expiring = container.sessions.create(agent_id=agent.id, ttl_seconds=3600)
            assert expiring.expires_at is not None
            actor = MemoryActor.agent(agent.id, session_id=expiring.id)
            record = container.memories.remember(
                agent_id=agent.id,
                content="survives a restart",
                actor=actor,
                key="k",
                scope="session",
                session_id=expiring.id,
            ).record
            assert record.scope is MemoryScope.SESSION
            assert container.memories.count(agent.id) == 1
        finally:
            container.close()

        reopened = build_container(settings, env={})
        try:
            loaded = reopened.memories.get(
                record.id, actor=MemoryActor.agent(agent.id, session_id=expiring.id)
            )
            assert loaded.content == "survives a restart"
            assert loaded.status is MemoryStatus.ACTIVE
            assert loaded.session_id == expiring.id
            assert reopened.sessions.get(expiring.id).expires_at == expiring.expires_at
        finally:
            reopened.close()
