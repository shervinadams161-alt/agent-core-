"""Regression tests for architecture audit consolidation fixes."""

from __future__ import annotations

import io
import threading
import time
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.events.contracts import EventType
from agent_core.memory.hybrid import MemoryConsolidator
from agent_core.memory.permissions import MemoryActor
from agent_core.models import MemoryScope
from agent_core.providers.http import _ErrorStream
from agent_core.reasoning.bridge import (
    OrchestratorConfig,
    ReasoningOrchestrationBridge,
    TaskStatus,
    ThreadPoolPlanOrchestrator,
)
from agent_core.reasoning.models import Goal, Plan, TaskSpec


def test_thread_pool_orchestrator_enforces_active_timeout() -> None:
    release = threading.Event()
    orchestrator = ThreadPoolPlanOrchestrator(
        OrchestratorConfig(max_workers=2, default_timeout=0.05)
    )
    try:
        started = time.monotonic()
        handle = orchestrator.submit(
            lambda: (release.wait(timeout=2.0) or "late"),
            name="slow-step",
            timeout=0.05,
        )
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and handle.status == TaskStatus.RUNNING:
            time.sleep(0.01)
        elapsed = time.monotonic() - started
        assert handle.status == TaskStatus.TIMED_OUT
        assert elapsed < 0.8
        assert handle.attempts == 1
    finally:
        release.set()
        orchestrator.close()


def test_thread_pool_orchestrator_tracks_retry_attempts() -> None:
    calls = 0

    def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise ValueError("transient")
        return "ok"

    orchestrator = ThreadPoolPlanOrchestrator(
        OrchestratorConfig(max_workers=1, default_timeout=1.0)
    )
    try:
        handle = orchestrator.submit(flaky, name="flaky", max_retries=2)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and handle.status == TaskStatus.RUNNING:
            time.sleep(0.01)
        assert handle.status == TaskStatus.SUCCEEDED
        assert handle.result == "ok"
        assert handle.attempts == 3
    finally:
        orchestrator.close()


def test_reasoning_bridge_materialize_does_not_duplicate_task_created_event(
    tmp_path: Path,
) -> None:
    container = build_container(Settings(db_path=str(tmp_path / "agent.db")))
    try:
        agent = container.agents.register(
            RegisterAgentRequest(name="bridge-agent", allowed_tools=("time.now",))
        )
        session = container.sessions.create(agent_id=agent.id)
        bridge = ReasoningOrchestrationBridge(
            container.tasks,
            events=container.events,
            tool_registry=container.registry,
            agent_service=container.agents,
        )
        goal = Goal(id="goal_1", description="Compute sum")
        plan = Plan(
            id="plan_1",
            goal_id=goal.id,
            strategy_id="default",
            tasks=(TaskSpec(id="step_1", action="time.now", description="get time"),),
            revision=1,
            batches=(("step_1",),),
            estimated_seconds=1.0,
        )
        task = bridge.materialize_task(
            agent_id=agent.id,
            session_id=session.id,
            goal=goal,
            plan=plan,
            arguments_by_step={"step_1": {}},
        )
        created_events = [
            ev
            for ev in container.events.list(aggregate_id=task.id)
            if ev.get("type") == EventType.TASK_CREATED
        ]
        assert len(created_events) == 1
    finally:
        container.close()


def test_memory_consolidator_skips_rollback_snapshot_when_delete_fails(tmp_path: Path) -> None:
    container = build_container(Settings(db_path=str(tmp_path / "mem.db")))
    try:
        agent = container.agents.register(RegisterAgentRequest(name="mem-agent", allowed_tools=()))
        actor = MemoryActor.operator()
        container.memories.remember(
            actor=actor,
            agent_id=agent.id,
            scope=MemoryScope.AGENT,
            kind="note",
            content="Quarterly revenue review findings match Q3 projections",
            importance=0.5,
        )
        container.memories.remember(
            actor=actor,
            agent_id=agent.id,
            scope=MemoryScope.AGENT,
            kind="note",
            content="Quarterly revenue review findings match Q3 projections",
            importance=0.4,
        )
        consolidator = MemoryConsolidator(container.memories, similarity_threshold=0.9)
        orig_delete = container.memories.delete
        container.memories.delete = MagicMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]
        try:
            report = consolidator.consolidate(actor=actor, agent_id=agent.id)
        finally:
            container.memories.delete = orig_delete  # type: ignore[method-assign]
        assert report.superseded_ids == ()
        assert consolidator.audit_history() == ()
    finally:
        container.close()


def test_error_stream_context_manager_closes_fp() -> None:
    fp = io.BytesIO(b'{"error":"bad"}')
    err = urllib.error.HTTPError(
        url="https://example.test",
        code=400,
        msg="Bad Request",
        hdrs=None,  # type: ignore[arg-type]
        fp=fp,
    )
    stream = _ErrorStream(err)
    with stream:
        assert stream.status() == 400
    assert fp.closed
