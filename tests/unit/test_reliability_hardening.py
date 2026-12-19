"""Comprehensive regression tests for reliability hardening fixes."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.memory.hybrid import MemoryConsolidator
from agent_core.memory.permissions import MemoryActor
from agent_core.models import MemoryScope
from agent_core.multi_agent.approval_binding import delegation_binding
from agent_core.reasoning.bridge import (
    OrchestratorConfig,
    TaskStatus,
    ThreadPoolPlanOrchestrator,
)


def test_bridge_timeout_while_active_reports_in_flight_and_discards_late_result() -> None:
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow() -> str:
        started.set()
        release.wait(timeout=2.0)
        finished.set()
        return "late-side-effect"

    orch = ThreadPoolPlanOrchestrator(OrchestratorConfig(max_workers=2, default_timeout=0.05))
    try:
        handle = orch.submit(slow, name="slow-op", timeout=0.05)
        assert started.wait(timeout=1.0)
        status = handle.wait(timeout=1.0)
        assert status == TaskStatus.TIMED_OUT
        assert handle.timed_out_while_running is True
        assert handle.in_flight is True
        assert handle.state_detail == "timed_out_running"
        assert handle.result is None
    finally:
        release.set()
        assert finished.wait(timeout=1.0)
        # Allow daemon thread to unwind
        time.sleep(0.05)
        assert handle.status == TaskStatus.TIMED_OUT
        assert handle.result is None
        assert handle.in_flight is False
        orch.close()


def test_bridge_cancellation_during_execution_reports_state_detail() -> None:
    started = threading.Event()
    release = threading.Event()

    def work() -> str:
        started.set()
        release.wait(timeout=2.0)
        return "should-be-discarded"

    orch = ThreadPoolPlanOrchestrator(OrchestratorConfig(max_workers=2, default_timeout=2.0))
    try:
        handle = orch.submit(work, name="cancellable", timeout=2.0)
        assert started.wait(timeout=1.0)
        handle.cancel()
        assert handle.cancel_requested is True
        assert handle.in_flight is True
        assert handle.state_detail == "cancellation_requested_running"
        release.set()
        status = handle.wait(timeout=1.0)
        assert status == TaskStatus.CANCELLED
        assert handle.result is None
    finally:
        release.set()
        orch.close()


def test_bridge_prevents_overlapping_retry_for_non_idempotent_timeout() -> None:
    active_count = 0
    max_concurrent = 0
    call_count = 0
    lock = threading.Lock()
    release = threading.Event()

    def slow_non_idempotent() -> str:
        nonlocal active_count, max_concurrent, call_count
        with lock:
            call_count += 1
            active_count += 1
            max_concurrent = max(max_concurrent, active_count)
        try:
            release.wait(timeout=2.0)
            return "done"
        finally:
            with lock:
                active_count -= 1

    orch = ThreadPoolPlanOrchestrator(OrchestratorConfig(max_workers=2, default_timeout=0.05))
    try:
        handle = orch.submit(
            slow_non_idempotent,
            name="non-idempotent",
            timeout=0.05,
            max_retries=2,
            idempotent=False,
        )
        assert handle.wait(timeout=1.0) == TaskStatus.TIMED_OUT
        assert handle.attempts == 1
        assert call_count == 1
        assert max_concurrent == 1
    finally:
        release.set()
        orch.close()


def test_bridge_allows_retry_when_idempotent_and_overlap_explicitly_enabled() -> None:
    calls = 0
    release_first = threading.Event()
    lock = threading.Lock()

    def maybe_slow() -> str:
        nonlocal calls
        with lock:
            calls += 1
            n = calls
        if n == 1:
            release_first.wait(timeout=2.0)
            return "first-late"
        return "second-ok"

    orch = ThreadPoolPlanOrchestrator(OrchestratorConfig(max_workers=2, default_timeout=0.05))
    try:
        handle = orch.submit(
            maybe_slow,
            name="idempotent-overlap",
            timeout=0.05,
            max_retries=1,
            idempotent=True,
            allow_overlapping_retries=True,
        )
        assert handle.wait(timeout=1.0) == TaskStatus.SUCCEEDED
        assert handle.result == "second-ok"
        assert handle.attempts == 2
        assert calls == 2
    finally:
        release_first.set()
        orch.close()


def test_bridge_timeout_validation_and_zero_unbounded() -> None:
    orch = ThreadPoolPlanOrchestrator(OrchestratorConfig(max_workers=1, default_timeout=0.5))
    try:
        with pytest.raises(ValueError):
            orch.submit(lambda: "x", timeout=-0.1)

        handle = orch.submit(lambda: "unbounded-ok", timeout=0)
        assert handle.wait(timeout=1.0) == TaskStatus.SUCCEEDED
        assert handle.result == "unbounded-ok"
    finally:
        orch.close()


def test_bridge_cancelled_before_start_never_runs_callable() -> None:
    ran = False
    cancel = threading.Event()
    cancel.set()

    def fn() -> str:
        nonlocal ran
        ran = True
        return "nope"

    orch = ThreadPoolPlanOrchestrator(OrchestratorConfig(max_workers=1, default_timeout=1.0))
    try:
        handle = orch.submit(fn, name="pre-cancelled", cancellation_event=cancel)
        assert handle.wait(timeout=1.0) == TaskStatus.CANCELLED
        assert ran is False
    finally:
        orch.close()


def test_memory_consolidator_rollback_preserves_entry_on_failure_and_partial_retry(
    tmp_path: Path,
) -> None:
    container = build_container(Settings(db_path=str(tmp_path / "rb.db")))
    try:
        agent = container.agents.register(RegisterAgentRequest(name="rb-agent", allowed_tools=()))
        actor = MemoryActor.operator()
        for i in range(3):
            container.memories.remember(
                actor=actor,
                agent_id=agent.id,
                scope=MemoryScope.AGENT,
                kind="note",
                content="Duplicate architecture audit finding for rollback verification",
                importance=0.6 - i * 0.1,
            )

        consolidator = MemoryConsolidator(container.memories, similarity_threshold=0.9)
        report = consolidator.consolidate(actor=actor, agent_id=agent.id)
        assert len(report.superseded_ids) == 2
        assert len(consolidator.audit_history()) == 1

        # External mutation of returned audit_history must not affect internal state
        hist = consolidator.audit_history()
        hist[0]["removed_snapshots"].clear()
        assert len(consolidator.audit_history()[0]["removed_snapshots"]) == 2

        # Simulate complete rollback failure: entry must remain intact
        orig_remember = container.memories.remember
        container.memories.remember = MagicMock(side_effect=RuntimeError("db down"))  # type: ignore[method-assign]
        try:
            restored = consolidator.rollback_last(actor=actor)
        finally:
            container.memories.remember = orig_remember  # type: ignore[method-assign]
        assert restored == 0
        assert len(consolidator.audit_history()) == 1
        assert len(consolidator.audit_history()[0]["removed_snapshots"]) == 2
        assert consolidator.last_rollback_report is not None
        assert consolidator.last_rollback_report["failed"] == 2

        # Simulate partial rollback failure: first succeeds, second fails
        calls = 0

        def partial_remember(**kwargs):  # type: ignore[no-untyped-def]
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("transient second failure")
            return orig_remember(**kwargs)

        container.memories.remember = partial_remember  # type: ignore[method-assign]
        try:
            restored_partial = consolidator.rollback_last(actor=actor)
        finally:
            container.memories.remember = orig_remember  # type: ignore[method-assign]
        assert restored_partial == 1
        assert len(consolidator.audit_history()) == 1
        assert len(consolidator.audit_history()[0]["removed_snapshots"]) == 1
        assert consolidator.last_rollback_report["remaining"] == 1

        # Retry rollback: restores ONLY the single remaining snapshot and pops entry
        restored_final = consolidator.rollback_last(actor=actor)
        assert restored_final == 1
        assert consolidator.audit_history() == ()
        assert consolidator.last_rollback_report["failed"] == 0
    finally:
        container.close()


def test_memory_consolidator_concurrent_audit_reads_safe(tmp_path: Path) -> None:
    container = build_container(Settings(db_path=str(tmp_path / "conc.db")))
    try:
        agent = container.agents.register(RegisterAgentRequest(name="conc-agent", allowed_tools=()))
        actor = MemoryActor.operator()
        for i in range(2):
            container.memories.remember(
                actor=actor,
                agent_id=agent.id,
                scope=MemoryScope.AGENT,
                kind="note",
                content="Concurrent audit check duplicate payload entry",
                importance=0.5 - i * 0.05,
            )
        consolidator = MemoryConsolidator(container.memories, similarity_threshold=0.9)
        errors: list[Exception] = []

        def reader() -> None:
            for _ in range(25):
                try:
                    _ = consolidator.audit_history()
                except Exception as exc:
                    errors.append(exc)

        t1 = threading.Thread(target=reader)
        t2 = threading.Thread(
            target=lambda: consolidator.consolidate(actor=actor, agent_id=agent.id)
        )
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert errors == []
    finally:
        container.close()


def test_approval_binding_does_not_alias_arguments_and_payload() -> None:
    step = {
        "step_id": "s1",
        "required_capability": "exec",
        "payload": {"tool": "echo", "nested": {"x": 1}},
    }
    binding = delegation_binding(step, mission_id="m1", agent_id="a1")
    binding["arguments"]["nested"]["x"] = 999
    assert binding["payload"]["nested"]["x"] == 1
