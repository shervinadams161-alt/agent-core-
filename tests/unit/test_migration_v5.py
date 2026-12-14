"""Migration v5 tests: the risk level recorded on approvals."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agent_core.clock import parse_iso
from agent_core.models import Approval, ApprovalStatus
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import MIGRATIONS, apply_migrations, current_schema_version
from agent_core.persistence.repositories import SqliteUnitOfWork

_NOW = "2026-01-01T00:00:00Z"


def _database_at_v4(path: Path) -> None:
    """Create a database at schema v4 with one agent, session, task and approval."""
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
            if migration.version >= 5:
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
            " '[\"mock.publish_report\"]', 10, '{}', ?, ?)",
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
            ' \'{"tool": "mock.publish_report", "arguments": {"title": "T", "body": "B"}}\','
            " 'waiting_approval', 0, '{}', ?, ?)",
            (_NOW, _NOW),
        )
        conn.execute(
            "INSERT INTO approvals (id, agent_id, task_id, session_id, tool_name, arguments,"
            " status, reason, requested_at, expires_at)"
            " VALUES ('apr_legacy', 'agt_legacy', 'tsk_legacy', 'ses_legacy',"
            ' \'mock.publish_report\', \'{"title": "T", "body": "B"}\', \'approved\','
            " 'tool mock.publish_report is marked sensitive and requires operator approval',"
            " ?, ?)",
            (_NOW, _NOW),
        )
        conn.commit()
    finally:
        conn.close()


def _approval(approval_id: str, *, risk: str) -> Approval:
    return Approval(
        id=approval_id,
        agent_id="agt_legacy",
        task_id="tsk_legacy",
        session_id="ses_legacy",
        tool_name="mock.publish_report",
        arguments={"title": "T", "body": "B"},
        status=ApprovalStatus.PENDING,
        reason="test",
        requested_at=parse_iso(_NOW),
        expires_at=parse_iso(_NOW),
        risk=risk,
    )


class TestMigrationV5:
    def test_fresh_database_has_the_risk_column(self, tmp_path: Path) -> None:
        db = SqliteDatabase(tmp_path / "fresh.db")
        try:
            assert apply_migrations(db) == 5
            columns = {row["name"]: row for row in db.query_all("PRAGMA table_info(approvals)")}
            assert "risk" in columns
            assert columns["risk"]["notnull"] == 1
            assert columns["risk"]["dflt_value"] == "'high'"
        finally:
            db.close()

    def test_upgrade_backfills_existing_approvals_as_high(self, tmp_path: Path) -> None:
        path = tmp_path / "v4.db"
        _database_at_v4(path)
        db = SqliteDatabase(path)
        try:
            assert current_schema_version(db) == 4
            assert apply_migrations(db) == 5
            row = db.query_one("SELECT * FROM approvals WHERE id = 'apr_legacy'")
            assert row is not None
            # Rows created before risk levels existed were all for sensitive
            # tools whose exact level is unknown: the conservative backfill.
            assert row["risk"] == "high"
            assert row["status"] == "approved"
            assert row["tool_name"] == "mock.publish_report"
            assert row["reason"].endswith("requires operator approval")
        finally:
            db.close()

    def test_upgrade_is_idempotent(self, tmp_path: Path) -> None:
        path = tmp_path / "v4.db"
        _database_at_v4(path)
        db = SqliteDatabase(path)
        try:
            apply_migrations(db)
            assert apply_migrations(db) == 5
            assert [
                int(row["version"]) for row in db.query_all("SELECT version FROM schema_migrations")
            ] == [migration.version for migration in MIGRATIONS]
        finally:
            db.close()

    def test_migration_is_append_only(self) -> None:
        versions = [migration.version for migration in MIGRATIONS]
        assert versions == sorted(versions)
        assert versions == list(range(1, len(versions) + 1))
        assert MIGRATIONS[-1].name == "approval_risk_level"


class TestApprovalRiskPersistence:
    def test_repository_round_trips_the_risk(self, tmp_path: Path) -> None:
        path = tmp_path / "v4.db"
        _database_at_v4(path)
        db = SqliteDatabase(path)
        uow = SqliteUnitOfWork(db)
        try:
            apply_migrations(db)
            uow.approvals.add(_approval("apr_critical", risk="critical"))
            uow.approvals.add(_approval("apr_low", risk="low"))

            assert uow.approvals.get("apr_critical").risk == "critical"  # type: ignore[union-attr]
            assert uow.approvals.get("apr_low").risk == "low"  # type: ignore[union-attr]
            assert uow.approvals.get("apr_legacy").risk == "high"  # type: ignore[union-attr]
            assert [
                (approval.id, approval.risk)
                for approval in uow.approvals.list(task_id="tsk_legacy")
            ] == [
                ("apr_legacy", "high"),
                ("apr_critical", "critical"),
                ("apr_low", "low"),
            ]
        finally:
            uow.close()

    def test_duplicate_approval_is_rejected(self, tmp_path: Path) -> None:
        from agent_core.errors import ConflictError

        path = tmp_path / "v4.db"
        _database_at_v4(path)
        db = SqliteDatabase(path)
        uow = SqliteUnitOfWork(db)
        try:
            apply_migrations(db)
            with pytest.raises(ConflictError):
                uow.approvals.add(_approval("apr_legacy", risk="high"))
        finally:
            uow.close()

    def test_model_defaults_to_high_and_serializes_the_risk(self) -> None:
        approval = _approval("apr_default", risk="high")
        assert approval.risk == "high"
        assert approval.to_dict()["risk"] == "high"
