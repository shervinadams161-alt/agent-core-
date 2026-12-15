"""SQLite workflow-store ownership and pagination tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_core.errors import PermissionDeniedError
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations
from agent_core.workflow.engine import SqliteWorkflowStore, WorkflowStatus


def test_owner_filter_paginates_after_filtering_in_sqlite(tmp_path: Path) -> None:
    db = SqliteDatabase(tmp_path / "workflows.db")
    apply_migrations(db)
    store = SqliteWorkflowStore(db)
    try:
        for index in range(20):
            workflow_id = f"workflow-{index:02d}"
            owner = "owner-a" if index % 2 == 0 else "owner-b"
            store.save(
                workflow_id=workflow_id,
                version="1.0.0",
                status=WorkflowStatus.SUCCEEDED,
                outputs={},
                records={},
                agent_id=owner,
            )
            db.execute(
                "UPDATE workflows SET updated_at = ? WHERE id = ?",
                (f"2026-01-01T00:00:{index:02d}.000000+00:00", workflow_id),
            )

        page = store.list_workflows(agent_id="owner-a", limit=3, offset=6)
        assert [row["workflow_id"] for row in page] == [
            "workflow-06",
            "workflow-04",
            "workflow-02",
        ]
        assert {row["agent_id"] for row in page} == {"owner-a"}

        store.save(
            workflow_id="workflow-owned",
            version="1.0.0",
            status=WorkflowStatus.SUCCEEDED,
            outputs={},
            records={},
            agent_id="owner-a",
        )
        store.save(
            workflow_id="workflow-owned",
            version="1.0.0",
            status=WorkflowStatus.SUCCEEDED,
            outputs={"preserved": True},
            records={},
        )
        persisted = store.load("workflow-owned")
        assert persisted is not None
        assert persisted["agent_id"] == "owner-a"
        with pytest.raises(PermissionDeniedError, match="ownership cannot be changed"):
            store.save(
                workflow_id="workflow-owned",
                version="1.0.0",
                status=WorkflowStatus.SUCCEEDED,
                outputs={},
                records={},
                agent_id="owner-b",
            )
        persisted = store.load("workflow-owned")
        assert persisted is not None
        assert persisted["agent_id"] == "owner-a"
    finally:
        db.close()
