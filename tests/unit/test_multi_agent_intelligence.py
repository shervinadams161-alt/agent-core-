"""Unit tests for the multi-agent coordination upgrade (offline, deterministic)."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

import pytest

from agent_core.errors import DelegationError, ValidationError
from agent_core.multi_agent import (
    AgentHealth,
    AgentMessage,
    AgentMessageBus,
    AgentProfile,
    AgentRole,
    CapabilityRegistry,
    CoordinationLimits,
    DelegatedStep,
    DelegationPolicy,
    DelegationRecord,
    DelegationState,
    DeliveryStatus,
    MessageType,
    OutputContract,
    PreExecutionError,
    SupervisorAgent,
    TerminalDelegationError,
)
from agent_core.multi_agent.contracts import MAX_MESSAGE_PAYLOAD_BYTES


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@dataclass
class CapturingEvents:
    """Duck-typed EventBus: records emitted events for assertions."""

    events: list[Any] = field(default_factory=list)

    def emit(self, event: Any) -> None:
        self.events.append(event)


def _profile(agent_id: str, *caps: str, max_concurrent: int = 1, role=AgentRole.EXECUTOR):
    return AgentProfile(
        agent_id=agent_id,
        role=role,
        capabilities=frozenset(caps),
        max_concurrent=max_concurrent,
    )


def _supervisor(reg: CapabilityRegistry, **kwargs: Any) -> SupervisorAgent:
    return SupervisorAgent("supervisor", reg, AgentMessageBus(), **kwargs)


# ---------------------------------------------------------------- registry


def test_profile_validation_and_manual_registration_precedence() -> None:
    with pytest.raises(ValidationError):
        AgentProfile(
            agent_id="x", role=AgentRole.EXECUTOR, capabilities=frozenset(), max_concurrent=0
        )
    reg = CapabilityRegistry()
    reg.register(_profile("a", "search", role=AgentRole.RESEARCHER, max_concurrent=3))
    updated = reg.register(_profile("a", "search", "summarize", role=AgentRole.RESEARCHER))
    assert updated.capabilities == frozenset({"search", "summarize"})
    assert reg.get("a").capabilities == frozenset({"search", "summarize"})


def test_capability_discovery_filters_by_capability_and_role() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("r1", "search", role=AgentRole.RESEARCHER))
    reg.register(_profile("d1", "code", role=AgentRole.DEVELOPER))
    assert [p.agent_id for p in reg.discover(required_capability="search")] == ["r1"]
    assert [p.agent_id for p in reg.discover(role=AgentRole.DEVELOPER)] == ["d1"]
    assert reg.discover(required_capability="missing") == []


def test_health_transitions_with_cooldown_and_half_open_recovery() -> None:
    clock = FakeClock()
    reg = CapabilityRegistry(clock=clock, cooldown_seconds=10, unhealthy_threshold=2)
    reg.register(_profile("a", "search"))
    assert reg.get("a").health == AgentHealth.HEALTHY
    assert reg.record_failure("a") == AgentHealth.DEGRADED
    assert reg.record_failure("a") == AgentHealth.UNHEALTHY
    assert reg.discover(required_capability="search") == []  # excluded during cooldown
    clock.now += 11
    assert reg.get("a").health == AgentHealth.DEGRADED  # half-open probe
    reg.record_success("a", latency_seconds=0.1)
    assert reg.get("a").health == AgentHealth.HEALTHY


def test_service_sync_merges_and_does_not_erase_learned_health() -> None:
    from agent_core.models import AgentStatus

    class _Agent:
        def __init__(self, agent_id: str, status: AgentStatus) -> None:
            self.id = agent_id
            self.name = agent_id
            self.status = status
            self.capabilities = ("echo",)
            self.allowed_tools = frozenset({"echo"})

    class _Svc:
        def __init__(self) -> None:
            self.agents = [_Agent("w1", AgentStatus.READY)]

        def list(self, limit: int) -> list[Any]:
            return list(self.agents)

    svc = _Svc()
    reg = CapabilityRegistry(cooldown_seconds=0, unhealthy_threshold=1)
    reg.sync_from_agent_service(svc)
    reg.record_failure("w1")
    # A second sync must not reset the runtime failure to healthy.
    reg.sync_from_agent_service(svc)
    assert reg.get("w1").health == AgentHealth.DEGRADED
    reg.record_success("w1")
    svc.agents = [_Agent("w1", AgentStatus.SUSPENDED)]
    reg.sync_from_agent_service(svc)
    assert reg.get("w1").health == AgentHealth.UNHEALTHY


# --------------------------------------------------------------- selection


def test_selection_ranks_by_health_capacity_failures_and_latency_explainably() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("slow", "x"))
    reg.register(_profile("fast", "x"))
    reg.register(_profile("flaky", "x"))
    reg.record_success("slow", latency_seconds=2.0)
    reg.record_success("fast", latency_seconds=0.1)
    reg.record_success("flaky", latency_seconds=0.1)
    reg.record_failure("flaky")
    ranked = reg.select(capability="x")
    assert [c.profile.agent_id for c in ranked] == ["fast", "slow", "flaky"]
    assert ranked[0].rank == 1
    assert any(r.startswith("latency=") for r in ranked[0].reasons)
    # Deterministic: same registry state, same order.
    assert [c.profile.agent_id for c in reg.select(capability="x")] == [
        "fast",
        "slow",
        "flaky",
    ]


def test_selection_respects_tool_grants_roles_and_exclusions() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("cap_only", "math"))
    reg.register(_profile("with_tool", "math", "math.evaluate", role=AgentRole.DEVELOPER))
    ids = [c.profile.agent_id for c in reg.select(capability="math", tool="math.evaluate")]
    assert ids == ["with_tool"]
    assert reg.select(capability="math", role=AgentRole.RESEARCHER) == []
    assert [c.profile.agent_id for c in reg.select(capability="math", exclude=["with_tool"])] == [
        "cap_only"
    ]


# ---------------------------------------------------------------- capacity


def test_capacity_reservation_is_atomic_and_bounded() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("a", "x", max_concurrent=2))
    assert reg.reserve_any(["a"], timeout=None) == "a"
    assert reg.reserve_any(["a"], timeout=None) == "a"
    assert reg.reserve_any(["a"], timeout=None) is None  # full
    assert reg.reserve_any(["a"], timeout=0.05) is None  # bounded wait, no slot
    reg.release("a")
    assert reg.in_flight("a") == 1
    assert reg.reserve_any(["a"], timeout=0) == "a"


def test_concurrent_capacity_enforcement_under_parallel_delegation() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("only", "work", max_concurrent=2))
    sup = SupervisorAgent("supervisor", reg, AgentMessageBus(), max_workers=8)
    lock = threading.Lock()
    current = 0
    peak = 0

    def executor(agent: AgentProfile, step_id: str, payload: Any) -> str:
        nonlocal current, peak
        with lock:
            current += 1
            peak = max(peak, current)
        time.sleep(0.02)
        with lock:
            current -= 1
        return f"done {step_id}"

    steps = [DelegatedStep(step_id=f"s{i}", required_capability="work") for i in range(8)]
    report = sup.coordinate(steps, executor, deadline_seconds=20)
    assert report.succeeded is True
    assert peak <= 2
    assert reg.in_flight("only") == 0


# ------------------------------------------------------------------ bus


def test_message_schema_and_nested_sensitive_payload_rejection() -> None:
    with pytest.raises(ValidationError):
        AgentMessage(
            sender_id="a", recipient_id="a", message_type=MessageType.TASK_REQUEST, payload={}
        )
    with pytest.raises(ValidationError):
        AgentMessage(
            sender_id="a",
            recipient_id="b",
            message_type=MessageType.TASK_REQUEST,
            payload={"x": object()},
        )
    with pytest.raises(ValidationError):
        AgentMessage(
            sender_id="a",
            recipient_id="b",
            message_type=MessageType.TASK_REQUEST,
            payload={"blob": "x" * (MAX_MESSAGE_PAYLOAD_BYTES + 1)},
        )


@pytest.mark.parametrize(
    "payload",
    [
        {"outer": {"inner": [{"API_KEY": "v"}]}},
        {"ctx": {"private_memory": ["secret notes"]}},
        {"notes": "use sk-abcdefghijklmnop1234 for access"},
        {"auth": {"Authorization": "Basic xyz"}},
    ],
)
def test_nested_sensitive_payloads_are_rejected(payload: dict[str, Any]) -> None:
    with pytest.raises(DelegationError):
        AgentMessage(
            sender_id="a", recipient_id="b", message_type=MessageType.TASK_REQUEST, payload=payload
        )


def test_message_routing_is_default_deny_when_configured() -> None:
    bus = AgentMessageBus(default_deny=True)
    bus.subscribe("worker", lambda m: None)
    with pytest.raises(DelegationError):
        bus.send(
            AgentMessage(
                sender_id="sup",
                recipient_id="worker",
                message_type=MessageType.DELEGATION,
                payload={},
            )
        )
    bus.allow_route("sup", "worker")
    msg = AgentMessage(
        sender_id="sup", recipient_id="worker", message_type=MessageType.DELEGATION, payload={}
    )
    assert bus.send(msg) is None
    assert bus.status(msg.message_id) == DeliveryStatus.DELIVERED


def test_duplicate_message_is_not_redispatched_and_returns_cached_reply() -> None:
    calls: list[str] = []

    def handler(message: AgentMessage) -> AgentMessage:
        calls.append(message.message_id)
        return AgentMessage(
            sender_id="worker",
            recipient_id="sup",
            message_type=MessageType.ACCEPTANCE,
            payload={},
            correlation_id=message.correlation_id,
        )

    bus = AgentMessageBus()
    bus.subscribe("worker", handler)
    request = AgentMessage(
        sender_id="sup", recipient_id="worker", message_type=MessageType.DELEGATION, payload={}
    )
    first = bus.send(request)
    second = bus.send(request)
    assert calls == [request.message_id]  # handler ran once
    assert first is not None and second is not None
    assert second.message_type == MessageType.ACCEPTANCE
    assert bus.status(request.message_id) == DeliveryStatus.DELIVERED


def test_message_id_reuse_by_other_sender_is_rejected() -> None:
    bus = AgentMessageBus()
    bus.subscribe("worker", lambda m: None)
    original = AgentMessage(
        sender_id="sup", recipient_id="worker", message_type=MessageType.DELEGATION, payload={}
    )
    bus.send(original)
    forged = AgentMessage(
        sender_id="other",
        recipient_id="worker",
        message_type=MessageType.DELEGATION,
        payload={},
        message_id=original.message_id,
    )
    with pytest.raises(DelegationError):
        bus.send(forged)


def test_reply_identity_and_correlation_are_validated() -> None:
    bus = AgentMessageBus()

    def bad_reply(message: AgentMessage) -> AgentMessage:
        return AgentMessage(
            sender_id="impostor",
            recipient_id="sup",
            message_type=MessageType.TASK_RESULT,
            payload={},
            correlation_id=message.correlation_id,
        )

    bus.subscribe("worker", bad_reply)
    with pytest.raises(DelegationError):
        bus.send(
            AgentMessage(
                sender_id="sup",
                recipient_id="worker",
                message_type=MessageType.DELEGATION,
                payload={},
            )
        )


def test_bus_history_is_bounded() -> None:
    bus = AgentMessageBus(history_limit=3)
    bus.subscribe("w", lambda m: None)
    for _ in range(10):
        bus.send(
            AgentMessage(
                sender_id="s", recipient_id="w", message_type=MessageType.STATUS_UPDATE, payload={}
            )
        )
    assert len(bus.history()) == 3


def test_bus_emits_id_only_events() -> None:
    events = CapturingEvents()
    bus = AgentMessageBus(events=events)  # type: ignore[arg-type]
    bus.subscribe("w", lambda m: None)
    bus.send(
        AgentMessage(
            sender_id="s",
            recipient_id="w",
            message_type=MessageType.DELEGATION,
            payload={"question": "private prompt text"},
            trace_id="trace-1",
        )
    )
    assert len(events.events) == 1
    event = events.events[0]
    assert event.trace_id == "trace-1"
    assert "private prompt text" not in repr(event.payload)


# ------------------------------------------------------------- lifecycle


def test_delegation_record_rejects_illegal_transitions() -> None:
    rec = DelegationRecord(
        delegation_id="d", coordination_id="c", step_id="s", agent_id="a", attempt=1
    )
    with pytest.raises(DelegationError):
        rec.transition(DelegationState.SUCCEEDED)
    rec.transition(DelegationState.READY)
    rec.transition(DelegationState.ASSIGNED)
    rec.transition(DelegationState.ACCEPTED)
    rec.transition(DelegationState.RUNNING)
    rec.transition(DelegationState.SUCCEEDED)
    assert rec.terminal
    with pytest.raises(DelegationError):
        rec.transition(DelegationState.RUNNING)


def test_worker_acceptance_and_rejection_are_honoured_without_health_penalty() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("picky", "search", max_concurrent=1))
    reg.register(_profile("willing", "search", max_concurrent=1))
    bus = AgentMessageBus()

    def picky_handler(message: AgentMessage) -> AgentMessage:
        return AgentMessage(
            sender_id="picky",
            recipient_id=message.sender_id,
            message_type=MessageType.REJECTION,
            payload={"reason": "busy with other work"},
            correlation_id=message.correlation_id,
        )

    bus.subscribe("picky", picky_handler)
    sup = SupervisorAgent("supervisor", reg, bus)
    report = sup.coordinate(
        [DelegatedStep(step_id="s1", required_capability="search")],
        lambda agent, sid, payload: f"ok from {agent.agent_id}",
    )
    result = report.results["s1"]
    assert result.succeeded and result.agent_id == "willing"
    assert result.attempted_agents == ("picky", "willing")
    assert reg.get("picky").health == AgentHealth.HEALTHY


# ------------------------------------------------- planning and team formation


def test_plan_team_keeps_chains_sequential_and_parallelizes_fan_out() -> None:
    reg = CapabilityRegistry()
    for i in range(3):
        reg.register(_profile(f"w{i}", "x", max_concurrent=1))
    sup = _supervisor(reg, max_workers=4)
    chain = [
        DelegatedStep(step_id="a", required_capability="x"),
        DelegatedStep(step_id="b", required_capability="x", depends_on=("a",)),
        DelegatedStep(step_id="c", required_capability="x", depends_on=("b",)),
    ]
    chain_plan = sup.plan_team(chain)
    assert chain_plan.width == 1 and chain_plan.parallelize is False
    fan = [DelegatedStep(step_id=f"s{i}", required_capability="x") for i in range(5)]
    fan_plan = sup.plan_team(fan)
    assert fan_plan.width == 5
    assert fan_plan.recommended_workers == 3  # bounded by eligible agents
    assert fan_plan.parallelize is True


def test_dependency_order_and_failed_dependency_skips_dependents() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("w", "x", max_concurrent=4))
    sup = _supervisor(reg, max_workers=4)
    order: list[str] = []

    def executor(agent: AgentProfile, step_id: str, payload: Any) -> str:
        order.append(step_id)
        if step_id == "root":
            raise TerminalDelegationError("root failed")
        return f"ok {step_id}"

    report = sup.coordinate(
        [
            DelegatedStep(step_id="root", required_capability="x"),
            DelegatedStep(step_id="child", required_capability="x", depends_on=("root",)),
            DelegatedStep(step_id="free", required_capability="x"),
        ],
        executor,
    )
    assert "child" not in order  # never executed after a failed dependency
    assert report.results["child"].error_code == "dependency_failed"
    assert report.results["free"].succeeded
    assert report.failed_steps == ("root", "child")


def test_parallel_independent_steps_actually_overlap() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("a", "x", max_concurrent=1))
    reg.register(_profile("b", "x", max_concurrent=1))
    sup = _supervisor(reg, max_workers=2)
    barrier = threading.Barrier(2, timeout=5)

    def executor(agent: AgentProfile, step_id: str, payload: Any) -> str:
        barrier.wait()  # only passes if both steps run at the same time
        return "ok"

    report = sup.coordinate(
        [
            DelegatedStep(step_id="p", required_capability="x"),
            DelegatedStep(step_id="q", required_capability="x"),
        ],
        executor,
        deadline_seconds=10,
    )
    assert report.succeeded is True


def test_delegation_depth_and_policy_denials_are_enforced() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("w", "x", role=AgentRole.EXECUTOR))
    sup = SupervisorAgent(
        "supervisor",
        reg,
        AgentMessageBus(),
        policy=DelegationPolicy(
            allowed_roles=frozenset({AgentRole.RESEARCHER}), max_delegation_depth=2
        ),
    )
    calls: list[str] = []
    report = sup.coordinate(
        [DelegatedStep(step_id="s", required_capability="x")],
        lambda a, s, p: calls.append(a.agent_id) or "ok",
    )
    assert calls == []  # role not permitted: the worker never ran
    assert report.results["s"].error_code == "policy_denied"
    assert report.results["s"].side_effects_possible is False
    deep = sup.coordinate(
        [DelegatedStep(step_id="s", required_capability="x")],
        lambda a, s, p: "ok",
        depth=3,
    )
    assert deep.results["s"].error_code == "policy_denied"


def test_unauthorized_route_is_denied_without_running_worker() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("w", "x", role=AgentRole.RESEARCHER))
    sup = SupervisorAgent("supervisor", reg, AgentMessageBus(default_deny=True))
    calls: list[str] = []
    report = sup.coordinate(
        [DelegatedStep(step_id="s", required_capability="x")],
        lambda a, s, p: calls.append(a.agent_id) or "ok",
    )
    assert calls == []
    assert report.results["s"].error_code == "policy_denied"
    assert report.results["s"].side_effects_possible is False


# ---------------------------------------------------- cancellation & deadlines


def test_cancellation_stops_unstarted_steps() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("w", "x", max_concurrent=1))
    sup = _supervisor(reg, max_workers=1)
    cancel = threading.Event()
    calls: list[str] = []

    def executor(agent: AgentProfile, step_id: str, payload: Any) -> str:
        calls.append(step_id)
        cancel.set()
        return "ok"

    report = sup.coordinate(
        [
            DelegatedStep(step_id="a", required_capability="x"),
            DelegatedStep(step_id="b", required_capability="x"),
        ],
        executor,
        cancel_event=cancel,
    )
    assert calls == ["a"]
    assert report.results["b"].state == DelegationState.CANCELLED
    assert "b" in report.cancelled_steps


def test_step_deadline_marks_started_worker_as_unknown_outcome_without_retry() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("a", "x", max_concurrent=1))
    reg.register(_profile("b", "x", max_concurrent=1))
    sup = _supervisor(reg, max_workers=2)
    calls: list[str] = []
    release = threading.Event()

    def executor(agent: AgentProfile, step_id: str, payload: Any) -> str:
        calls.append(agent.agent_id)
        release.wait(timeout=5)
        return "late"

    step = DelegatedStep(
        step_id="s", required_capability="x", deadline_seconds=0.1, idempotent=False
    )
    report = sup.coordinate([step], executor, deadline_seconds=5)
    release.set()
    result = report.results["s"]
    assert result.state == DelegationState.EXPIRED
    assert result.side_effects_possible is True
    assert calls == ["a"]  # no failover after a started worker timed out
    assert report.expired_steps == ("s",)


def test_run_deadline_expires_unstarted_steps() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("w", "x", max_concurrent=1))
    sup = _supervisor(reg, max_workers=1)

    def executor(agent: AgentProfile, step_id: str, payload: Any) -> str:
        time.sleep(0.4)
        return "ok"

    report = sup.coordinate(
        [
            DelegatedStep(step_id="a", required_capability="x"),
            DelegatedStep(step_id="b", required_capability="x"),
        ],
        executor,
        deadline_seconds=0.2,
    )
    assert report.succeeded is False
    assert report.results["b"].state == DelegationState.EXPIRED


# ----------------------------------------------------------- safe recovery


def test_unclassified_worker_error_is_terminal_and_never_fails_over() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("a", "x"))
    reg.register(_profile("b", "x"))
    sup = _supervisor(reg)
    calls: list[str] = []

    def executor(agent: AgentProfile, step_id: str, payload: Any) -> str:
        calls.append(agent.agent_id)
        raise RuntimeError("connection reset after send")

    report = sup.coordinate([DelegatedStep(step_id="s", required_capability="x")], executor)
    assert calls == ["a"]
    result = report.results["s"]
    assert result.error_code == "worker_error"
    assert result.side_effects_possible is True


def test_non_idempotent_verification_failure_is_not_retried_on_another_worker() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("a", "x"))
    reg.register(_profile("b", "x"))
    sup = _supervisor(reg)
    calls: list[str] = []

    def executor(agent: AgentProfile, step_id: str, payload: Any) -> str:
        calls.append(agent.agent_id)
        return ""  # empty output fails the default verifier

    report = sup.coordinate(
        [DelegatedStep(step_id="s", required_capability="x", idempotent=False)], executor
    )
    assert calls == ["a"]
    assert report.results["s"].error_code == "verification_failed"
    assert report.results["s"].side_effects_possible is True


def test_idempotent_verification_failure_is_reassigned() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("a", "x"))
    reg.register(_profile("b", "x"))
    sup = _supervisor(reg)

    def executor(agent: AgentProfile, step_id: str, payload: Any) -> str:
        return "" if agent.agent_id == "a" else "good answer"

    report = sup.coordinate(
        [DelegatedStep(step_id="s", required_capability="x", idempotent=True)], executor
    )
    result = report.results["s"]
    assert result.succeeded and result.agent_id == "b" and result.verified


def test_pre_execution_failure_then_backup_success_is_safe() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("a", "x"))
    reg.register(_profile("b", "x"))
    sup = _supervisor(reg)

    def executor(agent: AgentProfile, step_id: str, payload: Any) -> str:
        if agent.agent_id == "a":
            raise PreExecutionError("not started")
        return "ok"

    report = sup.coordinate([DelegatedStep(step_id="s", required_capability="x")], executor)
    assert report.results["s"].agent_id == "b"
    assert report.results["s"].side_effects_possible is True  # from the successful run


# ------------------------------------------------------------- verification


def test_output_contract_checks_structure_and_required_content() -> None:
    contract = OutputContract(min_chars=3, json_object_keys=("summary", "sources"))
    assert contract.check('{"summary": "x", "sources": []}') is None
    assert contract.check("plain text") == "output is not valid JSON"
    assert "missing keys" in str(contract.check('{"summary": "x"}'))
    assert OutputContract(required_substrings=("DONE",)).check("finished") is not None
    assert OutputContract().check("   ") is not None


def test_contract_failure_drives_verification_failure() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("a", "x"))
    sup = _supervisor(reg)
    step = DelegatedStep(
        step_id="s",
        required_capability="x",
        output_contract=OutputContract(json_object_keys=("answer",)),
    )
    report = sup.coordinate([step], lambda a, s, p: "not json at all")
    assert report.results["s"].error_code == "verification_failed"


def test_legacy_custom_verifier_is_still_enforced() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("a", "x"))
    sup = SupervisorAgent("supervisor", reg, AgentMessageBus(), verifier=lambda sid, out: False)
    report = sup.coordinate(
        [DelegatedStep(step_id="s", required_capability="x")], lambda a, s, p: "fine"
    )
    assert report.succeeded is False


# ------------------------------------------------------------ budgets & limits


def test_coordination_limits_bound_steps_deadline_and_graph_shape() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("a", "x"))
    sup = SupervisorAgent(
        "supervisor", reg, AgentMessageBus(), limits=CoordinationLimits(max_steps=2)
    )
    too_many = [DelegatedStep(step_id=f"s{i}", required_capability="x") for i in range(3)]
    with pytest.raises(ValidationError):
        sup.coordinate(too_many, lambda a, s, p: "ok")
    with pytest.raises(ValidationError):
        sup.coordinate(
            [DelegatedStep(step_id="s", required_capability="x")],
            lambda a, s, p: "ok",
            deadline_seconds=0,
        )
    with pytest.raises(ValidationError):  # cycle
        sup.coordinate(
            [
                DelegatedStep(step_id="a", required_capability="x", depends_on=("b",)),
                DelegatedStep(step_id="b", required_capability="x", depends_on=("a",)),
            ],
            lambda a, s, p: "ok",
        )
    with pytest.raises(ValidationError):  # unknown dependency
        sup.coordinate(
            [DelegatedStep(step_id="a", required_capability="x", depends_on=("ghost",))],
            lambda a, s, p: "ok",
        )


def test_attempts_are_bounded_per_step() -> None:
    reg = CapabilityRegistry(cooldown_seconds=0, unhealthy_threshold=100)
    for name in ("a", "b", "c", "d"):
        reg.register(_profile(name, "x"))
    sup = SupervisorAgent(
        "supervisor", reg, AgentMessageBus(), limits=CoordinationLimits(max_attempts_per_step=2)
    )
    calls: list[str] = []

    def executor(agent: AgentProfile, step_id: str, payload: Any) -> str:
        calls.append(agent.agent_id)
        raise PreExecutionError("refused")

    report = sup.coordinate([DelegatedStep(step_id="s", required_capability="x")], executor)
    assert len(calls) == 2
    assert report.results["s"].attempts == 2


# ------------------------------------------------------ observability & memory


def test_coordination_events_share_ids_and_exclude_content() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("a", "x"))
    events = CapturingEvents()
    sup = SupervisorAgent("supervisor", reg, AgentMessageBus(), events=events)  # type: ignore[arg-type]
    secret_output = "CONFIDENTIAL-OUTPUT-TEXT"
    report = sup.coordinate(
        [DelegatedStep(step_id="s", required_capability="x", payload={"q": "CONFIDENTIAL-PROMPT"})],
        lambda a, s, p: secret_output,
        trace_id="trace-xyz",
        coordination_id="coord-fixed",
    )
    assert report.coordination_id == "coord-fixed"
    types = [e.event_type for e in events.events]
    assert "coordination.started" in types
    assert "coordination.completed" in types
    assert "delegation.state_changed" in types
    for event in events.events:
        assert event.trace_id == "trace-xyz"
        assert secret_output not in repr(event.payload)
        assert "CONFIDENTIAL-PROMPT" not in repr(event.payload)


def test_step_payload_cannot_spoof_framework_routing_fields() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("a", "x"))
    sup = _supervisor(reg)
    seen: list[AgentMessage] = []
    sup.bus.subscribe("a", lambda m: seen.append(m) or None)
    sup.coordinate(
        [DelegatedStep(step_id="real", required_capability="x", payload={"step_id": "spoofed"})],
        lambda a, s, p: "ok",
    )
    assert seen[0].payload["step_id"] == "real"


def test_plan_team_rejects_invalid_graph() -> None:
    reg = CapabilityRegistry()
    sup = _supervisor(reg)
    with pytest.raises(ValidationError):
        sup.plan_team(
            [
                DelegatedStep(step_id="a", required_capability="x"),
                DelegatedStep(step_id="a", required_capability="x"),
            ]
        )


def test_recent_reports_are_bounded_history() -> None:
    reg = CapabilityRegistry()
    reg.register(_profile("a", "x"))
    sup = SupervisorAgent("supervisor", reg, AgentMessageBus(), limits=CoordinationLimits())
    for _ in range(3):
        sup.coordinate([DelegatedStep(step_id="s", required_capability="x")], lambda a, s, p: "ok")
    assert len(sup.recent_reports()) == 3
    assert all(r.succeeded for r in sup.recent_reports())
