"""Persistence tests: schema initialization, migrations, restart recovery."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.errors import ConflictError
from agent_core.models import AgentStatus, TaskStatus
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import (
    MIGRATIONS,
    apply_migrations,
    current_schema_version,
)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "persist.db"),
        api_token="t",
        log_level="ERROR",
    )


class TestMigrations:
    def test_migrations_apply_and_are_idempotent(self, tmp_path: Path) -> None:
        db = SqliteDatabase(tmp_path / "m.db")
        try:
            assert current_schema_version(db) == 0
            version = apply_migrations(db)
            assert version == max(m.version for m in MIGRATIONS)
            # second run applies nothing and returns the same version
            assert apply_migrations(db) == version
            rows = db.query_all("SELECT version FROM schema_migrations ORDER BY version")
            assert [int(r["version"]) for r in rows] == [m.version for m in MIGRATIONS]
        finally:
            db.close()

    def test_all_expected_tables_exist(self, tmp_path: Path) -> None:
        db = SqliteDatabase(tmp_path / "t.db")
        try:
            apply_migrations(db)
            tables = {
                r["name"] for r in db.query_all("SELECT name FROM sqlite_master WHERE type='table'")
            }
            assert {
                "agents",
                "sessions",
                "tasks",
                "task_transitions",
                "approvals",
                "tool_executions",
                "events",
                "schema_migrations",
            }.issubset(tables)
        finally:
            db.close()

    def test_foreign_keys_enforced(self, tmp_path: Path) -> None:
        db = SqliteDatabase(tmp_path / "fk.db")
        try:
            apply_migrations(db)
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    "INSERT INTO sessions (id, agent_id, status, title, metadata, created_at,"
                    " updated_at) VALUES ('ses_x', 'agt_missing', 'created', '', '{}',"
                    " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
                )
        finally:
            db.close()

    def test_wal_mode_enabled(self, tmp_path: Path) -> None:
        db = SqliteDatabase(tmp_path / "wal.db")
        try:
            row = db.query_one("PRAGMA journal_mode")
            assert row is not None
            assert str(row[0]).lower() == "wal"
        finally:
            db.close()


class TestRepositories:
    def test_agent_round_trip(self, tmp_path: Path) -> None:
        from agent_core.models import Agent

        db = SqliteDatabase(tmp_path / "r.db")
        try:
            apply_migrations(db)
            from agent_core.clock import utcnow
            from agent_core.persistence.repositories import SqliteAgentRepository

            repo = SqliteAgentRepository(db)
            now = utcnow()
            agent = Agent(
                id="agt_round",
                name="round-trip",
                description="desc",
                version="1.0.0",
                status=AgentStatus.READY,
                capabilities=("a", "b"),
                allowed_tools=frozenset({"echo"}),
                max_tool_calls_per_task=7,
                metadata={"k": "v"},
                created_at=now,
                updated_at=now,
            )
            repo.add(agent)
            fetched = repo.get("agt_round")
            assert fetched is not None
            assert fetched == agent
            assert repo.get_by_name("round-trip") == agent
            # duplicate add conflicts
            with pytest.raises(ConflictError):
                repo.add(agent)
        finally:
            db.close()


class TestRestartRecovery:
    def test_state_survives_restart(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path)
        first = build_container(settings)
        agent = first.agents.register(
            RegisterAgentRequest(
                name="durable-agent",
                capabilities=("echo",),
                allowed_tools=frozenset({"echo"}),
            )
        )
        session = first.sessions.create(agent_id=agent.id, title="durable session")
        session = first.sessions.activate(session.id)
        task = first.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="durable task",
            input={"tool": "echo", "arguments": {"message": "persisted"}},
        )
        first.tasks.enqueue(task.id)
        first.runtime.execute(task.id)
        history_before = first.tasks.history(task.id).to_dict()
        first.close()

        # Simulate application restart: build a brand-new container on the same DB file.
        second = build_container(settings)
        try:
            recovered_agent = second.agents.get(agent.id)
            assert recovered_agent.name == "durable-agent"
            assert recovered_agent.status is AgentStatus.READY
            assert recovered_agent.allowed_tools == frozenset({"echo"})

            recovered_session = second.sessions.get(session.id)
            assert recovered_session.title == "durable session"

            recovered_task = second.tasks.get(task.id)
            assert recovered_task.status is TaskStatus.SUCCEEDED
            assert recovered_task.result == {
                "steps_executed": 1,
                "outputs": [{"message": "persisted"}],
            }

            history_after = second.tasks.history(task.id).to_dict()
            assert history_after["transitions"] == history_before["transitions"]
            assert history_after["tool_executions"] == history_before["tool_executions"]

            events_after = second.events.list(aggregate_id=task.id)
            assert any(e["type"] == "tool.executed" for e in events_after)
            assert any(e["type"] == "task.created" for e in events_after)
        finally:
            second.close()

    def test_recovery_of_task_with_pending_approval_then_resume(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path)
        first = build_container(settings)
        agent = first.agents.register(
            RegisterAgentRequest(
                name="approval-agent",
                allowed_tools=frozenset({"mock.publish_report"}),
            )
        )
        session = first.sessions.create(agent_id=agent.id)
        session = first.sessions.activate(session.id)
        task = first.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="publish after restart",
            input={
                "tool": "mock.publish_report",
                "arguments": {"title": "T", "body": "B"},
            },
        )
        first.tasks.enqueue(task.id)
        report = first.runtime.execute(task.id)
        approval_id = report.pending_approval_id
        assert approval_id is not None
        first.close()

        second = build_container(settings)
        try:
            assert second.tasks.get(task.id).status is TaskStatus.WAITING_APPROVAL
            second.approvals.decide(approval_id, approve=True, actor="operator")
            resumed = second.runtime.resume_after_approval(task.id)
            assert resumed.task.status is TaskStatus.SUCCEEDED
            assert second.approvals.get(approval_id).status.value == "consumed"
        finally:
            second.close()

    def test_transitions_preserved_across_restart(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path)
        first = build_container(settings)
        agent = first.agents.register(RegisterAgentRequest(name="hist-agent"))
        session = first.sessions.create(agent_id=agent.id)
        task = first.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="history task",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        first.tasks.enqueue(task.id)
        first.tasks.cancel(task.id, reason="stop")
        first.close()

        second = build_container(settings)
        try:
            transitions = second.tasks.transitions(task.id)
            assert [t.to_status for t in transitions] == [
                TaskStatus.CREATED,
                TaskStatus.QUEUED,
                TaskStatus.CANCELLED,
            ]
            assert transitions[-1].reason == "stop"
            assert second.tasks.get(task.id).status is TaskStatus.CANCELLED
        finally:
            second.close()
