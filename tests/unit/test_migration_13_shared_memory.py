"""Migration 13 on a version-12 database with legacy shared-memory rows (offline)."""

from __future__ import annotations

import os
import sqlite3
import tempfile

import pytest

from agent_core.persistence import migrations
from agent_core.persistence.database import SqliteDatabase


def _legacy_db(monkeypatch) -> SqliteDatabase:
    """Database migrated only up to version 12, with a legacy namespace and entry."""
    database = SqliteDatabase(os.path.join(tempfile.mkdtemp(), "legacy.db"))
    full = list(migrations.MIGRATIONS)
    monkeypatch.setattr(migrations, "MIGRATIONS", [m for m in full if m.version <= 12])
    migrations.apply_migrations(database)
    monkeypatch.setattr(migrations, "MIGRATIONS", full)
    return database


def _insert_legacy(db: SqliteDatabase, *, duplicate_key: bool = False) -> None:
    with db.transaction() as tx:
        tx.execute(
            "INSERT INTO agents (id, name, description, version, status, capabilities, "
            "allowed_tools, max_tool_calls_per_task, metadata, created_at, updated_at) "
            "VALUES ('owner', 'owner', '', 1, 'active', '[]', '[]', 0, '{}', "
            "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        tx.execute(
            "INSERT INTO shared_memory_namespaces (namespace, owner_agent_id, created_at) "
            "VALUES ('legacy', 'owner', '2026-01-01T00:00:00Z')"
        )
        tx.execute(
            "INSERT INTO shared_memory_members (namespace, agent_id) VALUES ('legacy', 'owner')"
        )
        # Legacy hub writes were keyed per writing agent, so two writers could hold
        # the same key inside one namespace.
        writers = [("m-1", "owner")]
        if duplicate_key:
            tx.execute(
                "INSERT INTO agents (id, name, description, version, status, capabilities, "
                "allowed_tools, max_tool_calls_per_task, metadata, created_at, updated_at) "
                "VALUES ('writer2', 'writer2', '', 1, 'active', '[]', '[]', 0, '{}', "
                "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )
            writers.append(("m-2", "writer2"))
        for memory_id, agent_id in writers:
            tx.execute(
                "INSERT INTO memories (id, agent_id, scope, kind, key, key_namespace, content, "
                "data, tags, importance, confidence, source, status, version, created_at, "
                "updated_at) VALUES (?, ?, 'shared', 'fact', 'rate', 'shared', "
                "'legacy text', '{}', '[]', 0.5, 0.5, 'test', 'active', 1, "
                "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                (memory_id, agent_id),
            )
            tx.execute(
                "INSERT INTO shared_memory_entries (namespace, memory_id, written_by, trace_id, "
                "created_at) VALUES ('legacy', ?, ?, NULL, '2026-01-01T00:00:00Z')",
                (memory_id, agent_id),
            )


def test_upgrade_makes_owner_admin_and_backfills_keys(monkeypatch):
    db = _legacy_db(monkeypatch)
    _insert_legacy(db)
    # Latest main owns migration 21 (knowledge). Mission 2 appends binding and gate
    # context migrations as 22 and 23 so existing knowledge databases remain valid.
    assert migrations.apply_migrations(db) == 25
    role = db.query_one(
        "SELECT role FROM shared_memory_members WHERE namespace='legacy' AND agent_id='owner'"
    )
    assert role["role"] == "admin"
    entry = db.query_one("SELECT key, status FROM shared_memory_entries WHERE memory_id='m-1'")
    assert (entry["key"], entry["status"]) == ("rate", "active")


def test_upgrade_refuses_legacy_duplicate_keys_and_stays_at_12(monkeypatch):
    db = _legacy_db(monkeypatch)
    _insert_legacy(db, duplicate_key=True)
    with pytest.raises(sqlite3.IntegrityError):
        migrations.apply_migrations(db)
    version = db.query_one("SELECT MAX(version) AS v FROM schema_migrations")
    assert version["v"] == 12
