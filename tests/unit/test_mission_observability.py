"""Mission 6 observability: bounded mission-path metrics, lifecycle audit events, cardinality.

Every test drives the real mission path (MissionService, MissionScheduler, request store) on
a manual clock. Nothing sleeps. Assertions read the shared MetricsRegistry and the event log.
"""

from __future__ import annotations

from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import ConflictError
from agent_core.multi_agent import DelegatedStep
from agent_core.multi_agent.durable import MissionStatus
from agent_core.multi_agent.scheduler import MissionScheduler, SchedulerConfig
from agent_core.observability.mission_metrics import MissionMetrics

# ---------------------------------------------------------------- helpers


def _worker(c: Container, name: str, caps: list[str]) -> str:
    return c.agents.register(RegisterAgentRequest(name=name, capabilities=caps)).id


def _iso(c: Container) -> str:
    from agent_core.clock import format_iso

    return format_iso(c.clock.now())


def _scheduler(c: Container) -> MissionScheduler:
    return MissionScheduler(
        db=c.db,
        missions=c.missions,
        requests=c.mission_requests,
        store=c.mission_store,
        registry=c.supervisor.registry,
        budget_ledger=c.budget_ledger,
        artifact_store=c.artifacts,
        config=SchedulerConfig(
            poll_interval_seconds=1.0,
            claim_lease_seconds=30.0,
            max_attempts=3,
            backoff_base_seconds=1.0,
            backoff_max_seconds=300.0,
            parked_poll_max_seconds=30.0,
            retention_seconds=60.0,
            prune_batch=100,
            budget_stale_seconds=3600.0,
        ),
        clock=lambda: _iso(c),
        metrics=c.metrics,
    )


def _series(c: Container, name: str) -> dict[tuple[tuple[str, str], ...], float]:
    """Every series of one metric name, keyed by its sorted label pairs."""
    out: dict[tuple[tuple[str, str], ...], float] = {}
    for sample in c.metrics.prometheus_samples():
        if sample.name == name:
            out[tuple(sorted(sample.labels.items()))] = sample.value
    return out


def _total(c: Container, name: str, **match: str) -> float:
    total = 0.0
    for labels, value in _series(c, name).items():
        d = dict(labels)
        if all(d.get(k) == v for k, v in match.items()):
            total += value
    return total


def _events(c: Container, event_type: str, mission_id: str | None = None) -> list[dict[str, Any]]:
    rows = c.events.list(limit=1000)
    return [
        r
        for r in rows
        if r["type"] == event_type and (mission_id is None or r["aggregate_id"] == mission_id)
    ]


def _mission(c: Container, *, idempotent: bool = True, spare: bool = False) -> tuple[str, str]:
    worker = _worker(c, "w-a" if idempotent else "w-b", ["deploy"])
    if spare:
        _worker(c, "w-spare", ["deploy"])
    mid = c.missions.create(
        [DelegatedStep(step_id="s", required_capability="deploy", idempotent=idempotent)],
        trace_id="obs-trace",
    )
    c.missions.run(mid)
    return mid, worker


@pytest.fixture
def obs(clock_container: Container) -> Container:
    return clock_container


# ---------------------------------------------------------------- lifecycle audit


class TestLifecycleAudit:
    def test_creating_a_mission_emits_mission_created(self, obs: Container) -> None:
        mid, _ = _mission(obs)
        created = _events(obs, "mission.created", mid)
        assert len(created) == 1
        assert created[0]["aggregate_type"] == "mission"
        assert created[0]["trace_id"] == "obs-trace"
        assert created[0]["payload"] == {"steps": 1}

    def test_cancelling_emits_mission_cancelled_and_counts_it(self, obs: Container) -> None:
        mid, _ = _mission(obs)
        obs.missions.cancel(mid, actor="operator")
        cancelled = _events(obs, "mission.cancelled", mid)
        assert len(cancelled) == 1
        assert _total(obs, "agent_core_mission_transitions_total", to="cancelled") == 1

    def test_deadline_failure_is_audited_after_commit(self, obs: Container) -> None:
        worker = _worker(obs, "w-deadline", ["deploy"])
        mid = obs.missions.create(
            [DelegatedStep(step_id="s", required_capability="deploy", idempotent=True)],
            trace_id="dl",
            deadline_seconds=5,
        )
        obs.missions.run(mid)
        assert worker
        obs.clock.advance(10)
        report = _scheduler(obs).tick(wait=True)
        assert report.deadlines_failed == 1
        assert obs.mission_store.get(mid).status == MissionStatus.FAILED
        failed = _events(obs, "mission.failed", mid)
        assert len(failed) == 1
        assert failed[0]["payload"] == {"status": "failed", "reason": "deadline_exceeded"}
        assert _total(obs, "agent_core_mission_transitions_total", to="failed") == 1

    def test_a_terminal_mission_is_not_counted_twice(self, obs: Container) -> None:
        mid, _ = _mission(obs)
        obs.missions.cancel(mid, actor="operator")
        before = _total(obs, "agent_core_mission_transitions_total", to="cancelled")
        with pytest.raises(ConflictError):
            obs.missions.cancel(mid, actor="operator")  # already finished: refused
        assert _total(obs, "agent_core_mission_transitions_total", to="cancelled") == before
        assert len(_events(obs, "mission.cancelled", mid)) == 1


# ---------------------------------------------------------------- retries and conflicts


class TestRetriesAndConflicts:
    def test_lease_lapse_redispatch_is_counted_as_a_retry(self, obs: Container) -> None:
        mid, _ = _mission(obs, spare=True)
        obs.clock.advance(obs.settings.mission_worker_lease_seconds + 5)
        _scheduler(obs).tick(wait=True)
        obs.clock.advance(5)
        _scheduler(obs).tick(wait=True)
        assert _total(obs, "agent_core_mission_retries_total", reason="lease_lapsed") >= 1

    def test_scheduler_counters_are_mirrored_into_prometheus(self, obs: Container) -> None:
        _mission(obs, spare=True)
        obs.clock.advance(obs.settings.mission_worker_lease_seconds + 5)
        sched = _scheduler(obs)
        sched.tick(wait=True)
        status = sched.status()["counters"]
        # The same numbers, two surfaces: the status endpoint and the Prometheus series.
        assert _total(obs, "agent_core_scheduler_events_total", event="leases_expired") == float(
            status["leases_expired"]
        )

    def test_a_refused_correlation_reuse_is_counted_as_a_conflict(self, obs: Container) -> None:
        mid, worker = _mission(obs)
        assignment = obs.mission_requests.latest_assignment(mid, "s")
        assert assignment is not None
        before = _total(obs, "agent_core_mission_conflicts_total", reason="correlation_reused")
        with pytest.raises(ConflictError):
            # The same correlation id on a different request kind is refused as reuse.
            obs.mission_requests.create_clarification(
                mid,
                "s",
                worker,
                question="hi",
                correlation_id=assignment["correlation_id"],
            )
        after = _total(obs, "agent_core_mission_conflicts_total", reason="correlation_reused")
        assert after == before + 1

    def test_capacity_refusal_is_counted_as_a_conflict(self, obs: Container) -> None:
        obs.missions._max_active = 1
        _mission(obs)
        before = _total(obs, "agent_core_mission_conflicts_total", reason="capacity")
        _worker(obs, "w-cap", ["deploy"])
        with pytest.raises(ConflictError):
            obs.missions.create(
                [DelegatedStep(step_id="s", required_capability="deploy", idempotent=True)],
                trace_id="cap",
            )
        assert _total(obs, "agent_core_mission_conflicts_total", reason="capacity") == before + 1


# ---------------------------------------------------------------- cardinality


class TestCardinality:
    """No mission, agent, request, correlation, or trace identifier may become a label."""

    FORBIDDEN_LABEL_NAMES = {
        "mission_id",
        "agent_id",
        "step_id",
        "request_id",
        "correlation_id",
        "trace_id",
        "to_agent_id",
        "token",
    }

    def test_mission_path_series_never_carry_identifier_labels(self, obs: Container) -> None:
        mid, worker = _mission(obs, spare=True)
        obs.clock.advance(obs.settings.mission_worker_lease_seconds + 5)
        _scheduler(obs).tick(wait=True)
        obs.missions.cancel(mid, actor="operator")
        mission_series = [
            sample
            for sample in obs.metrics.prometheus_samples()
            if sample.name.startswith("agent_core_mission_")
            or sample.name.startswith("agent_core_scheduler_")
        ]
        assert mission_series, "the mission path should have emitted series"
        for sample in mission_series:
            assert not (set(sample.labels) & self.FORBIDDEN_LABEL_NAMES), sample.labels
            for value in sample.labels.values():
                # Real identifiers in this test: mis_..., agt_..., req_..., obs-trace.
                assert mid not in value
                assert worker not in value
                assert "obs-trace" not in value

    def test_label_values_are_drawn_from_fixed_sets(self) -> None:
        """A value outside its enum collapses to ``other`` instead of minting a series."""

        class Recorder:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, str]]] = []

            def increment(self, name: str, amount: float = 1.0, **labels: str) -> None:
                self.calls.append((name, labels))

        rec = Recorder()
        m = MissionMetrics(rec)
        m.mission_status("mis_0123456789abcdef")  # an id passed by mistake
        m.retry("a free-form error message with an id agt_9999")
        m.conflict("request req_42 was stale")
        names_and_labels = [(n, lbl) for n, lbl in rec.calls]
        assert names_and_labels == [
            ("agent_core_mission_transitions_total", {"to": "other"}),
            ("agent_core_mission_retries_total", {"reason": "other"}),
            ("agent_core_mission_conflicts_total", {"reason": "other"}),
        ]

    def test_disabled_metrics_are_a_no_op(self) -> None:
        # The library runs unchanged without a registry: no exception, nothing recorded.
        m = MissionMetrics(None)
        assert m.enabled is False
        m.mission_status("completed")
        m.retry("lease_lapsed")
        m.conflict("stale_version")
        m.event("created")


# ---------------------------------------------------------------- privacy


class TestPrivacy:
    def test_lifecycle_events_carry_ids_and_counts_only(self, obs: Container) -> None:
        mid, _ = _mission(obs)
        obs.missions.cancel(mid, actor="operator")
        for event_type in ("mission.created", "mission.cancelled"):
            for row in _events(obs, event_type, mid):
                assert set(row["payload"]) <= {"steps", "status", "requests_cancelled", "reason"}
                text = repr(row["payload"])
                assert "deploy" not in text  # the required capability is not an event payload


# ---------------------------------------------------------------- token attribution


class TestTokenAttribution:
    """A selection-stage model call must be charged to the scopes the supervisor gates on."""

    def test_selection_call_is_charged_to_mission_supervisor_and_role_scopes(self) -> None:
        from agent_core.providers.base import ModelMessage, ModelRequest
        from agent_core.providers.router import _request_scopes

        request = ModelRequest(
            request_id="select_t",
            messages=(ModelMessage(role="user", content="x"),),
            system="s",
            provider="mock",
            model="m",
            max_output_tokens=64,
            metadata={
                "purpose": "agent_selection",
                "step_id": "s",
                "mission_id": "mis_attr",
                "supervisor_id": "sup_attr",
                "role": "reviewer",
            },
        )
        scopes = set(_request_scopes(request, "mock"))
        assert {"mission:mis_attr", "supervisor:sup_attr", "role:reviewer"} <= scopes

    def test_assistant_forwards_only_allowlisted_attribution_keys(self) -> None:
        from agent_core.multi_agent import selection as sel

        captured: dict[str, Any] = {}

        class _Router:
            def generate(self, request: Any) -> Any:
                captured["metadata"] = dict(request.metadata)

                class _R:
                    response = type("X", (), {"content": '{"agent_id": "a"}'})()

                return _R()

        assistant = sel.RouterSelectionAssistant(_Router())  # type: ignore[arg-type]
        assistant.propose(
            step_id="s",
            capability="deploy",
            shortlist=[],
            attribution={
                "mission_id": "mis_1",
                "supervisor_id": "sup_1",
                "role": "reviewer",
                "api_key": "sk-must-not-reach-metadata",
            },
        )
        meta = captured["metadata"]
        assert meta["mission_id"] == "mis_1"
        assert meta["supervisor_id"] == "sup_1"
        assert meta["role"] == "reviewer"
        assert "api_key" not in meta
        assert "sk-must-not-reach-metadata" not in repr(meta)
