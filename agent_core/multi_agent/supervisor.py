"""Supervisor agent: dependency-aware, capacity-bounded, deadline-enforced delegation.

Responsibilities, in order of execution for one ``coordinate`` call:

1. Validate the step graph (unique ids, known dependencies, no cycles, bounded size).
2. Schedule steps whose dependencies succeeded; skip steps whose dependencies failed.
3. For each step, select eligible workers (capability, tool grant, role, health),
   reserve a real capacity slot, and send a DELEGATION message.
4. Honour worker acceptance or rejection.  Execute under the step and run deadlines.
5. Verify output with the step's :class:`OutputContract` and the legacy verifier.
6. Fail over only when it is safe:

   * before the worker started (``PreExecutionError``, refused/rejected, policy denial);
   * after a verification failure, and only for steps marked ``idempotent``.

   Once a worker has started a non-idempotent step, an error or timeout is terminal:
   the outcome is reported with ``side_effects_possible=True`` and never repeated.

The supervisor records every transition on :class:`DelegationRecord` objects and
emits id-only events to the EventBus.  Payloads and outputs are never logged.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import math
import sqlite3
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from ..errors import (
    ConflictError,
    DelegationError,
    NoCompatibleProviderError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..memory.permissions import MemoryActor
from ..observability.metrics import MetricsRegistry
from ..observability.mission_metrics import MissionMetrics
from ..providers.intelligence import scope_key
from .approval_gate import DelegationApprovalGate, GateDecision
from .artifacts import ArtifactIntegrityError, ArtifactStore
from .bus import AgentMessageBus
from .contracts import (
    DEFAULT_OUTPUT_CONTRACT,
    AgentMessage,
    AgentProfile,
    AwaitingWorker,
    ClarificationRequested,
    DelegatedStep,
    DelegationPolicy,
    DelegationRecord,
    DelegationResult,
    DelegationState,
    HandoffRequested,
    MessageType,
    PreExecutionError,
    SpecialistReport,
    Stance,
    TerminalDelegationError,
    WorkerCrashedError,
    is_terminal_state,
)
from .decision import (
    DecisionPolicy,
    DecisionRecord,
    SpecialistOutcome,
    evaluate_decision,
    parse_report,
    research_questions,
)
from .durable import (
    CURRENT_SCHEMA_VERSION,
    CheckpointIntegrityError,
    Mission,
    MissionStatus,
    MissionStore,
    result_from_dict,
    result_to_dict,
)
from .model_routing import StepModelPolicy, StepRoute, route_step
from .recovery import DEPENDENCY_UNCERTAIN, UNKNOWN_OUTCOME, idempotency_key
from .registry import CapabilityRegistry
from .review import (
    ReviewKind,
    ReviewOutcome,
    ReviewPolicy,
    ReviewReport,
    ReviewStatus,
    ReviewSubmission,
    RevisionTarget,
    disputed_claim_keys,
    evaluate_reviews,
    parse_review,
    revision_targets,
)
from .selection import (
    SelectionAssistant,
    SelectionPolicy,
    choose_team,
)

#: Returns plain text, or a SpecialistReport (or its JSON form) for evidence-bearing output.
if TYPE_CHECKING:
    from ..providers.router import ModelRouter

WorkerExecutor = Callable[[AgentProfile, str, Mapping[str, Any]], Any]
ResultVerifier = Callable[[str, str], bool]

__all__ = [
    "CoordinationLimits",
    "CoordinationReport",
    "DelegatedStep",
    "PreExecutionError",
    "SupervisorAgent",
    "TeamPlan",
    "TerminalDelegationError",
]

_PROBE_RECIPIENT = "__delegation_probe__"


@dataclass(frozen=True, slots=True)
class CoordinationBudget:
    """Supervisor-level spend limits for one mission, counted in dispatches.

    ``max_delegations`` counts steps dispatched to a worker for the first time;
    ``max_attempts`` counts every worker attempt, including failover. Tokens and
    cost are not budgeted here: worker executors return text and do not report
    usage, so there is nothing trustworthy to meter.
    """

    max_delegations: int = 64
    max_attempts: int = 128

    def __post_init__(self) -> None:
        if self.max_delegations < 1:
            raise ValidationError("max_delegations must be >= 1")
        if self.max_attempts < 1:
            raise ValidationError("max_attempts must be >= 1")


class _BudgetUsage:
    """Thread-safe counters shared by the supervisor loop and worker threads."""

    def __init__(self, budget: CoordinationBudget, delegations: int = 0, attempts: int = 0):
        self._budget = budget
        self._lock = threading.Lock()
        self.delegations = delegations
        self.attempts = attempts

    def spend(self, *, first_attempt: bool) -> str | None:
        """Reserve one attempt. Returns the exhausted dimension, or None if allowed."""
        with self._lock:
            if first_attempt and self.delegations >= self._budget.max_delegations:
                return "max_delegations"
            if self.attempts >= self._budget.max_attempts:
                return "max_attempts"
            if first_attempt:
                self.delegations += 1
            self.attempts += 1
            return None

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {"delegations": self.delegations, "attempts": self.attempts}


@dataclass(frozen=True, slots=True)
class CoordinationLimits:
    """Operational bounds for one coordination run."""

    max_steps: int = 16
    max_attempts_per_step: int = 3
    default_deadline_seconds: float = 300.0
    max_deadline_seconds: float = 3600.0

    def __post_init__(self) -> None:
        if self.max_steps < 1:
            raise ValidationError("max_steps must be >= 1")
        if self.max_attempts_per_step < 1:
            raise ValidationError("max_attempts_per_step must be >= 1")
        if not 0 < self.default_deadline_seconds <= self.max_deadline_seconds:
            raise ValidationError("deadlines must satisfy 0 < default <= max")


@dataclass(frozen=True, slots=True)
class CoordinationReport:
    supervisor_id: str
    succeeded: bool
    results: Mapping[str, DelegationResult]
    failed_steps: tuple[str, ...]
    coordination_id: str = ""
    cancelled_steps: tuple[str, ...] = ()
    expired_steps: tuple[str, ...] = ()
    #: Steps where a worker may have produced an external effect that was not confirmed.
    side_effect_steps: tuple[str, ...] = ()
    duration_seconds: float = 0.0
    #: Steps parked awaiting an approval decision; the mission stays resumable.
    waiting_steps: tuple[str, ...] = ()
    #: Evidence and consensus decision, when the coordination was run with a DecisionPolicy.
    decision: DecisionRecord | None = None
    #: Results of follow-up research rounds (kept apart from ``results``).
    research_results: tuple[DelegationResult, ...] = ()
    #: Structured budget-exhaustion explanation when the coordination was blocked
    #: before any model call (see ``BudgetLedger.check_admission``); otherwise None.
    budget_exhaustion: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class TeamPlan:
    """Deterministic analysis of how much parallelism a step graph can use."""

    waves: tuple[tuple[str, ...], ...]
    width: int
    critical_path_length: int
    eligible_agents: int
    recommended_workers: int
    parallelize: bool
    notes: tuple[str, ...] = field(default_factory=tuple)


def _default_verifier(step_id: str, output: str) -> bool:
    return isinstance(output, str) and bool(output.strip())


def _waves(steps: Sequence[DelegatedStep]) -> tuple[tuple[str, ...], ...]:
    remaining: dict[str, set[str]] = {s.step_id: set(s.depends_on) for s in steps}
    done: set[str] = set()
    layers: list[tuple[str, ...]] = []
    while remaining:
        layer = tuple(sid for sid in remaining if remaining[sid] <= done)
        if not layer:
            raise ValidationError("dependency cycle detected among delegated steps")
        layers.append(layer)
        done.update(layer)
        for sid in layer:
            del remaining[sid]
    return tuple(layers)


def _optional_str(value: object) -> str | None:
    """A non-empty string, or None (profile metadata is untyped)."""
    return value if isinstance(value, str) and value else None


@dataclass(slots=True)
class _Attempt:
    """Outcome of one reserved attempt: either final, or a reason to try another worker."""

    final: DelegationResult | None = None
    code: str | None = None
    error: str | None = None


class _StepState:
    """Coordinator-visible state of one step, shared with its worker thread."""

    __slots__ = (
        "abandoned",
        "agent_id",
        "approval_committed",
        "approval_id",
        "attempted",
        "attempts",
        "handoff_to",
        "model_routes",
        "selections",
        "started",
    )

    def __init__(self) -> None:
        self.started = threading.Event()
        self.abandoned = threading.Event()
        self.agent_id: str | None = None
        self.attempted: list[str] = []
        self.attempts = 0
        #: Capability requested by a worker's HandoffRequested, consumed by the next attempt.
        self.handoff_to: str | None = None
        #: One selection explanation per attempt, in order (JSON-safe dicts).
        self.selections: list[dict[str, Any]] = []
        #: One model route per attempt that was routed, in order (JSON-safe dicts).
        self.model_routes: list[dict[str, Any]] = []
        #: Approval granted for this step (checked, not yet consumed).
        self.approval_id: str | None = None
        #: True once the approval was consumed at the dispatch commit point.
        self.approval_committed = False


def _already_dispatched(executor: Any, step_id: str) -> bool:
    """True when an executor reports that a step's assignment already exists.

    Such a step was authorised and committed in an earlier run; resuming it must not
    consume or check the approval again (the approval is single-use).
    """
    probe = getattr(executor, "dispatched", None)
    return bool(callable(probe) and probe(step_id))


def _runtime_owns_approval(executor: Any, step: DelegatedStep) -> bool:
    """Whether an executor will enforce the canonical tool approval itself.

    DAG-generated work uses canonical tasks.  Sensitive tools must not have a
    supervisor ``delegate:`` approval consumed before that runtime check.
    """
    probe = getattr(executor, "handles_approval", None)
    return bool(callable(probe) and probe(step))


class _ArtifactGrantError(DelegationError):
    """The worker could not be granted read access to an input artifact. No work was started."""


@dataclass(slots=True)
class _DecisionAgentState:
    """Shared agent identity claims for one decision coordination or plan revision."""

    policy: DecisionPolicy
    agents: set[str] = field(default_factory=set)
    lock: threading.RLock = field(default_factory=threading.RLock)


@dataclass(slots=True)
class _RunContext:
    coordination_id: str
    trace_id: str | None
    depth: int
    deadline: float
    cancel_event: threading.Event | None
    usage: _BudgetUsage | None = None
    approval_gate: DelegationApprovalGate | None = None
    #: step_id -> artifact ids readable by that step (from its completed dependencies).
    artifact_inputs: dict[str, tuple[str, ...]] = field(default_factory=dict)
    selection_policy: SelectionPolicy = field(default_factory=SelectionPolicy)
    #: Decision runs need distinct agents for distinct specialists.  Claims are
    #: coordination-local and are restored from durable assignments on resume.
    decision_policy: DecisionPolicy | None = None
    decision_agents: set[str] = field(default_factory=set)
    decision_agents_lock: threading.RLock = field(default_factory=threading.RLock)

    def needs_distinct_decision_agents(self) -> bool:
        if self.decision_policy is None:
            return False
        return self.decision_policy.min_specialists > 1 or self.decision_policy.min_voters > 1

    def claim_decision_agent(self, agent_id: str) -> bool:
        """Atomically reserve an agent for one decision specialist, if still unused."""
        if not self.needs_distinct_decision_agents():
            return True
        with self.decision_agents_lock:
            if agent_id in self.decision_agents:
                return False
            self.decision_agents.add(agent_id)
            return True

    def exclude_decision_agents(self, excluded: set[str]) -> None:
        if not self.needs_distinct_decision_agents():
            return
        with self.decision_agents_lock:
            excluded.update(self.decision_agents)

    def cancelled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def remaining(self) -> float:
        return self.deadline - time.monotonic()


MAX_RESEARCH_QUESTIONS = 5


def _research_payload(policy: DecisionPolicy, question: str, rounds: int) -> dict[str, Any]:
    """A research step's payload. With ``research_tool`` it is a tool call, like any step."""
    payload: dict[str, Any] = {"question": question, "round": rounds}
    if policy.research_tool is not None:
        payload["tool"] = policy.research_tool
        payload["arguments"] = {"question": question, "round": rounds}
    return payload


def _step_to_dict(step: DelegatedStep) -> dict[str, Any]:
    """Serialize a generated step for the durable resolution trail.

    The mission module owns the canonical step schema; importing it lazily avoids a
    module-import cycle while keeping one serializer for original and generated steps.
    """
    from .missions import serialize_step

    return serialize_step(step)


def _step_from_dict(data: Mapping[str, Any]) -> DelegatedStep:
    from .missions import deserialize_step

    return deserialize_step(dict(data))


def _entry_waiting(entry: Mapping[str, Any], *fields: str) -> bool:
    """Whether a persisted sub-round still has work waiting on a worker."""
    for field_name in fields:
        for data in dict(entry.get(field_name) or {}).values():
            if isinstance(data, Mapping) and data.get("state") == DelegationState.WAITING.value:
                return True
    return False


def _latest_report(outcomes: Sequence[SpecialistOutcome], agent_id: str) -> SpecialistReport | None:
    """The report the decision layer would use for ``agent_id`` (latest usable round)."""
    best: SpecialistOutcome | None = None
    for outcome in sorted(outcomes, key=lambda o: (o.round, o.step_id)):
        if outcome.agent_id == agent_id and outcome.report is not None:
            best = outcome
    return best.report if best is not None else None


def _supporting_reports(
    decision: DecisionRecord, outcomes: Sequence[SpecialistOutcome]
) -> dict[str, SpecialistReport]:
    """The specialists whose reports back the decided conclusion. These are the review subject."""
    voters = {member for cluster in decision.voter_clusters for member in cluster}
    supporting: dict[str, SpecialistReport] = {}
    for agent in sorted(voters):
        report = _latest_report(outcomes, agent)
        if (
            report is not None
            and report.stance is Stance.AGREE
            and report.conclusion == decision.conclusion
        ):
            supporting[agent] = report
    return supporting


def _revision_step(
    original: DelegatedStep,
    target: RevisionTarget,
    prior: SpecialistReport,
    *,
    round_index: int,
    coord_id: str,
    requires_approval: bool,
) -> DelegatedStep:
    """A revision request: the original step's tool again, pinned to the same specialist."""
    step_id = f"revise-r{round_index}-{original.step_id}"
    revision = {
        "round": round_index,
        "disputed_keys": list(target.keys),
        "previous": prior.to_dict(),
        "idempotency_key": idempotency_key(f"{coord_id}-round-{round_index}", step_id),
    }
    payload = dict(original.payload)
    arguments = payload.get("arguments")
    if isinstance(arguments, Mapping):
        payload["arguments"] = {**dict(arguments), "revision": revision}
    else:
        payload["revision"] = revision
    return DelegatedStep(
        step_id=step_id,
        required_capability=original.required_capability,
        payload=payload,
        required_tool=original.required_tool,
        required_role=original.required_role,
        # Only idempotent originals reach this point (see _resolution_round).
        idempotent=True,
        output_contract=original.output_contract,
        deadline_seconds=original.deadline_seconds,
        requires_approval=requires_approval,
        target_agent_id=target.agent_id,
    )


def _review_payload(
    policy: ReviewPolicy,
    kind: ReviewKind,
    subject: Mapping[str, Any],
    review_coord: str,
    step_id: str,
) -> dict[str, Any]:
    """A reviewer's request. It carries the subject to judge, not a conclusion to echo."""
    review = {
        "kind": kind.value,
        "conclusion": subject["conclusion"],
        "supporting_reports": list(subject["reports"]),
        "instructions": (
            "Judge the conclusion on its evidence. Restating the supporting conclusion is not a "
            "review. Report findings, evidence, and a stance."
        ),
        "idempotency_key": idempotency_key(review_coord, step_id),
    }
    if policy.review_tool is None:
        return {"review": review}
    return {"tool": policy.review_tool, "arguments": {"review": review}}


def _resolve_resume_review(
    requested: ReviewPolicy | None, stored: Mapping[str, Any] | None
) -> ReviewPolicy | None:
    """The review policy a resumed mission uses: the stored one, never a silent change."""
    if stored is None:
        if requested is not None:
            raise ConflictError(
                "mission was started without a review policy; it cannot be added on resume"
            )
        return None
    stored_policy = ReviewPolicy.from_dict(stored)
    if requested is None:
        return stored_policy
    if requested != stored_policy:
        raise ConflictError(
            "review policy differs from the policy stored with the mission",
            details={"reason": "review_policy_mismatch"},
        )
    return stored_policy


def _resolve_resume_policy(
    requested: DecisionPolicy | None, stored: Mapping[str, Any] | None
) -> DecisionPolicy | None:
    """The policy a resumed mission decides with: the stored one, never a silent change.

    No request policy: use the stored policy (or none if the mission had none).
    A request policy must equal the stored one; a mismatch is refused.
    """
    if stored is None:
        if requested is not None:
            raise ConflictError(
                "mission was started without a decision policy; it cannot be added on resume"
            )
        return None
    stored_policy = DecisionPolicy.from_dict(stored)
    if requested is None:
        return stored_policy
    if requested != stored_policy:
        raise ConflictError(
            "decision policy differs from the policy stored with the mission",
            details={"reason": "decision_policy_mismatch"},
        )
    return stored_policy


def _split_output(raw: object) -> tuple[SpecialistReport | None, str]:
    """A worker may return a SpecialistReport. The text form drives verification.

    Non-string output becomes "" so ``_verify`` rejects it, as before.
    """
    if isinstance(raw, SpecialistReport):
        text = raw.conclusion or raw.rationale or raw.stance.value
        return raw, text
    return None, raw if isinstance(raw, str) else ""


def _unknown_outcome(step: DelegatedStep, coord_id: str) -> DelegationResult:
    """Record a non-idempotent step that was started before a restart and never finished.

    It is not re-executed: its external effect may or may not have happened.
    """
    return DelegationResult(
        step_id=step.step_id,
        agent_id="none",
        succeeded=False,
        error="outcome unknown after restart; step was not re-executed",
        error_code=UNKNOWN_OUTCOME,
        state=DelegationState.FAILED,
        side_effects_possible=True,
        attempts=0,
        coordination_id=coord_id,
    )


def _supervisor_budget_scopes(supervisor_id: str, coordination_id: str) -> tuple[str, ...]:
    keys: list[str] = []
    for kind, identifier in (("supervisor", supervisor_id), ("coordination", coordination_id)):
        try:
            keys.append(scope_key(kind, identifier))
        except ValueError:
            continue
    return tuple(keys)


def _budget_exhaustion_explanation(
    exhaustion: Mapping[str, Any], scopes: Sequence[str], step_ids: Sequence[str]
) -> dict[str, Any]:
    """Structured, JSON-safe explanation the Supervisor reports when it blocks work."""
    scope = str(exhaustion.get("scope_key", "unknown"))
    dimension = str(exhaustion.get("dimension", "unknown"))
    return {
        "blocked": True,
        "reason": "budget_exhausted",
        "scope_key": scope,
        "dimension": dimension,
        "limit": exhaustion.get("limit"),
        "used": exhaustion.get("used"),
        "remaining": exhaustion.get("remaining", 0),
        "checked_scopes": list(scopes),
        "blocked_steps": list(step_ids),
        "message": (
            f"Budget exhausted for {scope} ({dimension}): no model call was made. "
            "Raise the limit or reallocate budget before retrying."
        ),
    }


class SupervisorAgent:
    """Coordinates specialized agents with capacity, verification, and safe recovery."""

    def __init__(
        self,
        supervisor_id: str,
        registry: CapabilityRegistry,
        bus: AgentMessageBus,
        *,
        policy: DelegationPolicy | None = None,
        verifier: ResultVerifier | None = None,
        max_workers: int = 4,
        events: EventBus | None = None,
        limits: CoordinationLimits | None = None,
        history_limit: int = 100,
        mission_store: MissionStore | None = None,
        metrics: MetricsRegistry | None = None,
        artifacts: ArtifactStore | None = None,
        model_router: ModelRouter | None = None,
        selection_assistant: SelectionAssistant | None = None,
        artifact_grant_ttl_seconds: float = 3600.0,
    ) -> None:
        if artifact_grant_ttl_seconds <= 0:
            raise ValidationError("artifact_grant_ttl_seconds must be positive")
        self._grant_ttl = artifact_grant_ttl_seconds
        if not supervisor_id.strip():
            raise ValidationError("supervisor_id must be non-empty")
        self.supervisor_id = supervisor_id
        self.registry = registry
        self.bus = bus
        self.policy = policy or DelegationPolicy()
        self.verifier = verifier or _default_verifier
        self.limits = limits or CoordinationLimits()
        self._max_workers = max(1, max_workers)
        self._events = events
        self._recent: deque[CoordinationReport] = deque(maxlen=max(1, history_limit))
        self._recent_lock = threading.Lock()
        self._missions = mission_store
        self._metrics = metrics
        self._mission_metrics = MissionMetrics(metrics)
        self._artifacts = artifacts
        self._model_router = model_router
        self._assistant = selection_assistant

    # ------------------------------------------------------------ validation
    def _validate_graph(self, steps: Sequence[DelegatedStep]) -> None:
        if not steps:
            raise ValidationError("at least one step is required")
        if len(steps) > self.limits.max_steps:
            raise ValidationError(f"{len(steps)} steps exceed max_steps={self.limits.max_steps}")
        for model_step in steps:
            if model_step.model_policy is not None:
                if self._model_router is None:
                    raise ValidationError(
                        f"step {model_step.step_id!r} sets model_policy but no model router"
                    )
                StepModelPolicy.from_dict(model_step.model_policy)
        ids = [s.step_id for s in steps]
        if any(not sid or not sid.strip() for sid in ids):
            raise ValidationError("step_id must be non-empty")
        if len(set(ids)) != len(ids):
            raise ValidationError("step_id values must be unique")
        known = set(ids)
        for s in steps:
            if s.step_id in s.depends_on:
                raise ValidationError(f"step {s.step_id!r} cannot depend on itself")
            unknown = [d for d in s.depends_on if d not in known]
            if unknown:
                raise ValidationError(f"step {s.step_id!r} depends on unknown steps {unknown}")
            if s.deadline_seconds is not None and not 0 < s.deadline_seconds <= (
                self.limits.max_deadline_seconds
            ):
                raise ValidationError(f"step {s.step_id!r} deadline_seconds out of range")
        _waves(steps)  # raises on cycles

    def plan_team(self, steps: Sequence[DelegatedStep]) -> TeamPlan:
        """Analyse parallelism without executing anything.

        Parallelism is recommended only when the graph has width > 1 *and* more than one
        eligible agent exists.  A single chain of steps stays sequential.
        """
        self._validate_graph(steps)
        waves = _waves(steps)
        width = max(len(w) for w in waves)
        eligible: set[str] = set()
        for s in steps:
            for cand in self.registry.select(
                capability=s.required_capability, tool=s.required_tool
            ):
                eligible.add(cand.profile.agent_id)
        recommended = min(width, self._max_workers, max(1, len(eligible)))
        notes: list[str] = []
        if width == 1:
            notes.append("no independent steps; running sequentially")
        if len(eligible) <= 1:
            notes.append("single eligible agent; parallel waves will queue on capacity")
        return TeamPlan(
            waves=waves,
            width=width,
            critical_path_length=len(waves),
            eligible_agents=len(eligible),
            recommended_workers=recommended,
            parallelize=recommended > 1,
            notes=tuple(notes),
        )

    # ------------------------------------------------------------ coordination
    def coordinate(
        self,
        steps: Sequence[DelegatedStep],
        executor: WorkerExecutor,
        *,
        depth: int = 1,
        deadline_seconds: float | None = None,
        cancel_event: threading.Event | None = None,
        trace_id: str | None = None,
        coordination_id: str | None = None,
        resume_mission_id: str | None = None,
        spend_budget: CoordinationBudget | None = None,
        approval_gate: DelegationApprovalGate | None = None,
        clarification_answers: Mapping[str, str] | None = None,
        decision_policy: DecisionPolicy | None = None,
        review_policy: ReviewPolicy | None = None,
        selection_policy: SelectionPolicy | None = None,
        _parent_usage: _BudgetUsage | None = None,
        _persist: bool = True,
        _on_step_result: Callable[[DelegationResult], None] | None = None,
        _decision_agent_state: _DecisionAgentState | None = None,
    ) -> CoordinationReport:
        """Run a validated step graph with bounded parallelism, deadlines, and safe recovery.

        With a configured mission store, every step is committed as *started*
        before it runs and as finished when it completes. ``resume_mission_id``
        continues an interrupted mission: finished steps are not re-run, and a
        non-idempotent step that was started but never finished is recorded as
        ``unknown_outcome`` instead of being executed again.
        """
        step_list = list(steps)
        self._validate_graph(step_list)
        if review_policy is not None and decision_policy is None:
            raise ValidationError("review_policy requires a decision_policy")
        budget = (
            self.limits.default_deadline_seconds if deadline_seconds is None else deadline_seconds
        )
        if not 0 < budget <= self.limits.max_deadline_seconds:
            raise ValidationError(
                f"deadline_seconds must be in (0, {self.limits.max_deadline_seconds}]"
            )
        if resume_mission_id is not None and self._missions is None:
            raise ValidationError("resume requires a configured mission store")
        coord_id = resume_mission_id or coordination_id or f"coord_{uuid.uuid4().hex[:12]}"
        mission: Mission | None = None
        preloaded: dict[str, DelegationResult] = {}
        started: set[str] = set()
        # A research round shares its parent's budget tracker, so spend is not reset.
        usage = (
            _parent_usage
            if _parent_usage is not None
            else _BudgetUsage(spend_budget or CoordinationBudget())
        )
        answers: dict[str, str] = {}
        for sid, text in dict(clarification_answers or {}).items():
            if not isinstance(text, str) or not text.strip() or len(text) > 2000:
                raise ValidationError(f"clarification answer for {sid!r} must be 1-2000 characters")
            if sid not in {s.step_id for s in step_list}:
                raise ValidationError(f"clarification answer targets unknown step {sid!r}")
            answers[sid] = text
        stored_policy: dict[str, Any] | None = None
        stored_resolution: dict[str, Any] = {}
        if self._missions is not None and _persist:
            if resume_mission_id is not None:
                (
                    mission,
                    preloaded,
                    started,
                    restored,
                    restored_answers,
                    stored_policy,
                    stored_resolution,
                ) = self._load_mission(resume_mission_id, step_list)
                usage = _BudgetUsage(
                    spend_budget or CoordinationBudget(),
                    delegations=restored.get("delegations", 0),
                    attempts=restored.get("attempts", 0),
                )
                answers = {**restored_answers, **answers}
            else:
                mission = self._create_mission(
                    coord_id, trace_id or coord_id, step_list, decision_policy
                )
        trail: list[dict[str, Any]] = [dict(e) for e in stored_resolution.get("trail", [])]
        if resume_mission_id is not None:
            decision_policy = _resolve_resume_policy(decision_policy, stored_policy)
            stored_review = stored_resolution.get("review_policy")
            review_policy = _resolve_resume_review(
                review_policy, stored_review if isinstance(stored_review, dict) else None
            )
            if review_policy is not None and decision_policy is None:
                raise ConflictError("review policy is stored without a decision policy")
            for step in step_list:
                if (
                    step.step_id in started
                    and step.step_id not in preloaded
                    and not step.idempotent
                ):
                    preloaded[step.step_id] = _unknown_outcome(step, coord_id)
        mission_box: list[Mission | None] = [mission]
        decision_box: list[dict[str, Any] | None] = [None]
        if _decision_agent_state is None and decision_policy is not None:
            _decision_agent_state = _DecisionAgentState(decision_policy)
        ctx = _RunContext(
            coordination_id=coord_id,
            trace_id=trace_id,
            depth=depth,
            deadline=time.monotonic() + budget,
            cancel_event=cancel_event,
            usage=usage,
            approval_gate=approval_gate,
            selection_policy=selection_policy or SelectionPolicy(),
            decision_policy=(
                decision_policy
                or (_decision_agent_state.policy if _decision_agent_state is not None else None)
            ),
            decision_agents=(
                _decision_agent_state.agents if _decision_agent_state is not None else set()
            ),
            decision_agents_lock=(
                _decision_agent_state.lock
                if _decision_agent_state is not None
                else threading.RLock()
            ),
        )
        started_at = time.monotonic()
        team = self.plan_team(step_list)
        self._emit(
            EventType.COORDINATION_STARTED,
            coord_id,
            ctx.trace_id,
            {
                "supervisor_id": self.supervisor_id,
                "step_count": len(step_list),
                "depth": depth,
                "deadline_seconds": budget,
                "waves": len(team.waves),
                "width": team.width,
                "recommended_workers": team.recommended_workers,
            },
        )

        states: dict[str, _StepState] = {s.step_id: _StepState() for s in step_list}
        restored_approvals = dict((mission.state.get("approvals") or {}) if mission else {})
        restored_assignments = dict((mission.state.get("assignments") or {}) if mission else {})
        for sid, approval_id in restored_approvals.items():
            if sid in states and isinstance(approval_id, str):
                states[sid].approval_id = approval_id
        for sid, agent_id in restored_assignments.items():
            if sid in states and isinstance(agent_id, str):
                states[sid].agent_id = agent_id
        # A resumed decision must not assign a new specialist to an agent that
        # already produced a final result.  Do not claim open/waiting assignments:
        # those steps must be able to continue on their existing authorized worker.
        if ctx.needs_distinct_decision_agents():
            with ctx.decision_agents_lock:
                for result in preloaded.values():
                    if result.agent_id not in ("", "none"):
                        ctx.decision_agents.add(result.agent_id)
        results: dict[str, DelegationResult] = dict(preloaded)
        assignments: dict[str, str] = {}
        approval_ids: dict[str, str] = {}
        artifact_refs: dict[str, list[str]] = {}
        reconciliations: dict[str, str] = {}
        pending: list[DelegatedStep] = [s for s in step_list if s.step_id not in results]
        committed_keys: set[str] = set(results)
        store = self._missions

        def persist(status: str | None = None) -> None:
            """Commit state and checkpoint for the mission, if one is configured."""
            current = mission_box[0]
            if store is None or current is None:
                return
            mission_box[0] = store.commit_progress(
                current.mission_id,
                expected_version=current.version,
                state=self._mission_state(
                    step_list,
                    results,
                    started,
                    usage.snapshot(),
                    answers,
                    decision=decision_box[0],
                    assignments={
                        **assignments,
                        **{sid: st.agent_id for sid, st in states.items() if st.agent_id},
                    },
                    approvals={
                        **approval_ids,
                        **{sid: st.approval_id for sid, st in states.items() if st.approval_id},
                    },
                    artifact_refs=artifact_refs,
                    reconciliations=reconciliations,
                    decision_policy=(
                        decision_policy.to_dict() if decision_policy is not None else None
                    ),
                    resolution=(
                        {
                            "review_policy": (
                                review_policy.to_dict() if review_policy is not None else None
                            ),
                            "trail": trail,
                        }
                        if review_policy is not None or trail
                        else None
                    ),
                    dag=mission_box[0].state.get("dag") if mission_box[0] is not None else None,
                ),
                status=status,
            )
            # Emitted only after the CAS commit succeeded, so a stale write never counts.
            if status is not None:
                self._mission_transition(current.mission_id, status, trace_id=current.trace_id)

        if resume_mission_id is not None:
            self._missions_record(resume_mission_id, "resumed", {"restored_steps": len(results)})
            persist()  # record any synthesized unknown_outcome results immediately
            committed_keys = set(results)
        ready: deque[DelegatedStep] = deque()
        running: dict[concurrent.futures.Future[DelegationResult], tuple[DelegatedStep, float]] = {}
        pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=min(self._max_workers, len(step_list)),
            thread_name_prefix=f"supervisor-{coord_id}",
        )
        try:
            while True:
                progressed = False
                self._promote(pending, ready, results, ctx)
                if set(results) != committed_keys:
                    persist()
                    committed_keys = set(results)
                if ctx.cancelled() or ctx.remaining() <= 0:
                    break
                while ready and len(running) < self._max_workers:
                    step = ready.popleft()
                    if step.step_id in answers:
                        step = replace(
                            step,
                            payload={**dict(step.payload), "clarification": answers[step.step_id]},
                        )
                    step_limit = step.deadline_seconds or self.limits.max_deadline_seconds
                    step_deadline = time.monotonic() + min(step_limit, max(0.0, ctx.remaining()))
                    # Intent is durable before any worker can cause an external effect.
                    started.add(step.step_id)
                    persist()
                    ctx.artifact_inputs[step.step_id] = self._input_artifacts(step, results)
                    fut = pool.submit(self._run_step, ctx, step, states[step.step_id], executor)
                    running[fut] = (step, step_deadline)
                if not running:
                    if progressed:
                        continue  # parked steps may have unblocked dependents to mark
                    break
                next_wake = min(min(d for _, d in running.values()), ctx.deadline)
                timeout = max(0.0, next_wake - time.monotonic())
                if cancel_event is not None:
                    timeout = min(timeout, 0.05)
                done, _ = concurrent.futures.wait(
                    list(running), timeout=timeout, return_when=concurrent.futures.FIRST_COMPLETED
                )
                for fut in done:
                    step, _ = running.pop(fut)
                    results[step.step_id] = self._collect(fut, step, states[step.step_id], ctx)
                    results[step.step_id] = self._register_output(results[step.step_id], ctx)
                    if _on_step_result is not None:
                        _on_step_result(results[step.step_id])
                    if results[step.step_id].state == DelegationState.WAITING:
                        started.discard(step.step_id)
                    persist()
                    committed_keys = set(results)
                now = time.monotonic()
                for fut, (step, step_deadline) in list(running.items()):
                    if now >= step_deadline:
                        running.pop(fut)
                        fut.cancel()
                        results[step.step_id] = self._timed_out(step, states[step.step_id], ctx)
                        persist()
                        committed_keys = set(results)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        # Finalise everything that did not complete within the run's limits.
        for fut, (step, _) in list(running.items()):
            fut.cancel()
            results[step.step_id] = self._unfinished(step, states[step.step_id], ctx)
        for step in pending + list(ready):
            results[step.step_id] = self._unfinished(step, states[step.step_id], ctx)

        ordered = {s.step_id: results[s.step_id] for s in step_list}
        waiting = tuple(sid for sid, r in ordered.items() if r.state == DelegationState.WAITING)
        failed = tuple(sid for sid, r in ordered.items() if not r.succeeded)
        decision: DecisionRecord | None = None
        research_results: tuple[DelegationResult, ...] = ()
        if decision_policy is not None and not waiting:
            decision, research_results = self._decide(
                coord_id=coord_id,
                step_list=step_list,
                results=ordered,
                policy=decision_policy,
                executor=executor,
                trace_id=trace_id,
                depth=depth,
                deadline_seconds=deadline_seconds,
                cancel_event=cancel_event,
                usage=usage,
                approval_gate=approval_gate,
                review_policy=review_policy,
                selection_policy=selection_policy or SelectionPolicy(),
                trail=trail,
                commit=persist,
            )
            decision_box[0] = decision.to_dict()
            # Generated review/revision/research steps are part of this mission's waiting
            # state too.  The scheduler must park and recollect them, not fail the mission
            # while an external reviewer is still running.
            generated_waiting = [
                sid
                for entry in trail
                for field in ("results", "revisions", "research")
                for sid, data in dict(entry.get(field) or {}).items()
                if isinstance(data, Mapping) and data.get("state") == DelegationState.WAITING.value
            ]
            waiting = tuple(dict.fromkeys((*waiting, *generated_waiting)))
        if decision is None:
            succeeded = not failed
        else:
            # Partial results are explicit: failed specialists are recorded as missing
            # and only block the run when the policy requires every specialist.
            succeeded = decision.accepted and (
                not failed or not decision_policy.require_all_specialists  # type: ignore[union-attr]
            )
        report = CoordinationReport(
            supervisor_id=self.supervisor_id,
            succeeded=succeeded,
            results=ordered,
            failed_steps=failed,
            coordination_id=coord_id,
            cancelled_steps=tuple(
                sid for sid, r in ordered.items() if r.state == DelegationState.CANCELLED
            ),
            expired_steps=tuple(
                sid for sid, r in ordered.items() if r.state == DelegationState.EXPIRED
            ),
            side_effect_steps=tuple(sid for sid, r in ordered.items() if r.side_effects_possible),
            duration_seconds=round(time.monotonic() - started_at, 6),
            waiting_steps=waiting,
            decision=decision,
            research_results=research_results,
        )
        self._emit(
            EventType.COORDINATION_COMPLETED,
            coord_id,
            trace_id,
            {
                "supervisor_id": self.supervisor_id,
                "succeeded": report.succeeded,
                "step_count": len(step_list),
                "failed_count": len(failed),
                "cancelled_count": len(report.cancelled_steps),
                "expired_count": len(report.expired_steps),
                "side_effect_count": len(report.side_effect_steps),
                "duration_seconds": report.duration_seconds,
            },
        )
        # A parked mission stays ACTIVE so that resuming it later can proceed.
        # An uncertain step is not a failure: an operator must reconcile it first.
        uncertain = any(r.error_code == UNKNOWN_OUTCOME for r in report.results.values())
        persist(
            status=None
            if waiting
            else (
                MissionStatus.NEEDS_RECONCILIATION
                if uncertain
                else (MissionStatus.COMPLETED if report.succeeded else MissionStatus.FAILED)
            )
        )
        self._record_metrics(report, resumed=resume_mission_id is not None)
        with self._recent_lock:
            self._recent.append(report)
        return report

    # ----------------------------------------------------------- durability
    @staticmethod
    def _mission_state(
        step_list: Sequence[DelegatedStep],
        results: Mapping[str, DelegationResult],
        started: set[str],
        usage: Mapping[str, int] | None = None,
        answers: Mapping[str, str] | None = None,
        decision: Mapping[str, Any] | None = None,
        *,
        assignments: Mapping[str, str] | None = None,
        approvals: Mapping[str, str] | None = None,
        artifact_refs: Mapping[str, list[str]] | None = None,
        reconciliations: Mapping[str, str] | None = None,
        decision_policy: Mapping[str, Any] | None = None,
        resolution: Mapping[str, Any] | None = None,
        dag: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build checkpoint schema v2. Every field a resume needs is recorded here."""
        state: dict[str, Any] = {
            "schema_version": CURRENT_SCHEMA_VERSION,
            "step_ids": [s.step_id for s in step_list],
            "graph": {
                s.step_id: {
                    "depends_on": sorted(s.depends_on),
                    "idempotent": bool(s.idempotent),
                    "requires_approval": bool(s.requires_approval),
                    "required_capability": s.required_capability,
                }
                for s in step_list
            },
            "results": {sid: result_to_dict(r) for sid, r in results.items()},
            "started": sorted(started),
            "usage": dict(usage or {"delegations": 0, "attempts": 0}),
            "answers": dict(answers or {}),
            "assignments": dict(assignments or {}),
            "approvals": dict(approvals or {}),
            "handoffs": {},
            "artifact_refs": {k: list(v) for k, v in dict(artifact_refs or {}).items()},
            "recovery": {"reconciliations": dict(reconciliations or {})},
        }
        if decision is not None:
            state["decision"] = dict(decision)
        if decision_policy is not None:
            # The exact policy travels with the mission: a resume never depends on the
            # caller reconstructing identical settings.
            state["decision_policy"] = dict(decision_policy)
        if resolution is not None:
            # Review and resolution rounds, with every reviewer and revision result.
            state["resolution"] = dict(resolution)
        if dag is not None:
            # Durable link used by the existing mission scheduler to resume a DAG
            # review without confusing it with an external-worker mission.
            state["dag"] = dict(dag)
        return state

    def _create_mission(
        self,
        coord_id: str,
        trace_id: str,
        step_list: Sequence[DelegatedStep],
        decision_policy: DecisionPolicy | None = None,
    ) -> Mission:
        store = self._missions
        assert store is not None
        try:
            return store.create(
                trace_id=trace_id,
                state=self._mission_state(
                    step_list,
                    {},
                    set(),
                    decision_policy=(
                        decision_policy.to_dict() if decision_policy is not None else None
                    ),
                ),
                mission_id=coord_id,
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(
                "a mission with this id already exists", details={"mission_id": coord_id}
            ) from exc

    def _mission_transition(self, mission_id: str, status: str, *, trace_id: str | None) -> None:
        """Record a committed mission status change: a bounded metric and an audit event.

        The event carries ids and the status only. Step payloads and outputs never leave
        the mission store through the audit log.
        """
        self._mission_metrics.mission_status(status)
        event_by_status = {
            MissionStatus.COMPLETED: EventType.MISSION_COMPLETED,
            MissionStatus.FAILED: EventType.MISSION_FAILED,
            MissionStatus.CANCELLED: EventType.MISSION_CANCELLED,
            MissionStatus.NEEDS_RECONCILIATION: EventType.MISSION_RECONCILIATION_NEEDED,
        }
        event_type = event_by_status.get(status)
        if event_type is None or self._events is None:
            return
        self._events.emit(
            Event(
                event_type=event_type,
                aggregate_type="mission",
                aggregate_id=mission_id,
                trace_id=trace_id,
                payload={"status": status},
            )
        )

    def _missions_record(self, mission_id: str, action: str, detail: dict[str, Any]) -> None:
        store = self._missions
        if store is not None:
            store.record_recovery_event(mission_id, action=action, detail=detail)

    def _load_mission(
        self, mission_id: str, step_list: Sequence[DelegatedStep]
    ) -> tuple[
        Mission,
        dict[str, DelegationResult],
        set[str],
        dict[str, int],
        dict[str, str],
        dict[str, Any] | None,
        dict[str, Any],
    ]:
        store = self._missions
        assert store is not None
        mission = store.get(mission_id)
        if mission.status in MissionStatus.TERMINAL:
            raise ConflictError(
                "mission has already finished",
                details={"mission_id": mission_id, "status": mission.status},
            )
        if mission.status == MissionStatus.NEEDS_RECONCILIATION:
            raise ConflictError(
                "mission has an uncertain step; reconcile it before resuming",
                details={"mission_id": mission_id, "status": mission.status},
            )
        if mission.state.get("step_ids") != [s.step_id for s in step_list]:
            raise ValidationError(
                "steps do not match the stored mission",
                details={"mission_id": mission_id},
            )
        checkpoint = store.latest_checkpoint(mission_id)  # verifies checksum and schema
        if checkpoint is not None:
            store.require_fresh(checkpoint)
        state = checkpoint.payload["state"] if checkpoint is not None else mission.state
        if state.get("schema_version", 1) >= 2 and state.get("step_ids") != mission.state.get(
            "step_ids"
        ):
            raise CheckpointIntegrityError(
                "checkpoint step list differs from the mission record",
                details={"mission_id": mission_id},
            )
        # WAITING results are not final: the gate is re-checked on resume.
        # WAITING results are not final, and neither are skips caused by an uncertain
        # dependency: both are recomputed on resume.
        preloaded = {
            sid: result_from_dict(data)
            for sid, data in dict(state.get("results", {})).items()
            if data.get("state") != DelegationState.WAITING.value
            and data.get("error_code") != DEPENDENCY_UNCERTAIN
        }
        usage = {str(k): int(v) for k, v in dict(state.get("usage", {})).items()}
        answers = {str(k): str(v) for k, v in dict(state.get("answers", {})).items()}
        self._check_artifact_refs(mission_id, state)
        policy = state.get("decision_policy")
        stored_policy = dict(policy) if isinstance(policy, dict) else None
        resolution = state.get("resolution")
        stored_resolution = dict(resolution) if isinstance(resolution, dict) else {}
        return (
            mission,
            preloaded,
            set(state.get("started", [])),
            usage,
            answers,
            stored_policy,
            stored_resolution,
        )

    def _check_artifact_refs(self, mission_id: str, state: Mapping[str, Any]) -> None:
        """Fail closed when a checkpointed artifact reference no longer resolves.

        Each referenced artifact is verified (existence, and hash for its bytes). A
        missing or corrupt artifact stops the resume and is recorded, so the operator
        decides what to do instead of the mission continuing on broken lineage.
        """
        refs: dict[str, str] = {}
        for sid, data in dict(state.get("results", {})).items():
            for aid in data.get("artifact_ids", []) or []:
                refs.setdefault(aid, sid)
        if not refs:
            return
        if self._artifacts is None:
            # References without a store to verify them against: fail closed.
            raise ConflictError(
                "checkpoint references artifacts but no artifact store is configured; "
                "resume refused",
                details={"mission_id": mission_id, "artifact_count": len(refs)},
            )
        for aid, sid in refs.items():
            try:
                self._artifacts.verify(aid, actor=MemoryActor.operator())
            except (NotFoundError, ArtifactIntegrityError) as exc:
                reason = "missing" if isinstance(exc, NotFoundError) else "integrity"
                self._missions_record(
                    mission_id,
                    "artifact_reference_failed",
                    {"artifact_id": aid, "step_id": sid, "reason": reason},
                )
                raise ConflictError(
                    "a checkpointed artifact reference cannot be verified; resume refused",
                    details={"mission_id": mission_id, "artifact_id": aid, "reason": reason},
                ) from exc

    def recent_reports(self) -> tuple[CoordinationReport, ...]:
        """Bounded, in-process history of finished coordination runs (ids and outcomes)."""
        with self._recent_lock:
            return tuple(self._recent)

    def _approval_hold(
        self,
        step: DelegatedStep,
        ctx: _RunContext,
        st: _StepState,
        gate: DelegationApprovalGate | None,
    ) -> DelegationResult | None:
        """Return a held result if the step may not be dispatched now, else None."""
        if gate is None:
            return self._result(
                step,
                st,
                ctx,
                state=DelegationState.FAILED,
                code="approval_gate_missing",
                error="step requires approval but no approval gate is configured",
                side_effects=False,
            )
        outcome = gate.check(step, mission_id=ctx.coordination_id)
        if outcome.decision is GateDecision.ALLOW:
            st.approval_id = outcome.approval_id
            return None
        if outcome.decision is GateDecision.PENDING:
            return self._result(
                step,
                st,
                ctx,
                state=DelegationState.WAITING,
                code="approval_pending",
                error=outcome.reason,
                side_effects=False,
            )
        return self._result(
            step,
            st,
            ctx,
            state=DelegationState.FAILED,
            code="approval_denied",
            error=outcome.reason,
            side_effects=False,
        )

    def sync_workers(self, agent_service: Any) -> None:
        """Load workers from the agent service and authorize delegation to them.

        Agents enter the roster only through the agent service (an operator
        registration), so this is the one place a supervisor->worker route is
        granted on a default-deny bus. Hand-registering a profile in the registry
        does not grant a route. Workers never gain routes to each other.
        """
        self.registry.sync_from_agent_service(agent_service)
        if not self.bus.default_deny:
            return
        for row in self.registry.snapshot():
            self.bus.allow_route(self.supervisor_id, row["agent_id"])

    def _forget_approval_token(self, ctx: _RunContext, step: DelegatedStep, st: _StepState) -> None:
        """Invalidate the memory and persistent release capabilities after an attempt."""
        if step.requires_approval and ctx.approval_gate is not None and st.approval_id is not None:
            ctx.approval_gate.invalidate(st.approval_id)

    def _reset_approval_for_new_attempt(
        self, ctx: _RunContext, step: DelegatedStep, st: _StepState
    ) -> None:
        """Require a fresh exact binding when a started attempt moves to a new agent."""
        self._forget_approval_token(ctx, step, st)
        st.approval_committed = False
        st.approval_id = None

    def _release_approval(self, ctx: _RunContext, step: DelegatedStep, st: _StepState) -> None:
        """Undo this attempt's approval consumption: the worker reported no side effects."""
        if not (step.requires_approval and st.approval_committed):
            return
        if ctx.approval_gate is not None and st.approval_id is not None:
            try:
                ctx.approval_gate.release(st.approval_id)
            finally:
                # A release is a one-shot capability, even if expiry or a race
                # refused it.  Never leave a token that can be retried later.
                ctx.approval_gate.invalidate(st.approval_id)
        st.approval_committed = False

    # ------------------------------------------------------------ decisions
    def _expertise(self, agent_id: str) -> float:
        """Expertise weight from the profile's ``metadata["expertise"]`` (default 1.0)."""
        try:
            profile = self.registry.get(agent_id)
        except NotFoundError:
            return 1.0
        raw = profile.metadata.get("expertise", 1.0)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = float("nan")
        if not (math.isfinite(value) and value > 0):
            raise ValidationError(
                "agent expertise must be a positive number",
                details={"agent_id": agent_id},
            )
        return value

    def _outcomes(
        self, results: Mapping[str, DelegationResult], *, round_index: int
    ) -> list[SpecialistOutcome]:
        rows: list[SpecialistOutcome] = []
        for step_id, result in results.items():
            known = result.agent_id not in ("", "none")
            # Unassigned failures must not collapse into one "none" agent.
            agent = result.agent_id if known else f"unassigned:{step_id}"
            if result.succeeded and result.report is not None:
                rows.append(
                    SpecialistOutcome(
                        step_id=step_id,
                        agent_id=agent,
                        expertise=self._expertise(agent) if known else 1.0,
                        report=result.report,
                        round=round_index,
                    )
                )
                continue
            if result.succeeded:
                reason = "no_report"  # plain-text output cannot be evaluated as evidence
            else:
                reason = result.error_code or (result.state.value if result.state else "failed")
            rows.append(
                SpecialistOutcome(
                    step_id=step_id,
                    agent_id=agent,
                    expertise=self._expertise(agent) if known else 1.0,
                    missing_reason=reason,
                    round=round_index,
                )
            )
        return rows

    @staticmethod
    def _generated_field(step_id: str) -> str:
        if step_id.startswith("revise-"):
            return "revisions"
        if step_id.startswith("research-"):
            return "research"
        return "results"

    @staticmethod
    def _generated_waiting(step: DelegatedStep, coord_id: str) -> DelegationResult:
        """A durable placeholder, never a successful or usable worker result."""
        return DelegationResult(
            step_id=step.step_id,
            agent_id=step.target_agent_id or "none",
            succeeded=False,
            error="generated step has not completed",
            error_code="awaiting_result",
            attempts=0,
            state=DelegationState.WAITING,
            coordination_id=coord_id,
        )

    def _run_generated(
        self,
        *,
        steps: Sequence[DelegatedStep],
        entry: dict[str, Any],
        coord_id: str,
        executor: WorkerExecutor,
        trace_id: str | None,
        depth: int,
        deadline_seconds: float | None,
        cancel_event: threading.Event | None,
        usage: _BudgetUsage,
        approval_gate: DelegationApprovalGate | None,
        selection_policy: SelectionPolicy,
        commit: Callable[[], None],
        register: Callable[[], None] | None = None,
    ) -> dict[str, DelegationResult]:
        """Run generated steps while committing every observed result to their trail.

        The waiting placeholders are committed *before* the first worker call.  If the
        process dies during a reviewer or revision, resume sees exactly which steps are
        unfinished.  Completed results are not dispatched again on that resume.
        """
        if not steps:
            return {}
        for step in steps:
            field = self._generated_field(step.step_id)
            rows = entry.setdefault(field, {})
            rows.setdefault(
                step.step_id,
                result_to_dict(self._generated_waiting(step, coord_id)),
            )
        registered = register is None

        def register_first() -> None:
            nonlocal registered
            if not registered:
                assert register is not None
                register()
                registered = True

        if register is None:
            commit()

        def on_result(result: DelegationResult) -> None:
            register_first()
            field = self._generated_field(result.step_id)
            entry.setdefault(field, {})[result.step_id] = result_to_dict(result)
            commit()

        sub = self.coordinate(
            list(steps),
            executor,
            depth=depth,
            deadline_seconds=deadline_seconds,
            cancel_event=cancel_event,
            trace_id=trace_id,
            coordination_id=coord_id,
            approval_gate=approval_gate,
            selection_policy=selection_policy,
            _parent_usage=usage,
            _persist=False,
            _on_step_result=on_result,
        )
        # Include terminal results produced while finalising unfinished work as well as
        # the normal future-completion callback above.
        for sid, result in sub.results.items():
            field = self._generated_field(sid)
            entry.setdefault(field, {})[sid] = result_to_dict(result)
        register_first()
        commit()
        return dict(sub.results)

    def _refresh_entry(
        self,
        entry: dict[str, Any],
        *,
        coord_id: str,
        executor: WorkerExecutor,
        trace_id: str | None,
        depth: int,
        deadline_seconds: float | None,
        cancel_event: threading.Event | None,
        usage: _BudgetUsage,
        approval_gate: DelegationApprovalGate | None,
        selection_policy: SelectionPolicy,
        commit: Callable[[], None],
    ) -> bool:
        """Collect only unfinished steps from a recorded generated round."""
        if not _entry_waiting(entry, "results", "revisions", "research"):
            return False
        raw_steps = entry.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            # Older trails did not contain generated definitions.  They remain visible as
            # incomplete rather than being executed with a different, reconstructed graph.
            return False
        all_steps = [_step_from_dict(data) for data in raw_steps]
        pending: list[DelegatedStep] = []
        for step in all_steps:
            field = self._generated_field(step.step_id)
            data = dict(entry.get(field) or {}).get(step.step_id)
            if data is None or data.get("state") == DelegationState.WAITING.value:
                pending.append(step)
        if not pending:
            return False
        round_index = int(entry.get("round", 0))
        sub_coord = str(
            entry.get("coordination_id")
            or (
                f"{coord_id}-review-{round_index}"
                if entry.get("type") == "review"
                else f"{coord_id}-round-{round_index}"
            )
        )
        self._run_generated(
            steps=pending,
            entry=entry,
            coord_id=sub_coord,
            executor=executor,
            trace_id=trace_id,
            depth=depth,
            deadline_seconds=deadline_seconds,
            cancel_event=cancel_event,
            usage=usage,
            approval_gate=approval_gate,
            selection_policy=selection_policy,
            commit=commit,
        )
        return True

    def _decide(
        self,
        *,
        coord_id: str,
        step_list: Sequence[DelegatedStep],
        results: Mapping[str, DelegationResult],
        policy: DecisionPolicy,
        executor: WorkerExecutor,
        trace_id: str | None,
        depth: int,
        deadline_seconds: float | None,
        cancel_event: threading.Event | None,
        usage: _BudgetUsage,
        approval_gate: DelegationApprovalGate | None,
        review_policy: ReviewPolicy | None = None,
        selection_policy: SelectionPolicy,
        trail: list[dict[str, Any]],
        commit: Callable[[], None],
    ) -> tuple[DecisionRecord, tuple[DelegationResult, ...]]:
        """Consensus, then independent review, then bounded resolution rounds.

        Each round (revision, research, review) is appended to ``trail`` and committed
        before the next one starts. A resumed run replays recorded rounds from the trail
        instead of dispatching them again, so a restart never repeats a completed review,
        revision, or research round.
        """
        started = time.monotonic()
        by_round: dict[tuple[str, int], dict[str, Any]] = {
            (str(e["type"]), int(e["round"])): e for e in trail
        }
        steps_by_id = {s.step_id: s for s in step_list}
        # Research and review inherit the coordination's approval requirement: a step that
        # needed approval, or a policy that asks for it, cannot run without one.
        research_approval = policy.research_requires_approval or any(
            s.requires_approval for s in step_list
        )
        outcomes = self._outcomes(results, round_index=0)
        research: list[DelegationResult] = []
        # First collect any generated round that was interrupted while waiting.  Only
        # entries already present in the trail are considered, so a future review is never
        # dispatched merely because a process restarted.
        for entry in list(trail):
            self._refresh_entry(
                entry,
                coord_id=coord_id,
                executor=executor,
                trace_id=trace_id,
                depth=depth,
                deadline_seconds=deadline_seconds,
                cancel_event=cancel_event,
                usage=usage,
                approval_gate=approval_gate,
                selection_policy=selection_policy,
                commit=commit,
            )
        current = 0
        while ("round", current + 1) in by_round:  # replay recorded resolution rounds
            current += 1
            entry = by_round[("round", current)]
            outcomes += self._round_outcomes(entry, current)
            research += [result_from_dict(d) for d in dict(entry.get("research", {})).values()]
        decision = evaluate_decision(outcomes, policy, round_index=current)
        limit = (
            review_policy.max_resolution_rounds
            if review_policy is not None
            else policy.max_research_rounds
        )
        review: ReviewOutcome | None = None
        stalled = False
        while True:
            # Never make a final decision while a generated worker round is still
            # waiting.  The parent mission remains active and the scheduler parks it.
            if any(_entry_waiting(entry, "results", "revisions", "research") for entry in trail):
                break
            if review_policy is not None:
                review = self._review_round(
                    coord_id=coord_id,
                    round_index=current,
                    decision=decision,
                    outcomes=outcomes,
                    review_policy=review_policy,
                    executor=executor,
                    trace_id=trace_id,
                    depth=depth,
                    deadline_seconds=deadline_seconds,
                    cancel_event=cancel_event,
                    usage=usage,
                    approval_gate=approval_gate,
                    selection_policy=selection_policy,
                    research_approval=research_approval,
                    trail=trail,
                    by_round=by_round,
                    commit=commit,
                )
                if _entry_waiting(by_round.get(("review", current), {}), "results"):
                    break
            pending = review is not None and review.status is not ReviewStatus.APPROVED
            if decision.accepted and not pending:
                break
            if current >= limit or stalled:
                break
            if ("round", current + 1) in by_round:
                current += 1
                entry = by_round[("round", current)]
                outcomes += self._round_outcomes(entry, current)
                research += [result_from_dict(d) for d in dict(entry.get("research", {})).values()]
                decision = evaluate_decision(outcomes, policy, round_index=current)
                continue
            keys = disputed_claim_keys(decision, review)
            targets = revision_targets(keys, outcomes) if review_policy is not None else ()
            questions = research_questions(decision) if policy.research_capability else ()
            if not targets and not questions:
                break
            current += 1
            entry, changed = self._resolution_round(
                coord_id=coord_id,
                round_index=current,
                targets=targets,
                questions=questions,
                outcomes=outcomes,
                policy=policy,
                steps_by_id=steps_by_id,
                research_approval=research_approval,
                executor=executor,
                trace_id=trace_id,
                depth=depth,
                deadline_seconds=deadline_seconds,
                cancel_event=cancel_event,
                usage=usage,
                approval_gate=approval_gate,
                selection_policy=selection_policy,
                trail=trail,
                by_round=by_round,
                commit=commit,
            )
            outcomes += self._round_outcomes(entry, current)
            research += [result_from_dict(d) for d in dict(entry.get("research", {})).values()]
            decision = evaluate_decision(outcomes, policy, round_index=current)
            # Nothing new arrived (every revision refused or unchanged, no research). Another
            # round would repeat the same request, so the loop reviews this state and stops.
            stalled = not changed

        rounds = current
        waiting_in_trail = any(
            _entry_waiting(entry, "results", "revisions", "research") for entry in trail
        )
        approved = review is None or review.status is ReviewStatus.APPROVED
        escalated = not decision.accepted and (rounds > 0 or review is not None)
        extra_reasons: list[str] = []
        extra_trace: list[str] = []
        for entry in trail:
            if entry.get("type") != "round":
                continue
            for refusal in entry.get("refused", []):
                extra_trace.append(
                    f"revision refused: {refusal['agent_id']} round {entry['round']} "
                    f"({refusal['reason']})"
                )
        if rounds and not decision.accepted:
            extra_reasons.append(f"unresolved after {rounds} resolution round(s); escalated")
            extra_trace.append(f"escalate: unresolved after {rounds} round(s)")
        review_payload: dict[str, Any] | None = None
        consensus_accepted = decision.accepted
        # A waiting review/revision/research result is insufficient evidence, even if an
        # earlier round happened to produce a majority.  It can never be reported as success.
        accepted = decision.accepted and approved and not waiting_in_trail
        if review is not None:
            review_payload = review.to_dict()
            review_payload["resolution_rounds"] = rounds
            if decision.accepted and not approved:
                extra_reasons.append(
                    f"independent review {review.status.value}: " + "; ".join(review.reasons)
                )
                extra_trace.append(f"review: {review.status.value}; decision not accepted")
            self._metric("multi_agent_review_total", status=review.status.value)
        decision = replace(
            decision,
            accepted=accepted,
            consensus_accepted=consensus_accepted,
            review=review_payload,
            escalated=escalated,
            reasons=(*decision.reasons, *extra_reasons),
            trace=(*decision.trace, *extra_trace),
            decision_id=f"dec_{coord_id}",
            coordination_id=coord_id,
            trace_id=trace_id,
        )
        if self._metrics is not None:
            self._metrics.observe("multi_agent_consensus_seconds", time.monotonic() - started)
        return decision, tuple(research)

    def _round_outcomes(
        self, entry: Mapping[str, Any], round_index: int
    ) -> list[SpecialistOutcome]:
        results = {
            sid: result_from_dict(data)
            for sid, data in {
                **dict(entry.get("revisions", {})),
                **dict(entry.get("research", {})),
            }.items()
        }
        return self._outcomes(results, round_index=round_index)

    def _resolution_round(
        self,
        *,
        coord_id: str,
        round_index: int,
        targets: Sequence[RevisionTarget],
        questions: Sequence[str],
        outcomes: Sequence[SpecialistOutcome],
        policy: DecisionPolicy,
        steps_by_id: Mapping[str, DelegatedStep],
        research_approval: bool,
        executor: WorkerExecutor,
        trace_id: str | None,
        depth: int,
        deadline_seconds: float | None,
        cancel_event: threading.Event | None,
        usage: _BudgetUsage,
        approval_gate: DelegationApprovalGate | None,
        selection_policy: SelectionPolicy,
        trail: list[dict[str, Any]],
        by_round: dict[tuple[str, int], dict[str, Any]],
        commit: Callable[[], None],
    ) -> tuple[dict[str, Any], bool]:
        """Dispatch one round of targeted revisions and research. Returns (entry, changed)."""
        steps: list[DelegatedStep] = []
        refused: list[dict[str, Any]] = []
        target_rows: list[dict[str, Any]] = []
        previous: dict[str, SpecialistReport] = {}
        for target in targets:
            row = {
                "agent_id": target.agent_id,
                "step_id": target.step_id,
                "keys": list(target.keys),
            }
            target_rows.append(row)
            original = steps_by_id.get(target.step_id)
            prior = _latest_report(outcomes, target.agent_id)
            if original is None or prior is None:
                refused.append({**row, "reason": "no_prior_report"})
                continue
            if not original.idempotent:
                # A non-idempotent step may already have had an external effect. Re-running it
                # to revise its answer could repeat that effect, so the conflict is escalated.
                refused.append({**row, "reason": "revision_not_idempotent"})
                continue
            previous[target.agent_id] = prior
            steps.append(
                _revision_step(
                    original,
                    target,
                    prior,
                    round_index=round_index,
                    coord_id=coord_id,
                    requires_approval=original.requires_approval or research_approval,
                )
            )
        for index, question in enumerate(list(questions)[:MAX_RESEARCH_QUESTIONS]):
            steps.append(
                DelegatedStep(
                    step_id=f"research-r{round_index}-{index}",
                    required_capability=policy.research_capability or "",
                    payload=_research_payload(policy, question, round_index),
                    # Research is not checkpointed, so a restart re-runs it: it must be safe.
                    idempotent=True,
                    requires_approval=research_approval,
                )
            )
        entry: dict[str, Any] = {
            "type": "round",
            "round": round_index,
            "coordination_id": f"{coord_id}-round-{round_index}",
            "targets": target_rows,
            "refused": refused,
            "questions": list(questions[:MAX_RESEARCH_QUESTIONS]),
            "steps": [_step_to_dict(step) for step in steps],
            "revisions": {},
            "research": {},
        }

        def register_round() -> None:
            trail.append(entry)
            by_round[("round", round_index)] = entry

        if steps:
            self._run_generated(
                steps=steps,
                entry=entry,
                coord_id=f"{coord_id}-round-{round_index}",
                executor=executor,
                trace_id=trace_id,
                depth=depth,
                deadline_seconds=deadline_seconds,
                cancel_event=cancel_event,
                usage=usage,
                approval_gate=approval_gate,
                selection_policy=selection_policy,
                commit=commit,
                register=register_round,
            )
        else:
            # Even a round with no dispatchable targets is a durable, bounded outcome.
            register_round()
            commit()
        revisions = dict(entry.get("revisions") or {})
        research_rows = dict(entry.get("research") or {})
        changed = bool(research_rows)
        for data in revisions.values():
            result = result_from_dict(data)
            prior = previous.get(result.agent_id)
            if (
                result.succeeded
                and result.report is not None
                and prior is not None
                and result.report.to_dict() != prior.to_dict()
            ):
                changed = True
        return entry, changed

    def _review_round(
        self,
        *,
        coord_id: str,
        round_index: int,
        decision: DecisionRecord,
        outcomes: Sequence[SpecialistOutcome],
        review_policy: ReviewPolicy,
        executor: WorkerExecutor,
        trace_id: str | None,
        depth: int,
        deadline_seconds: float | None,
        cancel_event: threading.Event | None,
        usage: _BudgetUsage,
        approval_gate: DelegationApprovalGate | None,
        research_approval: bool,
        selection_policy: SelectionPolicy,
        trail: list[dict[str, Any]],
        by_round: dict[tuple[str, int], dict[str, Any]],
        commit: Callable[[], None],
    ) -> ReviewOutcome:
        """Review the current conclusion with independent reviewers, or replay a recorded round."""
        if decision.conclusion is None:
            # Nothing to approve: a review would only restate the disagreement.
            return evaluate_reviews(
                [],
                policy=review_policy,
                subject_agents=(),
                subject_sources=frozenset(),
                subject_conclusion=None,
            )
        entry = by_round.get(("review", round_index))
        if entry is None:
            supporting = _supporting_reports(decision, outcomes)
            # Reviewers are assigned separately from the specialists: the subject's own agents
            # are never eligible, and each slot gets a different reviewer where one exists.
            pool = [
                c.profile.agent_id
                for c in self.registry.select(
                    capability=review_policy.reviewer_capability,
                    exclude=sorted(supporting),
                )
            ]
            subject: dict[str, Any] = {
                "conclusion": decision.conclusion,
                "agents": sorted(supporting),
                "sources": sorted(
                    {s for report in supporting.values() for s in report.source_set()}
                ),
                "reports": [supporting[a].to_dict() for a in sorted(supporting)],
            }
            steps: list[DelegatedStep] = []
            # step_id -> {"kind": ..., "reviewer": agent or None}. A slot with no eligible
            # reviewer is recorded as missing, so it can never be filled by someone else.
            slots: dict[str, dict[str, str | None]] = {}
            review_coord = f"{coord_id}-review-{round_index}"
            for kind in review_policy.kinds:
                for slot in range(review_policy.reviewers_per_kind):
                    step_id = f"review-r{round_index}-{kind.value}-{slot}"
                    reviewer = pool[slot] if slot < len(pool) else None
                    slots[step_id] = {"kind": kind.value, "reviewer": reviewer}
                    if reviewer is None:
                        continue
                    steps.append(
                        DelegatedStep(
                            step_id=step_id,
                            required_capability=review_policy.reviewer_capability,
                            payload=_review_payload(
                                review_policy, kind, subject, review_coord, step_id
                            ),
                            # Reviewers are read-only by contract, so a repeat is harmless.
                            idempotent=True,
                            requires_approval=research_approval,
                            target_agent_id=reviewer,
                        )
                    )
            entry = {
                "type": "review",
                "round": round_index,
                "coordination_id": review_coord,
                "subject": subject,
                "slots": slots,
                "steps": [_step_to_dict(step) for step in steps],
                "results": {},
            }
            # The review round and its exact reviewer assignments are durable before the
            # first reviewer runs.  A crash can therefore resume only unfinished slots.
            trail.append(entry)
            by_round[("review", round_index)] = entry
            commit()
            if steps:
                self._run_generated(
                    steps=steps,
                    entry=entry,
                    coord_id=review_coord,
                    executor=executor,
                    trace_id=trace_id,
                    depth=depth,
                    deadline_seconds=deadline_seconds,
                    cancel_event=cancel_event,
                    usage=usage,
                    approval_gate=approval_gate,
                    selection_policy=selection_policy,
                    commit=commit,
                )
        submissions: list[ReviewSubmission] = []
        slots_by_step: dict[str, dict[str, Any]] = dict(entry["slots"])
        for step_id, slot_info in slots_by_step.items():
            kind_value = str(slot_info["kind"])
            assigned = slot_info.get("reviewer")
            data = dict(entry["results"]).get(step_id)
            result = result_from_dict(data) if data is not None else None
            report: ReviewReport | None = None
            reason: str | None = None
            agent = result.agent_id if result is not None else (assigned or "none")
            if assigned is None:
                reason = "no_reviewer_available"
            elif result is None:
                reason = "not_dispatched"
            elif not result.succeeded:
                reason = result.error_code or (result.state.value if result.state else "failed")
            else:
                report = parse_review(result.output)
                if report is None:
                    reason = "no_report"
            submissions.append(
                ReviewSubmission(
                    kind=ReviewKind(kind_value),
                    step_id=step_id,
                    reviewer_agent_id=agent
                    if agent not in ("", "none")
                    else f"unassigned:{step_id}",
                    report=report,
                    missing_reason=reason,
                )
            )
        subject = dict(entry["subject"])
        return evaluate_reviews(
            submissions,
            policy=review_policy,
            subject_agents=subject["agents"],
            subject_sources=frozenset(subject["sources"]),
            subject_conclusion=subject["conclusion"],
        )

    def _metric(self, name: str, amount: float = 1.0, **labels: str) -> None:
        if self._metrics is not None:
            self._metrics.increment(name, amount, **labels)

    def _record_metrics(self, report: CoordinationReport, resumed: bool) -> None:
        """Counters use bounded label values only (states and fixed error codes)."""
        if self._metrics is None:
            return
        self._metric(
            "multi_agent_coordinations_total", outcome="succeeded" if report.succeeded else "failed"
        )
        if resumed:
            self._metric("multi_agent_resumes_total")
        self._metrics.observe("multi_agent_coordination_seconds", report.duration_seconds)
        for result in report.results.values():
            state = result.state.value if result.state is not None else "none"
            self._metric("multi_agent_delegations_total", state=state)
            code = result.error_code
            if code == "budget_exhausted":
                self._metric("multi_agent_budget_exhausted_total")
            elif code in ("approval_pending", "approval_denied", "approval_gate_missing"):
                self._metric("multi_agent_approval_holds_total", reason=code)
            elif code == "clarification_requested":
                self._metric("multi_agent_clarifications_total")
            elif code == "unknown_outcome":
                self._metric("multi_agent_unknown_outcomes_total")
        if report.decision is not None:
            self._metric("multi_agent_decisions_total", verdict=report.decision.verdict.value)
            if report.decision.conflicts:
                self._metric(
                    "multi_agent_evidence_conflicts_total", amount=len(report.decision.conflicts)
                )
            if report.decision.partial:
                self._metric("multi_agent_partial_decisions_total")

    def _promote(
        self,
        pending: list[DelegatedStep],
        ready: deque[DelegatedStep],
        results: dict[str, DelegationResult],
        ctx: _RunContext,
    ) -> None:
        changed = True
        while changed:
            changed = False
            for step in list(pending):
                if any(dep not in results for dep in step.depends_on):
                    continue
                pending.remove(step)
                changed = True
                failed_deps = [d for d in step.depends_on if not results[d].succeeded]
                waiting_deps = [
                    d for d in failed_deps if results[d].state == DelegationState.WAITING
                ]
                if waiting_deps:
                    results[step.step_id] = DelegationResult(
                        step_id=step.step_id,
                        agent_id="none",
                        succeeded=False,
                        error=f"waiting on approval for: {waiting_deps}",
                        error_code="dependency_waiting",
                        state=DelegationState.WAITING,
                        attempts=0,
                        coordination_id=ctx.coordination_id,
                    )
                elif failed_deps:
                    # A skip caused by an uncertain outcome is not a final verdict: it is
                    # recorded as dependency_uncertain so that a reconciled dependency
                    # lets the step run on the next resume instead of staying skipped.
                    uncertain_only = all(
                        results[d].error_code in (UNKNOWN_OUTCOME, DEPENDENCY_UNCERTAIN)
                        for d in failed_deps
                    )
                    results[step.step_id] = DelegationResult(
                        step_id=step.step_id,
                        agent_id="none",
                        succeeded=False,
                        error=f"dependencies failed: {failed_deps}",
                        error_code=(
                            DEPENDENCY_UNCERTAIN if uncertain_only else "dependency_failed"
                        ),
                        state=DelegationState.FAILED,
                        attempts=0,
                        coordination_id=ctx.coordination_id,
                    )
                else:
                    ready.append(step)

    def _collect(
        self,
        fut: concurrent.futures.Future[DelegationResult],
        step: DelegatedStep,
        st: _StepState,
        ctx: _RunContext,
    ) -> DelegationResult:
        try:
            return fut.result()
        except Exception as exc:  # defensive: _run_step converts its own failures
            return self._result(
                step,
                st,
                ctx,
                state=DelegationState.FAILED,
                code="internal_error",
                error=str(exc) or type(exc).__name__,
                side_effects=st.started.is_set(),
            )

    def _timed_out(self, step: DelegatedStep, st: _StepState, ctx: _RunContext) -> DelegationResult:
        st.abandoned.set()
        started = st.started.is_set()
        return self._result(
            step,
            st,
            ctx,
            state=DelegationState.EXPIRED,
            code="worker_timeout" if started else "step_deadline_exceeded",
            error="step deadline exceeded",
            side_effects=started,
        )

    def _unfinished(
        self, step: DelegatedStep, st: _StepState, ctx: _RunContext
    ) -> DelegationResult:
        st.abandoned.set()
        started = st.started.is_set()
        if ctx.cancelled():
            return self._result(
                step,
                st,
                ctx,
                state=DelegationState.CANCELLED,
                code="cancelled_after_start" if started else "cancelled",
                error="coordination cancelled",
                side_effects=started,
            )
        return self._result(
            step,
            st,
            ctx,
            state=DelegationState.EXPIRED,
            code="worker_timeout" if started else "deadline_exceeded",
            error="coordination deadline exceeded",
            side_effects=started,
        )

    def _result(
        self,
        step: DelegatedStep,
        st: _StepState,
        ctx: _RunContext,
        *,
        state: DelegationState,
        code: str | None,
        error: str | None,
        side_effects: bool,
        output: str = "",
        verified: bool = False,
        duration: float = 0.0,
        report: SpecialistReport | None = None,
    ) -> DelegationResult:
        succeeded = state == DelegationState.SUCCEEDED
        return DelegationResult(
            step_id=step.step_id,
            agent_id=st.agent_id or "none",
            succeeded=succeeded,
            output=output,
            verified=verified,
            error=None if succeeded else error,
            attempts=st.attempts,
            state=state,
            error_code=None if succeeded else code,
            side_effects_possible=side_effects,
            coordination_id=ctx.coordination_id,
            attempted_agents=tuple(st.attempted),
            duration_seconds=round(duration, 6),
            report=report if succeeded else None,
            selections=tuple(st.selections),
            model_routes=tuple(st.model_routes),
        )

    # ------------------------------------------------------------ step execution
    def _run_step(
        self,
        ctx: _RunContext,
        step: DelegatedStep,
        st: _StepState,
        executor: WorkerExecutor,
    ) -> DelegationResult:
        try:
            return self._run_step_inner(ctx, step, st, executor)
        except Exception as exc:  # never let a worker-thread bug escape silently
            return self._result(
                step,
                st,
                ctx,
                state=DelegationState.FAILED,
                code="internal_error",
                error=str(exc) or type(exc).__name__,
                side_effects=st.started.is_set(),
            )

    def _run_step_inner(
        self,
        ctx: _RunContext,
        step: DelegatedStep,
        st: _StepState,
        executor: WorkerExecutor,
    ) -> DelegationResult:
        if not step.required_capability.strip():
            return self._result(
                step,
                st,
                ctx,
                state=DelegationState.FAILED,
                code="invalid_step",
                error="required_capability is empty",
                side_effects=False,
            )
        try:
            AgentMessage(
                sender_id=self.supervisor_id,
                recipient_id=_PROBE_RECIPIENT,
                message_type=MessageType.DELEGATION,
                payload=self._delegation_payload(step, ctx),
            )
        except (DelegationError, ValidationError) as exc:
            return self._result(
                step,
                st,
                ctx,
                state=DelegationState.FAILED,
                code="invalid_payload",
                error=str(exc),
                side_effects=False,
            )

        excluded: set[str] = set()
        last_code = "no_candidate"
        last_error = f"No healthy agent found for capability {step.required_capability!r}"
        capability = step.required_capability
        while st.attempts < self.limits.max_attempts_per_step:
            if ctx.cancelled():
                return self._result(
                    step,
                    st,
                    ctx,
                    state=DelegationState.CANCELLED,
                    code="cancelled",
                    error="coordination cancelled",
                    side_effects=False,
                )
            if ctx.remaining() <= 0 or st.abandoned.is_set():
                return self._result(
                    step,
                    st,
                    ctx,
                    state=DelegationState.EXPIRED,
                    code="deadline_exceeded",
                    error="coordination deadline exceeded",
                    side_effects=False,
                )
            # Decision specialists are identities, not steps: if two steps can
            # sequentially reuse one agent, the decision layer must collapse them
            # to one vote.  Claim agents before execution so that cannot happen
            # accidentally when a fast worker finishes before the next step starts.
            ctx.exclude_decision_agents(excluded)
            candidates = self.registry.select(
                capability=capability,
                tool=step.required_tool,
                role=step.required_role,
                exclude=sorted(excluded),
            )
            if step.target_agent_id is not None:
                candidates = [c for c in candidates if c.profile.agent_id == step.target_agent_id]
            rows: list[tuple[str, str | None]] = []
            for inv_agent, inv_reason in self.registry.inventory(
                capability=capability, tool=step.required_tool, role=step.required_role
            ):
                if inv_reason is None and inv_agent in excluded:
                    inv_reason = "failed_this_step"
                elif inv_reason is None and step.target_agent_id not in (None, inv_agent):
                    inv_reason = "not_target_agent"
                rows.append((inv_agent, inv_reason))
            decision = choose_team(
                step_id=step.step_id,
                capability=capability,
                tool=step.required_tool,
                candidates=candidates,
                inventory=rows,
                policy=ctx.selection_policy,
                assistant=None if step.requires_approval else self._assistant,
                attribution={
                    "mission_id": ctx.coordination_id,
                    "supervisor_id": self.supervisor_id,
                    "role": step.required_role or "",
                },
            )
            st.selections.append(decision.to_dict())
            if not decision.ordered_ids:
                if step.requires_approval:
                    # Preserve the durable operator workflow even before a worker is
                    # registered.  This placeholder can never be consumed for execution:
                    # the concrete-recipient check below requires a new exact binding.
                    if ctx.approval_gate is None:
                        return self._result(
                            step,
                            st,
                            ctx,
                            state=DelegationState.FAILED,
                            code="approval_gate_missing",
                            error="step requires approval but no approval gate is configured",
                            side_effects=False,
                        )
                    placeholder = ctx.approval_gate.check(step, mission_id=ctx.coordination_id)
                    st.approval_id = placeholder.approval_id or st.approval_id
                    if placeholder.decision is GateDecision.PENDING:
                        return self._result(
                            step,
                            st,
                            ctx,
                            state=DelegationState.WAITING,
                            code="approval_pending",
                            error=placeholder.reason,
                            side_effects=False,
                        )
                    if placeholder.decision is GateDecision.DENIED:
                        return self._result(
                            step,
                            st,
                            ctx,
                            state=DelegationState.FAILED,
                            code="approval_denied",
                            error=placeholder.reason,
                            side_effects=False,
                        )
                code, message = last_code, last_error
                if capability != step.required_capability:
                    code = "no_candidate"
                    message = f"No healthy agent found for handoff capability {capability!r}"
                return self._result(
                    step,
                    st,
                    ctx,
                    state=DelegationState.FAILED,
                    code=code,
                    error=message,
                    side_effects=st.started.is_set(),
                )
            agent_id = self.registry.reserve_any(
                list(decision.ordered_ids), timeout=max(0.0, ctx.remaining())
            )
            if agent_id is not None and not ctx.claim_decision_agent(agent_id):
                # Another step claimed the agent after selection but before this
                # reservation.  Release the capacity slot and reselect with the
                # new exclusion; never execute a duplicate specialist.
                self.registry.release(agent_id)
                excluded.add(agent_id)
                continue
            if agent_id is None:
                if ctx.remaining() <= 0:
                    return self._result(
                        step,
                        st,
                        ctx,
                        state=DelegationState.EXPIRED,
                        code="deadline_exceeded",
                        error="timed out waiting for worker capacity",
                        side_effects=False,
                    )
                return self._result(
                    step,
                    st,
                    ctx,
                    state=DelegationState.FAILED,
                    code="capacity_exhausted",
                    error="no worker capacity became available",
                    side_effects=False,
                )
            if ctx.usage is not None:
                exhausted = ctx.usage.spend(first_attempt=st.attempts == 0)
                if exhausted is not None:
                    self.registry.release(agent_id)
                    return self._result(
                        step,
                        st,
                        ctx,
                        state=DelegationState.FAILED,
                        code="budget_exhausted",
                        error=f"coordination budget exhausted: {exhausted}",
                        side_effects=st.started.is_set(),
                    )
            st.attempts += 1
            st.agent_id = agent_id
            st.attempted.append(agent_id)
            outcome = self._attempt(ctx, step, st, agent_id, excluded, executor)
            if outcome.final is not None:
                return outcome.final
            if st.handoff_to is not None:
                self._metric("multi_agent_handoffs_total")
                capability = st.handoff_to  # the next attempt goes to the requested capability
                st.handoff_to = None
            last_code = outcome.code or last_code
            last_error = outcome.error or last_error
        return self._result(
            step,
            st,
            ctx,
            state=DelegationState.FAILED,
            code="attempts_exhausted",
            error=f"{last_code}: {last_error}",
            side_effects=st.started.is_set(),
        )

    def _attempt(
        self,
        ctx: _RunContext,
        step: DelegatedStep,
        st: _StepState,
        agent_id: str,
        excluded: set[str],
        executor: WorkerExecutor,
    ) -> _Attempt:
        """One reserved attempt.  The capacity slot is always released in ``finally``."""
        if st.approval_committed and st.attempts > 1:
            # A consumed approval is single-use and bound to the prior recipient
            # and payload.  Once an attempt has started, a retry is a new invocation;
            # never carry its commit flag across the failover boundary.
            self._reset_approval_for_new_attempt(ctx, step, st)
        try:
            candidate = self.registry.get(agent_id)
            route: StepRoute | None = None
            if step.model_policy is not None:
                if self._model_router is None:
                    excluded.add(agent_id)
                    return _Attempt(
                        code="no_compatible_provider", error="no model router configured"
                    )
                try:
                    route = route_step(
                        self._model_router,
                        step_id=step.step_id,
                        agent_id=agent_id,
                        attempt=st.attempts,
                        policy=StepModelPolicy.from_dict(step.model_policy),
                        agent_provider=_optional_str(candidate.metadata.get("preferred_provider")),
                        agent_model=_optional_str(candidate.metadata.get("preferred_model")),
                        content=json.dumps(dict(step.payload), default=str, sort_keys=True),
                    )
                except NoCompatibleProviderError as exc:
                    # Pre-execution: nothing has been sent to a worker, so failover is safe.
                    # The reservation is released once, in the ``finally`` below.
                    excluded.add(agent_id)
                    st.model_routes.append(
                        {
                            "step_id": step.step_id,
                            "agent_id": agent_id,
                            "attempt": st.attempts,
                            "outcome": "refused",
                            "code": exc.code,
                            "error": str(exc),
                        }
                    )
                    return _Attempt(code=exc.code, error=str(exc))
                st.model_routes.append(route.to_dict())
            record = DelegationRecord(
                delegation_id=f"dlg_{uuid.uuid4().hex[:12]}",
                coordination_id=ctx.coordination_id,
                step_id=step.step_id,
                agent_id=agent_id,
                attempt=st.attempts,
            )
            self._transition(record, DelegationState.READY, ctx)
            self._transition(record, DelegationState.ASSIGNED, ctx)

            # ---- Phase A: pre-execution.  Policy validation is local.  A durable
            # executor opens its assignment instead of sending a second bus message;
            # an in-process executor receives its first worker-visible message only
            # after the exact approval has been consumed.
            try:
                self.policy.validate_delegation(candidate, depth=ctx.depth)
            except DelegationError as exc:
                return self._failover(record, ctx, excluded, agent_id, "policy_denied", str(exc))

            durable = bool(getattr(executor, "durable_dispatch", False))
            if (
                step.requires_approval
                and not st.approval_committed
                and not _already_dispatched(executor, step.step_id)
                and not _runtime_owns_approval(executor, step)
            ):
                if ctx.approval_gate is None:
                    self._transition(
                        record, DelegationState.FAILED, ctx, code="approval_gate_missing"
                    )
                    return _Attempt(
                        final=self._result(
                            step,
                            st,
                            ctx,
                            state=DelegationState.FAILED,
                            code="approval_gate_missing",
                            error="step requires approval but no approval gate is configured",
                            side_effects=False,
                        )
                    )
                attempt_payload = dict(self._executor_payload(step, ctx, route=route))
                binding = ctx.approval_gate.binding_for(
                    step,
                    mission_id=ctx.coordination_id,
                    agent_id=agent_id,
                    tool_name=step.required_tool,
                    arguments=attempt_payload,
                )
                outcome = ctx.approval_gate.check(
                    step,
                    mission_id=ctx.coordination_id,
                    agent_id=agent_id,
                    tool_name=step.required_tool,
                    arguments=attempt_payload,
                )
                st.approval_id = outcome.approval_id or st.approval_id
                if outcome.decision is GateDecision.PENDING:
                    return _Attempt(
                        final=self._result(
                            step,
                            st,
                            ctx,
                            state=DelegationState.WAITING,
                            code="approval_pending",
                            error=outcome.reason,
                            side_effects=False,
                        )
                    )
                if outcome.decision is not GateDecision.ALLOW:
                    self._transition(record, DelegationState.FAILED, ctx, code="approval_denied")
                    return _Attempt(
                        final=self._result(
                            step,
                            st,
                            ctx,
                            state=DelegationState.FAILED,
                            code="approval_denied",
                            error=outcome.reason,
                            side_effects=False,
                        )
                    )
                committed = ctx.approval_gate.commit(
                    st.approval_id,
                    step=step,
                    mission_id=ctx.coordination_id,
                    agent_id=agent_id,
                    tool_name=step.required_tool,
                    arguments=attempt_payload,
                )
                if committed.decision is not GateDecision.ALLOW or not committed.commit_token:
                    self._transition(record, DelegationState.FAILED, ctx, code="approval_denied")
                    return _Attempt(
                        final=self._result(
                            step,
                            st,
                            ctx,
                            state=DelegationState.FAILED,
                            code="approval_denied",
                            error=committed.reason,
                            side_effects=False,
                        )
                    )
                st.approval_committed = True
                set_commit = getattr(executor, "set_approval_commit", None)
                if callable(set_commit):
                    set_commit(
                        step.step_id,
                        agent_id,
                        approval_id=st.approval_id,
                        consumption_token=committed.commit_token,
                        binding=binding,
                    )

            reply = None
            if not durable:
                try:
                    reply = self.bus.send(self._delegation_message(step, ctx, record, candidate))
                except DelegationError as exc:
                    self._release_approval(ctx, step, st)
                    return self._failover(
                        record, ctx, excluded, agent_id, "policy_denied", str(exc)
                    )
            if reply is not None and reply.message_type == MessageType.REJECTION:
                reason = str(reply.payload.get("reason") or "rejected by worker")[:200]
                self._release_approval(ctx, step, st)
                self._transition(record, DelegationState.REJECTED, ctx, code="rejected")
                excluded.add(agent_id)
                return _Attempt(code="rejected", error=reason)
            self._transition(record, DelegationState.ACCEPTED, ctx)
            if ctx.cancelled() or st.abandoned.is_set():
                self._release_approval(ctx, step, st)
                self._transition(record, DelegationState.CANCELLED, ctx, code="cancelled")
                return _Attempt(
                    final=self._result(
                        step,
                        st,
                        ctx,
                        state=DelegationState.CANCELLED,
                        code="cancelled",
                        error="coordination cancelled before execution",
                        side_effects=False,
                    )
                )

            # ---- Phase B: execution.  From here on, external effects are possible.
            # Durable dispatchers may need to register supervisor-generated review,
            # revision, and research steps before the first assignment is opened.
            register_step = getattr(executor, "register_step", None)
            if register_step is not None:
                register_step(step)
            self._transition(record, DelegationState.RUNNING, ctx)
            record.side_effects_possible = True
            st.started.set()
            t0 = time.monotonic()
            report: SpecialistReport | None = None
            try:
                # Read access is granted before the worker is started, and it expires with the
                # mission. A grant that fails never reaches the worker.
                self._share_artifacts(
                    ctx.artifact_inputs.get(step.step_id, ()),
                    agent_id,
                    scope_id=ctx.coordination_id,
                )
                report, output = _split_output(
                    executor(
                        candidate, step.step_id, self._executor_payload(step, ctx, route=route)
                    )
                )
            except _ArtifactGrantError as exc:
                record.side_effects_possible = False
                self._release_approval(ctx, step, st)
                self._transition(record, DelegationState.FAILED, ctx, code="artifact_unavailable")
                excluded.add(agent_id)
                st.started.clear()
                return _Attempt(code="artifact_unavailable", error=str(exc))
            except PreExecutionError as exc:
                record.side_effects_possible = False
                self._release_approval(ctx, step, st)
                if not st.abandoned.is_set():
                    self.registry.record_failure(agent_id)
                self._transition(record, DelegationState.FAILED, ctx, code="worker_unavailable")
                excluded.add(agent_id)
                st.started.clear()
                return _Attempt(code="worker_unavailable", error=str(exc))
            except ClarificationRequested as exc:
                # Parked before any side effect: no failover, answer comes on resume.
                record.side_effects_possible = False
                self._release_approval(ctx, step, st)
                self._transition(record, DelegationState.WAITING, ctx, code="clarification")
                st.started.clear()
                return _Attempt(
                    final=self._result(
                        step,
                        st,
                        ctx,
                        state=DelegationState.WAITING,
                        code="clarification_requested",
                        error=exc.question,
                        side_effects=False,
                    )
                )
            except AwaitingWorker as exc:
                # External worker owns the step now. Park durably; no failover, no retry here.
                # The approval (if any) stays consumed: the assignment is the authorisation.
                record.side_effects_possible = False
                self._transition(record, DelegationState.WAITING, ctx, code=exc.code)
                st.started.clear()
                return _Attempt(
                    final=self._result(
                        step,
                        st,
                        ctx,
                        state=DelegationState.WAITING,
                        code=exc.code,
                        error=f"awaiting worker {exc.agent_id}",
                        side_effects=False,
                    )
                )
            except HandoffRequested as exc:
                record.side_effects_possible = False
                self._release_approval(ctx, step, st)
                self._transition(record, DelegationState.FAILED, ctx, code="handoff")
                excluded.add(agent_id)
                st.started.clear()
                st.handoff_to = exc.capability
                return _Attempt(code="handoff", error=exc.reason or f"handoff to {exc.capability}")
            except TerminalDelegationError as exc:
                return self._terminal(
                    record,
                    step,
                    st,
                    ctx,
                    agent_id,
                    getattr(exc, "code", "worker_terminal"),
                    str(exc),
                )
            except WorkerCrashedError as exc:
                # The worker died mid-step: its effects are unknown. Only an idempotent
                # step may be tried elsewhere, under the same idempotency key.
                if not step.idempotent:
                    return self._terminal(
                        record,
                        step,
                        st,
                        ctx,
                        agent_id,
                        UNKNOWN_OUTCOME,
                        str(exc) or "worker crashed",
                    )
                self._transition(record, DelegationState.FAILED, ctx, code="worker_crashed")
                excluded.add(agent_id)
                st.started.clear()
                return _Attempt(code="worker_crashed", error=str(exc) or "worker crashed")
            except Exception as exc:
                # Unclassified: the worker may have acted.  Never fail over.
                return self._terminal(
                    record,
                    step,
                    st,
                    ctx,
                    agent_id,
                    "worker_error",
                    str(exc) or type(exc).__name__,
                )
            latency = time.monotonic() - t0

            # ---- Phase C: verification.
            verified, reason = self._verify(step, output)
            if self.policy.require_result_verification:
                self.registry.record_verification(agent_id, passed=verified)
            if not verified:
                self._emit(
                    EventType.DELEGATION_VERIFICATION_FAILED,
                    record.delegation_id,
                    ctx.trace_id,
                    {
                        "coordination_id": ctx.coordination_id,
                        "step_id": step.step_id,
                        "agent_id": agent_id,
                        "reason_code": "verification_failed",
                    },
                )
                self._transition(record, DelegationState.FAILED, ctx, code="verification_failed")
                if step.idempotent and st.attempts < self.limits.max_attempts_per_step:
                    excluded.add(agent_id)
                    self._reassigned(ctx, step, agent_id, "verification_failed")
                    return _Attempt(code="verification_failed", error=reason)
                return _Attempt(
                    final=self._result(
                        step,
                        st,
                        ctx,
                        state=DelegationState.FAILED,
                        code="verification_failed",
                        error=reason,
                        side_effects=True,
                        output="",
                        verified=False,
                    )
                )

            self._transition(record, DelegationState.SUCCEEDED, ctx)
            if not st.abandoned.is_set():
                self.registry.record_success(agent_id, latency_seconds=latency)
            return _Attempt(
                final=self._result(
                    step,
                    st,
                    ctx,
                    state=DelegationState.SUCCEEDED,
                    code=None,
                    error=None,
                    side_effects=True,
                    output=output,
                    verified=True,
                    duration=latency,
                    report=report,
                )
            )
        finally:
            try:
                # Every attempt ends its release capability.  Pre-execution
                # failures release explicitly above; all other outcomes must leave
                # the consumed approval consumed, even for an in-process executor.
                self._forget_approval_token(ctx, step, st)
            finally:
                self.registry.release(agent_id)

    def _verify(self, step: DelegatedStep, output: object) -> tuple[bool, str]:
        if not self.policy.require_result_verification:
            return True, ""
        try:
            legacy_ok = bool(self.verifier(step.step_id, output))  # type: ignore[arg-type]
        except Exception as exc:
            return False, f"verifier raised: {exc}"
        if not legacy_ok:
            return False, "verifier rejected output"
        contract = step.output_contract or DEFAULT_OUTPUT_CONTRACT
        reason = contract.check(output)
        if reason is not None:
            return False, reason
        return True, ""

    def _failover(
        self,
        record: DelegationRecord,
        ctx: _RunContext,
        excluded: set[str],
        agent_id: str,
        code: str,
        error: str,
    ) -> _Attempt:
        self._transition(record, DelegationState.FAILED, ctx, code=code)
        excluded.add(agent_id)
        return _Attempt(code=code, error=error)

    def _terminal(
        self,
        record: DelegationRecord,
        step: DelegatedStep,
        st: _StepState,
        ctx: _RunContext,
        agent_id: str,
        code: str,
        error: str,
    ) -> _Attempt:
        record.side_effects_possible = True
        if not st.abandoned.is_set():
            self.registry.record_failure(agent_id)
        self._transition(record, DelegationState.FAILED, ctx, code=code)
        return _Attempt(
            final=self._result(
                step,
                st,
                ctx,
                state=DelegationState.FAILED,
                code=code,
                error=error,
                side_effects=True,
            )
        )

    def _reassigned(
        self, ctx: _RunContext, step: DelegatedStep, from_agent: str, reason: str
    ) -> None:
        self._emit(
            EventType.DELEGATION_REASSIGNED,
            ctx.coordination_id,
            ctx.trace_id,
            {"step_id": step.step_id, "from_agent_id": from_agent, "reason_code": reason},
        )

    # ------------------------------------------------------------ messaging / events
    def _delegation_payload(self, step: DelegatedStep, ctx: _RunContext) -> dict[str, Any]:
        # Framework keys come last so a step payload cannot spoof routing identity.
        payload: dict[str, Any] = {
            **dict(step.payload),
            "step_id": step.step_id,
            "capability": step.required_capability,
            "coordination_id": ctx.coordination_id,
        }
        refs = ctx.artifact_inputs.get(step.step_id, ())
        if refs:
            # References only. The worker reads each one through the store, which checks access.
            payload["artifact_refs"] = list(refs)
        return payload

    def _executor_payload(
        self, step: DelegatedStep, ctx: _RunContext, route: StepRoute | None = None
    ) -> Mapping[str, Any]:
        """The step payload, plus ``artifact_refs``/``model_route`` only when present."""
        extra: dict[str, Any] = {}
        refs = ctx.artifact_inputs.get(step.step_id, ())
        if refs:
            extra["artifact_refs"] = list(refs)
        if route is not None:
            # The planned model for this attempt. model_executor reads it; built-in tools ignore it.
            extra["model_route"] = route.to_dict()
        if step.idempotent:
            # Same key on every attempt, failover and restart, so the worker can dedupe.
            extra["idempotency_key"] = idempotency_key(ctx.coordination_id, step.step_id)
        if not extra:
            return step.payload
        return {**dict(step.payload), **extra}

    # ------------------------------------------------------------ artifacts
    def _input_artifacts(
        self, step: DelegatedStep, results: Mapping[str, DelegationResult]
    ) -> tuple[str, ...]:
        """Artifact ids produced by this step's completed dependencies."""
        if self._artifacts is None:
            return ()
        refs: list[str] = []
        for dep in step.depends_on:
            dep_result = results.get(dep)
            if dep_result is not None and dep_result.succeeded:
                refs.extend(dep_result.artifact_ids)
        return tuple(dict.fromkeys(refs))

    def _register_output(self, result: DelegationResult, ctx: _RunContext) -> DelegationResult:
        """Store a successful step's output as an artifact and attach its reference.

        The artifact is pinned to the coordination, so it survives retention while the
        result that references it exists. If the output cannot be stored (too large,
        or the store refuses it), no artifact is fabricated: the output stays inline.
        """
        if self._artifacts is None or not result.succeeded or not result.output:
            return result
        try:
            record = self._artifacts.put(
                mission_id=ctx.coordination_id,
                content=result.output.encode("utf-8"),
                media_type="text/plain",
                produced_by=result.agent_id,
                name=result.step_id,
                task_id=result.step_id,
            )
            self._artifacts.pin(
                record.artifact_id,
                holder_kind="coordination",
                holder_id=ctx.coordination_id,
                actor=MemoryActor.operator(),
            )
        except ValidationError:
            return result
        return replace(result, artifact_ids=(*result.artifact_ids, record.artifact_id))

    def _share_artifacts(self, refs: Sequence[str], agent_id: str, *, scope_id: str) -> None:
        """Grant the chosen worker temporary read access to its inputs, scoped to the run.

        Failure rejects this candidate. The grant expires after the configured TTL and is
        revoked when the scope (the mission) ends.
        """
        if self._artifacts is None or not refs:
            return
        try:
            self._artifacts.share_for_dispatch(
                list(refs),
                agent_id=agent_id,
                scope_id=scope_id,
                ttl_seconds=self._grant_ttl,
            )
        except (NotFoundError, PermissionDeniedError, ConflictError, ValidationError) as exc:
            raise _ArtifactGrantError(
                "an input artifact is unavailable to this worker",
                details={"agent_id": agent_id},
            ) from exc

    def _delegation_message(
        self,
        step: DelegatedStep,
        ctx: _RunContext,
        record: DelegationRecord,
        candidate: AgentProfile,
    ) -> AgentMessage:
        self._share_artifacts(
            ctx.artifact_inputs.get(step.step_id, ()),
            candidate.agent_id,
            scope_id=ctx.coordination_id,
        )
        payload = self._delegation_payload(step, ctx)
        payload["delegation_id"] = record.delegation_id
        return AgentMessage(
            sender_id=self.supervisor_id,
            recipient_id=candidate.agent_id,
            message_type=MessageType.DELEGATION,
            payload=payload,
            correlation_id=record.delegation_id,
            trace_id=ctx.trace_id,
        )

    def _transition(
        self,
        record: DelegationRecord,
        state: DelegationState,
        ctx: _RunContext,
        *,
        code: str | None = None,
    ) -> None:
        record.transition(state)
        if code is not None:
            record.error_code = code
        self._emit(
            EventType.DELEGATION_STATE_CHANGED,
            record.delegation_id,
            ctx.trace_id,
            {
                "coordination_id": record.coordination_id,
                "step_id": record.step_id,
                "agent_id": record.agent_id,
                "attempt": record.attempt,
                "state": state.value,
                "error_code": code,
                "terminal": is_terminal_state(state),
            },
        )

    def _emit(
        self,
        event_type: str,
        aggregate_id: str,
        trace_id: str | None,
        payload: dict[str, Any],
    ) -> None:
        if self._events is None:
            return
        self._events.emit(
            Event(
                event_type=event_type,
                aggregate_type="coordination",
                aggregate_id=aggregate_id,
                trace_id=trace_id,
                payload=payload,
            )
        )

    # ------------------------------------------------------------ runtime integration
    def coordinate_runtime(
        self,
        steps: Sequence[DelegatedStep],
        *,
        agent_service: Any,
        session_service: Any,
        task_service: Any,
        runtime: Any,
        depth: int = 1,
        deadline_seconds: float | None = None,
        cancel_event: threading.Event | None = None,
        trace_id: str | None = None,
        coordination_id: str | None = None,
        budget_ledger: Any | None = None,
        decision_policy: DecisionPolicy | None = None,
        review_policy: ReviewPolicy | None = None,
        selection_policy: SelectionPolicy | None = None,
        approval_gate: DelegationApprovalGate | None = None,
        resume_mission_id: str | None = None,
    ) -> CoordinationReport:
        """Delegate steps through canonical AgentService, TaskService, and SequentialRuntime.

        When ``budget_ledger`` is given the Supervisor checks the supervisor and
        coordination budget scopes before delegating anything.  If one is exhausted,
        no step runs, no model is called, and the report carries a structured
        ``budget_exhaustion`` explanation.  Each step is checked again just before
        it runs, so a budget that runs out mid-coordination also stops the next step.

        Failover boundaries:

        * Before ``runtime.execute`` is called, any failure is a ``PreExecutionError``
          (no task has run), so another worker may be tried.
        * Once the task has been handed to the runtime, every outcome other than
          ``SUCCEEDED`` is terminal for that step.
        """
        from ..models import TaskStatus

        self.sync_workers(agent_service)
        coord_id = resume_mission_id or coordination_id or f"coord_{uuid.uuid4().hex[:12]}"
        budget_scopes = _supervisor_budget_scopes(self.supervisor_id, coord_id)
        if budget_ledger is not None:
            exhaustion = budget_ledger.check_admission(budget_scopes)
            if exhaustion is not None:
                return CoordinationReport(
                    supervisor_id=self.supervisor_id,
                    succeeded=False,
                    results={},
                    failed_steps=tuple(step.step_id for step in steps),
                    coordination_id=coord_id,
                    budget_exhaustion=_budget_exhaustion_explanation(
                        exhaustion, budget_scopes, [step.step_id for step in steps]
                    ),
                )

        def _runtime_executor(
            profile: AgentProfile, step_id: str, payload: Mapping[str, Any]
        ) -> Any:
            tool_name = str(payload.get("tool") or "").strip()
            if not tool_name:
                raise PreExecutionError(
                    f"Delegated step {step_id!r} must declare 'tool' in payload"
                )
            try:
                ag = agent_service.get(profile.agent_id)
            except Exception as exc:
                raise PreExecutionError(f"agent {profile.agent_id!r} unavailable") from exc
            if tool_name not in ag.allowed_tools:
                raise PreExecutionError(
                    f"Agent {profile.agent_id!r} is not authorized to execute tool {tool_name!r}"
                )
            arguments = dict(payload.get("arguments") or {})
            invocation = {
                "coordination_id": coord_id,
                "step_id": step_id,
                "agent_id": profile.agent_id,
                "tool": tool_name,
                "arguments": arguments,
            }
            invocation_hash = hashlib.sha256(
                json.dumps(invocation, sort_keys=True, separators=(",", ":"), default=str).encode()
            ).hexdigest()
            task_id = f"tsk_coord_{invocation_hash[:24]}"
            try:
                try:
                    task = task_service.get(task_id)
                except NotFoundError:
                    session = session_service.create(
                        agent_id=profile.agent_id,
                        title=f"delegated:{step_id}",
                        metadata={
                            "supervisor_id": self.supervisor_id,
                            "step_id": step_id,
                            "coordination_id": coord_id,
                        },
                    )
                    task_metadata: dict[str, Any] = {
                        "supervisor_id": self.supervisor_id,
                        "delegated_step_id": step_id,
                        "coordination_id": coord_id,
                        "invocation_sha256": invocation_hash,
                    }
                    if isinstance(payload.get("model_route"), dict):
                        task_metadata["model_route"] = dict(payload["model_route"])
                    task = task_service.create(
                        agent_id=profile.agent_id,
                        session_id=session.id,
                        title=f"Delegated step {step_id}",
                        input={
                            "steps": [{"id": step_id, "tool": tool_name, "arguments": arguments}]
                        },
                        metadata=task_metadata,
                        task_id=task_id,
                    )
                    task_service.enqueue(task.id)
                if (
                    task.agent_id != profile.agent_id
                    or task.metadata.get("coordination_id") != coord_id
                    or task.metadata.get("delegated_step_id") != step_id
                    or task.metadata.get("invocation_sha256") != invocation_hash
                ):
                    raise PreExecutionError(
                        "delegated task identity does not match the requested invocation"
                    )
            except PreExecutionError:
                raise
            except Exception as exc:
                raise PreExecutionError(f"could not materialise delegated task: {exc}") from exc

            if budget_ledger is not None:
                # Re-check before the task can run; the router's reservation is the
                # authority, this gate keeps the Supervisor from starting work it knows
                # cannot be paid for.  Nothing has run yet, so this is pre-execution.
                exhaustion = budget_ledger.check_admission(budget_scopes)
                if exhaustion is not None:
                    raise PreExecutionError(
                        "budget exhausted for "
                        f"{exhaustion.get('scope_key')} ({exhaustion.get('dimension')}); "
                        "no model call was made"
                    )

            # Point of no return: the task exists and may run.  A completed deterministic
            # task is replayed from its checkpoint; a waiting task is resumed after its
            # canonical approval decision rather than materialized again.
            if task.status in (
                TaskStatus.SUCCEEDED,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
                TaskStatus.TIMED_OUT,
            ):
                if task.status is not TaskStatus.SUCCEEDED:
                    raise TerminalDelegationError(
                        f"Delegated task {task.id} ended with status {task.status.value}"
                    )
                executed = task
            else:
                try:
                    executed = runtime.execute(task.id).task
                except Exception as exc:
                    raise TerminalDelegationError(
                        f"delegated task {task.id} raised during execution: {exc}"
                    ) from exc
                if executed.status is TaskStatus.WAITING_APPROVAL:
                    raise AwaitingWorker(profile.agent_id, "approval_pending")
                if executed.status is not TaskStatus.SUCCEEDED:
                    raise TerminalDelegationError(
                        f"Delegated task {task.id} ended with status {executed.status.value}"
                    )
            # A structured specialist report is evidence; anything else stays plain text.
            result = executed.result
            candidates: list[object] = [result]
            if isinstance(result, dict) and isinstance(result.get("outputs"), list):
                candidates = [result["outputs"][0]] if result["outputs"] else []
            for candidate_value in candidates:
                report = parse_report(candidate_value)
                if report is not None:
                    return report
                review = parse_review(candidate_value)
                if review is not None:
                    # Reviews travel as JSON text, so they persist with the step result.
                    return json.dumps(review.to_dict(), sort_keys=True)
            return str(executed.result or "succeeded")

        return self.coordinate(
            steps,
            _runtime_executor,
            depth=depth,
            deadline_seconds=deadline_seconds,
            cancel_event=cancel_event,
            trace_id=trace_id,
            coordination_id=coord_id,
            decision_policy=decision_policy,
            review_policy=review_policy,
            selection_policy=selection_policy,
            approval_gate=approval_gate,
            resume_mission_id=resume_mission_id,
        )
