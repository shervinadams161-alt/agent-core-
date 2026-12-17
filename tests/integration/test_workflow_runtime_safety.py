"""Regression coverage for workflow replay, cancellation, and task concurrency."""

from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.server import ApiServer, Request
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.errors import ValidationError
from agent_core.models import TaskStatus
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import MIGRATIONS, apply_migrations, current_schema_version
from agent_core.tools.base import Tool, ToolContext, ToolResult, ToolSpec
from agent_core.workflow.engine import WorkflowStatus, WorkflowStep
from agent_core.workflow.spec import WorkflowSpec as ValidatedWorkflowSpec


class _EffectTool(Tool):
    spec = ToolSpec(
        name="workflow_effect",
        description="A controlled side effect for workflow reliability tests",
        input_schema={"type": "object", "additionalProperties": True},
    )

    def __init__(self, *, gate: bool = False) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.calls = 0
        self._gate = gate
        self._lock = threading.Lock()

    def execute(self, arguments: dict[str, Any], context: ToolContext) -> ToolResult:
        self.started.set()
        if self._gate:
            self.release.wait(timeout=5)
        with self._lock:
            self.calls += 1
            call_number = self.calls
        self.finished.set()
        return ToolResult.success({"call": call_number, "arguments": arguments})


class _ParallelTool(Tool):
    spec = ToolSpec(
        name="workflow_parallel",
        description="Records concurrent canonical workflow calls",
        input_schema={"type": "object", "additionalProperties": True},
    )

    def __init__(self, *, block_label: str | None = None) -> None:
        self.started: dict[str, threading.Event] = {}
        self.release = threading.Event()
        self._block_label = block_label
        self._lock = threading.Lock()
        self._active = 0
        self.max_active = 0
        self.calls_started = 0
        self.all_started = threading.Event()

    def execute(self, arguments: dict[str, Any], context: ToolContext) -> ToolResult:
        label = str(arguments["label"])
        with self._lock:
            self._active += 1
            self.calls_started += 1
            self.max_active = max(self.max_active, self._active)
            started = self.started.setdefault(label, threading.Event())
            started.set()
            if self.calls_started >= 2:
                self.all_started.set()
        try:
            if label == self._block_label:
                self.release.wait(timeout=5)
            return ToolResult.success({"label": label})
        finally:
            with self._lock:
                self._active -= 1


def _container(tmp_path: Path, *, concurrency: int = 1, api: bool = False):
    return build_container(
        Settings(
            db_path=tmp_path / "workflow-runtime-safety.db",
            api_port=0,
            agent_max_concurrent_tasks=concurrency,
            api_token="operator-secret" if api else None,
            operator_key="operator-secret" if api else None,
            token_signing_secret="dedicated-signing-secret-for-workflow-tests",
        ),
        env={},
    )


def _agent_and_session(container: Any, *, name: str, tool_name: str):
    agent = container.agents.register(RegisterAgentRequest(name=name, allowed_tools=(tool_name,)))
    session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
    return agent, session


def test_timeout_replay_after_late_canonical_completion_does_not_repeat_effect(
    tmp_path: Path,
) -> None:
    tool = _EffectTool(gate=True)
    settings = Settings(db_path=tmp_path / "timeout-replay.db", agent_max_concurrent_tasks=1)
    first = build_container(settings, env={})
    first_closed = False
    first.registry.register(tool)
    agent, session = _agent_and_session(
        first, name="timeout-replay-agent", tool_name=tool.spec.name
    )
    runtime_finished = threading.Event()
    late_recorded = threading.Event()
    original_mark_late = first.workflow_store.mark_late_completion

    def mark_late(workflow_id: str, step_id: str, **kwargs: Any) -> None:
        original_mark_late(workflow_id, step_id, **kwargs)
        late_recorded.set()

    first.workflow_store.mark_late_completion = mark_late  # type: ignore[method-assign]
    real_runtime = first.runtime

    class _ObservedRuntime:
        def execute(self, task_id: str):
            try:
                return real_runtime.execute(task_id)
            finally:
                runtime_finished.set()

    steps = [
        {
            "id": "effect",
            "tool": tool.spec.name,
            "arguments": {"operation": "charge"},
            "timeout_s": 0.03,
        }
    ]
    try:
        timed_out = first.workflow_engine.run_with_tasks(
            workflow_id="workflow-timeout-replay",
            tool_steps=steps,
            task_service=first.tasks,
            runtime=_ObservedRuntime(),
            agent_id=agent.id,
            session_id=session.id,
        )
        assert timed_out.status is WorkflowStatus.TIMED_OUT
        assert timed_out.step_records["effect"].execution_uncertain is True
        assert tool.started.wait(timeout=2)
        tool.release.set()
        assert runtime_finished.wait(timeout=2)
        assert late_recorded.wait(timeout=2)
        first.close()
        first_closed = True

        # Reopen the same SQLite database to verify the canonical identity and
        # tool-idempotency state survive an application restart.
        second = build_container(settings, env={})
        second.registry.register(tool)
        try:
            replay = second.workflow_engine.run_with_tasks(
                workflow_id="workflow-timeout-replay",
                tool_steps=steps,
                task_service=second.tasks,
                runtime=second.runtime,
                agent_id=agent.id,
                session_id=session.id,
            )
            assert replay.status is WorkflowStatus.SUCCEEDED
            assert replay.outputs["effect"]["outputs"][0]["call"] == 1
            assert tool.calls == 1
            workflow_tasks = [
                task
                for task in second.tasks.list(agent_id=agent.id)
                if task.metadata.get("workflow_id") == "workflow-timeout-replay"
            ]
            assert len(workflow_tasks) == 1
            assert workflow_tasks[0].status is TaskStatus.SUCCEEDED
        finally:
            second.close()
    finally:
        tool.release.set()
        if not first_closed:
            first.close()


def test_ready_steps_are_scheduled_within_shared_agent_concurrency(tmp_path: Path) -> None:
    container = _container(tmp_path, concurrency=1)
    tool = _ParallelTool(block_label="first")
    container.registry.register(tool)
    agent, session = _agent_and_session(container, name="shared-agent", tool_name=tool.spec.name)
    result: dict[str, Any] = {}
    thread = threading.Thread(
        target=lambda: result.setdefault(
            "run",
            container.workflow_engine.run_with_tasks(
                workflow_id="workflow-shared-agent-fanout",
                tool_steps=[
                    {"id": "first", "tool": tool.spec.name, "arguments": {"label": "first"}},
                    {"id": "second", "tool": tool.spec.name, "arguments": {"label": "second"}},
                ],
                task_service=container.tasks,
                runtime=container.runtime,
                agent_id=agent.id,
                session_id=session.id,
            ),
        ),
        daemon=True,
    )
    try:
        thread.start()
        assert tool.started.setdefault("first", threading.Event()).wait(timeout=2)
        tool.release.set()
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert result["run"].status is WorkflowStatus.SUCCEEDED
        assert {"first", "second"} <= set(tool.started)
        assert tool.max_active == 1
        workflow_tasks = [
            task
            for task in container.tasks.list(agent_id=agent.id)
            if task.metadata.get("workflow_id") == "workflow-shared-agent-fanout"
        ]
        assert len(workflow_tasks) == 2
        assert all(task.status is TaskStatus.SUCCEEDED for task in workflow_tasks)
    finally:
        tool.release.set()
        if thread.is_alive():
            thread.join(timeout=3)
        container.close()


def test_parallel_workflows_for_separate_agents_keep_independent_capacity(tmp_path: Path) -> None:
    container = _container(tmp_path, concurrency=1)
    tool = _ParallelTool(block_label="block")
    container.registry.register(tool)
    agents_and_sessions = [
        _agent_and_session(container, name=f"separate-agent-{index}", tool_name=tool.spec.name)
        for index in (1, 2)
    ]

    def run_one(index: int):
        agent, session = agents_and_sessions[index]
        return container.workflow_engine.run_with_tasks(
            workflow_id=f"workflow-separate-agent-{index}",
            tool_steps=[
                {"id": "block", "tool": tool.spec.name, "arguments": {"label": "block"}},
            ],
            task_service=container.tasks,
            runtime=container.runtime,
            agent_id=agent.id,
            session_id=session.id,
        )

    tool._block_label = "block"
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run_one, index) for index in (0, 1)]
            assert tool.all_started.wait(timeout=2)
            # Both operations use different agent slots and must overlap.
            tool.release.set()
            results = [future.result(timeout=3) for future in futures]
        assert all(result.status is WorkflowStatus.SUCCEEDED for result in results)
    finally:
        tool.release.set()
        container.close()


def _issue_token(server: ApiServer, agent_id: str) -> str:
    response = server.handle(
        Request(
            method="POST",
            path="/v1/tokens",
            headers={
                "authorization": "Bearer operator-secret",
                "x-operator-key": "operator-secret",
            },
            body=json.dumps({"agent_id": agent_id, "scopes": ["workflow:run"]}).encode(),
        )
    )
    assert response.status == 201
    return response.body["token"]


def test_cancel_response_and_workflow_state_do_not_claim_active_tool_terminated(
    tmp_path: Path,
) -> None:
    container = _container(tmp_path, api=True)
    tool = _EffectTool(gate=True)
    container.registry.register(tool)
    agent, session = _agent_and_session(container, name="cancel-agent", tool_name=tool.spec.name)
    server = ApiServer(container)
    owner_token = _issue_token(server, agent.id)
    runtime_finished = threading.Event()
    late_recorded = threading.Event()
    original_mark_late = container.workflow_store.mark_late_completion

    def mark_late(workflow_id: str, step_id: str, **kwargs: Any) -> None:
        original_mark_late(workflow_id, step_id, **kwargs)
        late_recorded.set()

    container.workflow_store.mark_late_completion = mark_late  # type: ignore[method-assign]
    real_runtime = container.runtime

    class _ObservedRuntime:
        def execute(self, task_id: str):
            try:
                return real_runtime.execute(task_id)
            finally:
                runtime_finished.set()

    outcome: dict[str, Any] = {}
    workflow_id = "workflow-cancel-active-tool"
    thread = threading.Thread(
        target=lambda: outcome.setdefault(
            "run",
            container.workflow_engine.run_with_tasks(
                workflow_id=workflow_id,
                tool_steps=[{"id": "effect", "tool": tool.spec.name, "arguments": {}}],
                task_service=container.tasks,
                runtime=_ObservedRuntime(),
                agent_id=agent.id,
                session_id=session.id,
            ),
        ),
        daemon=True,
    )
    try:
        thread.start()
        assert tool.started.wait(timeout=2)
        accepted = server.handle(
            Request(
                method="POST",
                path=f"/v1/workflows/{workflow_id}/cancel",
                headers={"authorization": f"Bearer {owner_token}"},
            )
        )
        assert accepted.status == 202
        assert accepted.body["status"] == "cancellation_requested"
        thread.join(timeout=2)
        assert not thread.is_alive()
        result = outcome["run"]
        assert result.status is WorkflowStatus.CANCELLATION_REQUESTED
        record = result.step_records["effect"]
        assert record.cancellation_requested is True
        assert record.cancellation_confirmed is False
        assert record.execution_uncertain is True
        assert not tool.finished.is_set()
        canonical_task = next(
            task
            for task in container.tasks.list(agent_id=agent.id)
            if task.metadata.get("workflow_id") == workflow_id
        )
        assert canonical_task.status is TaskStatus.CANCELLED

        tool.release.set()
        assert runtime_finished.wait(timeout=2)
        assert late_recorded.wait(timeout=2)
        persisted = container.workflow_store.load(workflow_id)
        assert persisted is not None
        assert persisted["status"] is WorkflowStatus.CANCELLED
        assert persisted["records"]["effect"].cancellation_confirmed is True
    finally:
        tool.release.set()
        if thread.is_alive():
            container.workflow_engine.cancel(workflow_id)
            thread.join(timeout=3)
        server.close()
        container.close()


def test_workflow_step_id_cannot_collide_with_persisted_metadata() -> None:
    with pytest.raises(ValidationError, match="reserved"):
        ValidatedWorkflowSpec(
            workflow_id="workflow-reserved-step-id",
            steps=(WorkflowStep(step_id="__meta__", action=lambda _outputs: None),),
        )


def test_migration_failure_rolls_back_ddl_and_retry_succeeds(tmp_path: Path) -> None:
    db = SqliteDatabase(tmp_path / "migration-atomicity.db")
    try:
        db.execute(
            """CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            )"""
        )
        for migration in MIGRATIONS:
            if migration.version > 6:
                break
            with db.transaction() as conn:
                for statement in migration.sql:
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
                    (migration.version, migration.name),
                )

        db.execute("CREATE TABLE migration_collision (state TEXT)")
        db.execute("CREATE INDEX idx_provider_budget_state ON migration_collision(state)")
        with pytest.raises(sqlite3.OperationalError, match="already exists"):
            apply_migrations(db)

        assert current_schema_version(db) == 6
        table = db.query_one(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='provider_budget_ledger'"
        )
        assert table is None

        db.execute("DROP INDEX idx_provider_budget_state")
        db.execute("DROP TABLE migration_collision")
        assert apply_migrations(db) == MIGRATIONS[-1].version
    finally:
        db.close()
