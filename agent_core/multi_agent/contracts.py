"""Typed contracts, lifecycle states, and delegation policies for Multi-Agent Coordination.

Everything in this module is pure data plus validation.  No I/O, no threads.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from ..errors import DelegationError, ValidationError


class AgentRole(StrEnum):
    SUPERVISOR = "supervisor"
    PLANNER = "planner"
    RESEARCHER = "researcher"
    ANALYST = "analyst"
    ARCHITECT = "architect"
    DEVELOPER = "developer"
    CODE_REVIEWER = "code_reviewer"
    TESTER = "tester"
    DEBUGGER = "debugger"
    DOCUMENTATION = "documentation"
    SECURITY_REVIEWER = "security_reviewer"
    DATA_ANALYST = "data_analyst"
    EXECUTOR = "executor"
    VERIFIER = "verifier"
    SPECIALIST = "specialist"


class MessageType(StrEnum):
    # Original message types (kept stable for existing callers).
    TASK_REQUEST = "task_request"
    TASK_RESULT = "task_result"
    DELEGATION = "delegation"
    STATUS_UPDATE = "status_update"
    VERIFICATION = "verification"
    ERROR = "error"
    # Coordination protocol additions.
    ACCEPTANCE = "acceptance"
    REJECTION = "rejection"
    PROGRESS = "progress"
    CLARIFICATION_REQUEST = "clarification_request"
    CANCELLATION = "cancellation"
    HANDOFF = "handoff"
    COORDINATION = "coordination"
    # Peer collaboration. Carried only inside a conversation, never ad hoc between workers.
    REQUEST = "request"
    REPLY = "reply"
    PROPOSAL = "proposal"
    REVIEW = "review"
    DISAGREEMENT = "disagreement"
    COLLABORATION = "collaboration"


class AgentHealth(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


class DelegationState(StrEnum):
    """Lifecycle of one delegation attempt (one step bound to one worker)."""

    CREATED = "created"
    READY = "ready"
    ASSIGNED = "assigned"
    ACCEPTED = "accepted"
    RUNNING = "running"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    REJECTED = "rejected"


_TERMINAL_STATES = frozenset(
    {
        DelegationState.SUCCEEDED,
        DelegationState.FAILED,
        DelegationState.CANCELLED,
        DelegationState.EXPIRED,
        DelegationState.REJECTED,
    }
)

_ALLOWED_TRANSITIONS: dict[DelegationState, frozenset[DelegationState]] = {
    DelegationState.CREATED: frozenset(
        {DelegationState.READY, DelegationState.CANCELLED, DelegationState.FAILED}
    ),
    DelegationState.READY: frozenset(
        {
            DelegationState.ASSIGNED,
            DelegationState.CANCELLED,
            DelegationState.EXPIRED,
            DelegationState.FAILED,
        }
    ),
    DelegationState.ASSIGNED: frozenset(
        {
            DelegationState.ACCEPTED,
            DelegationState.REJECTED,
            DelegationState.CANCELLED,
            DelegationState.EXPIRED,
            DelegationState.FAILED,
        }
    ),
    DelegationState.ACCEPTED: frozenset(
        {
            DelegationState.RUNNING,
            DelegationState.CANCELLED,
            DelegationState.EXPIRED,
            DelegationState.FAILED,
        }
    ),
    DelegationState.RUNNING: frozenset(
        {
            DelegationState.WAITING,
            DelegationState.SUCCEEDED,
            DelegationState.FAILED,
            DelegationState.CANCELLED,
            DelegationState.EXPIRED,
        }
    ),
    DelegationState.WAITING: frozenset(
        {
            DelegationState.RUNNING,
            DelegationState.SUCCEEDED,
            DelegationState.FAILED,
            DelegationState.CANCELLED,
            DelegationState.EXPIRED,
        }
    ),
}


def is_terminal_state(state: DelegationState) -> bool:
    return state in _TERMINAL_STATES


@dataclass(slots=True)
class DelegationRecord:
    """Mutable record for one delegation attempt with explicit, validated transitions.

    Records are owned by a single coordinator thread at a time; the supervisor
    serialises access.  Illegal transitions raise :class:`DelegationError` so a
    lifecycle bug cannot silently mark work as succeeded.
    """

    delegation_id: str
    coordination_id: str
    step_id: str
    agent_id: str
    attempt: int
    state: DelegationState = DelegationState.CREATED
    error_code: str | None = None
    side_effects_possible: bool = False
    history: list[tuple[DelegationState, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.history.append((self.state, _now_iso()))

    def transition(self, new_state: DelegationState) -> None:
        if new_state not in _ALLOWED_TRANSITIONS.get(self.state, frozenset()):
            raise DelegationError(
                f"illegal delegation transition {self.state.value} -> {new_state.value}"
            )
        self.state = new_state
        self.history.append((new_state, _now_iso()))

    @property
    def terminal(self) -> bool:
        return is_terminal_state(self.state)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True, slots=True)
class AgentProfile:
    agent_id: str
    role: AgentRole
    capabilities: frozenset[str]
    max_concurrent: int = 2
    health: AgentHealth = AgentHealth.HEALTHY
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.agent_id or not self.agent_id.strip():
            raise ValidationError("agent_id must be non-empty")
        if self.max_concurrent < 1:
            raise ValidationError("max_concurrent must be >= 1")
        object.__setattr__(self, "capabilities", frozenset(self.capabilities))
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))


#: Upper bound on the serialised payload of a single cross-agent message.
MAX_MESSAGE_PAYLOAD_BYTES = 64 * 1024
_MAX_PAYLOAD_DEPTH = 12

#: Key names that must never cross an agent boundary, at any nesting level.
_SENSITIVE_KEY_EXACT = frozenset(
    {"api_key", "apikey", "secret", "password", "private_token", "bearer_token"}
)
_SENSITIVE_KEY_FRAGMENTS = (
    "api_key",
    "apikey",
    "secret",
    "password",
    "access_token",
    "refresh_token",
    "bearer",
    "authorization",
    "private_memory",
    "credential",
)
#: Values that look like credentials, regardless of key name.
_SECRET_VALUE_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in _SENSITIVE_KEY_EXACT:
        return True
    return any(fragment in lowered for fragment in _SENSITIVE_KEY_FRAGMENTS)


def _scan_payload(value: Any, *, path: str, depth: int) -> None:
    """Recursively reject sensitive keys and credential-shaped strings."""
    if depth > _MAX_PAYLOAD_DEPTH:
        raise ValidationError(f"payload nesting exceeds {_MAX_PAYLOAD_DEPTH} levels at {path}")
    if isinstance(value, Mapping):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValidationError(f"payload keys must be strings (at {path})")
            if _is_sensitive_key(k):
                raise DelegationError(f"Cross-agent message cannot carry sensitive key {k!r}")
            _scan_payload(v, path=f"{path}.{k}", depth=depth + 1)
    elif isinstance(value, list | tuple | set | frozenset):
        for i, item in enumerate(value):
            _scan_payload(item, path=f"{path}[{i}]", depth=depth + 1)
    elif isinstance(value, str):
        for pattern in _SECRET_VALUE_PATTERNS:
            if pattern.search(value):
                raise DelegationError(
                    f"Cross-agent message contains a credential-like value at {path}"
                )


def _freeze_json(value: Any) -> Any:
    """Return an immutable, JSON-only deep copy of ``value`` (dict/list/str/num/bool/None)."""
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze_json(v) for k, v in value.items()})
    if isinstance(value, list | tuple):
        return tuple(_freeze_json(v) for v in value)
    if value is None or isinstance(value, str | int | float | bool):
        return value
    raise ValidationError(f"payload value of type {type(value).__name__} is not JSON-serialisable")


@dataclass(frozen=True, slots=True)
class AgentMessage:
    sender_id: str
    recipient_id: str
    message_type: MessageType
    payload: Mapping[str, Any]
    correlation_id: str = field(default_factory=lambda: f"msg_{uuid.uuid4().hex[:12]}")
    shared_memory_scope: str | None = None
    message_id: str = field(default_factory=lambda: f"m_{uuid.uuid4().hex}")
    trace_id: str | None = None
    parent_task_id: str | None = None
    created_at: str = field(default_factory=_now_iso)
    #: Set for peer messages. The bus authorises them against the conversation's participants.
    conversation_id: str | None = None
    #: Absolute deadline (ISO-8601 UTC). A message delivered after it is refused.
    deadline_at: str | None = None

    def __post_init__(self) -> None:
        if not self.sender_id or not self.recipient_id:
            raise ValidationError("sender_id and recipient_id are required")
        if self.sender_id == self.recipient_id:
            raise ValidationError("sender_id and recipient_id must be distinct")
        if not isinstance(self.payload, Mapping):
            raise ValidationError("payload must be a mapping")
        if not self.message_id or not self.correlation_id:
            raise ValidationError("message_id and correlation_id must be non-empty")
        # Nested secret scan first: a sensitive key anywhere in the tree is a policy error.
        _scan_payload(self.payload, path="payload", depth=0)
        try:
            encoded = json.dumps(self.payload, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"payload must be JSON-serialisable: {exc}") from exc
        if len(encoded.encode("utf-8")) > MAX_MESSAGE_PAYLOAD_BYTES:
            raise ValidationError(
                f"payload exceeds {MAX_MESSAGE_PAYLOAD_BYTES} bytes; pass an artifact reference"
            )
        object.__setattr__(self, "payload", _freeze_json(dict(self.payload)))


@dataclass(frozen=True, slots=True)
class OutputContract:
    """Deterministic, task-specific acceptance criteria for a worker's output."""

    min_chars: int = 1
    max_chars: int = 200_000
    required_substrings: tuple[str, ...] = ()
    #: When non-empty, the output must be a JSON object containing these keys.
    json_object_keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.min_chars < 0 or self.max_chars < max(1, self.min_chars):
            raise ValidationError("invalid OutputContract bounds")

    def check(self, output: object) -> str | None:
        """Return ``None`` when ``output`` satisfies the contract, else a reason string."""
        if not isinstance(output, str):
            return "output is not a string"
        text = output.strip()
        if len(text) < self.min_chars:
            return f"output shorter than {self.min_chars} characters"
        if len(output) > self.max_chars:
            return f"output longer than {self.max_chars} characters"
        for needle in self.required_substrings:
            if needle not in output:
                return f"output missing required content {needle!r}"
        if self.json_object_keys:
            try:
                parsed = json.loads(output)
            except (TypeError, ValueError):
                return "output is not valid JSON"
            if not isinstance(parsed, dict):
                return "output JSON is not an object"
            missing = [k for k in self.json_object_keys if k not in parsed]
            if missing:
                return f"output JSON missing keys {sorted(missing)}"
        return None


DEFAULT_OUTPUT_CONTRACT = OutputContract()


@dataclass(frozen=True, slots=True)
class DelegatedStep:
    step_id: str
    required_capability: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    #: Capabilities a worker may hand this step to. Default-deny: empty means no handoff.
    #: A worker names a capability only; the supervisor chooses the recipient.
    allowed_handoffs: tuple[str, ...] = ()
    #: Optional tool grant a worker must hold in addition to the capability.
    #: The capability registry models both as capabilities, so filtering here
    #: prevents a supervisor from choosing an agent that will fail preflight.
    required_tool: str | None = None
    #: Steps that must succeed before this one starts (dependency-aware execution).
    depends_on: tuple[str, ...] = ()
    #: Only idempotent steps may be re-executed on another worker after the first
    #: worker has started.  Non-idempotent steps are never failed over after start.
    idempotent: bool = False
    output_contract: OutputContract | None = None
    #: Optional per-step wall-clock limit, clamped by the coordination deadline.
    deadline_seconds: float | None = None
    #: Optional role filter; capability and tool grants are always enforced too.
    required_role: AgentRole | None = None
    #: When True the supervisor dispatches this step only after an approval is granted.
    #: Without an approval gate configured, the step is refused (fail closed).
    requires_approval: bool = False
    #: Pin the step to one agent (used for revision requests). The step fails with
    #: ``no_candidate`` rather than running on another agent that holds the capability.
    target_agent_id: str | None = None
    #: Per-step model policy (see ``model_routing.StepModelPolicy``), JSON-safe and validated
    #: when the graph is validated. ``None`` means the step is not routed to a model.
    model_policy: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.model_policy is not None:
            object.__setattr__(self, "model_policy", MappingProxyType(dict(self.model_policy)))


class WorkerCrashedError(Exception):
    """The worker process or task died while it was running (signal, exit, lost connection).

    Contract: the supervisor cannot know whether the step's external effects happened.
    The step is failed over only when it is idempotent and the idempotency key is
    forwarded to the new worker; otherwise it is recorded as ``worker_crashed`` with
    ``side_effects_possible`` set, and recovery reconciles it instead of re-running it.
    """


class PreExecutionError(DelegationError):
    """The worker is unavailable or refused before doing any work.

    Failover after this error is safe because no external effect can have occurred.
    """


class ClarificationRequested(Exception):
    """Raised by a worker that needs an answer before it can continue.

    Contract: raise only BEFORE any external side effect. The step parks as
    WAITING; a later resume supplies the answer in the step payload under
    ``clarification``. This is deliberately not a PreExecutionError subclass, so
    failover never picks it up.
    """

    def __init__(self, question: str) -> None:
        if not question or not question.strip() or len(question) > 1000:
            raise ValueError("clarification question must be 1-1000 characters")
        super().__init__(question)
        self.question = question


class HandoffRequested(Exception):
    """Raised by a worker that cannot do the step and needs another capability.

    Contract: raise only BEFORE any external side effect. The supervisor retries
    the step with ``capability`` as the requirement, on a different agent, and the
    retry counts against the attempt budget.
    """

    def __init__(self, capability: str, reason: str = "") -> None:
        if not capability or not capability.strip():
            raise ValueError("handoff capability must be non-empty")
        super().__init__(capability)
        self.capability = capability
        self.reason = reason[:200]


class AwaitingWorker(Exception):
    """Raised by an external-dispatch executor: the step is assigned and parked.

    Contract: the external worker owns the step's effects. The supervisor records
    the step as WAITING for ``agent_id`` and returns. Nothing is retried or failed
    over here. A later resume (after the worker reports, answers a clarification,
    or accepts a handoff) continues the step.
    """

    def __init__(self, agent_id: str, code: str) -> None:
        super().__init__(code)
        self.agent_id = agent_id
        self.code = code


class TerminalDelegationError(DelegationError):
    """The worker reached a terminal outcome; do not fail over.

    Once a worker has started a task (and potentially caused external effects)
    the supervisor must not repeat it on another agent. ``code`` is recorded as the
    step's error code (default ``worker_terminal``).
    """

    code: str = "worker_terminal"

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


@dataclass(frozen=True, slots=True)
class DelegationPolicy:
    """Explicit permission boundary for supervisor-to-worker delegation."""

    allow_cross_agent_private_memory: bool = False
    allowed_roles: frozenset[AgentRole] = frozenset(AgentRole)
    max_delegation_depth: int = 3
    require_result_verification: bool = True

    def validate_delegation(self, target: AgentProfile, *, depth: int = 1) -> None:
        if depth > self.max_delegation_depth:
            raise DelegationError(
                f"Delegation depth {depth} exceeds max_delegation_depth={self.max_delegation_depth}"
            )
        if target.role not in self.allowed_roles:
            raise DelegationError(
                f"Agent {target.agent_id} role {target.role.value} is not permitted"
            )
        if target.health == AgentHealth.UNHEALTHY:
            raise DelegationError(
                f"Agent {target.agent_id} is unhealthy and cannot accept delegations"
            )


@dataclass(frozen=True, slots=True)
class DelegationResult:
    step_id: str
    agent_id: str
    succeeded: bool
    output: str = ""
    verified: bool = False
    error: str | None = None
    attempts: int = 1
    #: Terminal lifecycle state of the step (SUCCEEDED / FAILED / CANCELLED / EXPIRED).
    state: DelegationState | None = None
    #: Machine-readable failure code (``None`` on success).
    error_code: str | None = None
    #: True when a worker may have produced an external effect that was not confirmed.
    side_effects_possible: bool = False
    coordination_id: str | None = None
    #: Agents that were attempted, in order.
    attempted_agents: tuple[str, ...] = ()
    duration_seconds: float = 0.0
    #: Structured conclusion when the worker returned one (``None`` for plain text).
    report: SpecialistReport | None = None
    #: Ids of artifacts registered for this step's output. References only; content
    #: stays in the artifact store and is shared with dependents by grant, not copy.
    artifact_ids: tuple[str, ...] = ()
    #: One selection explanation per attempt (see ``selection.SelectionDecision``).
    selections: tuple[Mapping[str, Any], ...] = ()
    #: One planned model route per routed attempt (see ``model_routing.StepRoute``).
    model_routes: tuple[Mapping[str, Any], ...] = ()


def replace_result(result: DelegationResult, **changes: Any) -> DelegationResult:
    return replace(result, **changes)


# ------------------------------------------------------------ structured reports

MAX_RATIONALE_CHARS = 500
MAX_CONCLUSION_CHARS = 200
MAX_EVIDENCE_ITEMS = 50
MAX_SOURCES_PER_ITEM = 20


class EvidenceKind(StrEnum):
    """What kind of statement an evidence item is. Only FACT and INFERENCE can be
    compared as evidence; ASSUMPTION and OPINION are reported separately."""

    FACT = "fact"
    INFERENCE = "inference"
    ASSUMPTION = "assumption"
    OPINION = "opinion"


class Stance(StrEnum):
    AGREE = "agree"
    #: Specialist declines to give a conclusion (outside its expertise, no opinion).
    ABSTAIN = "abstain"
    #: Specialist cannot conclude from the evidence it has.
    INSUFFICIENT = "insufficient"


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    """One statement a specialist relies on, with the sources that support it."""

    claim_key: str
    value: str
    kind: EvidenceKind
    #: Source references (URL, document id, tool call id). Empty means unsupported.
    sources: tuple[str, ...] = ()
    #: Specialist's own confidence in [0, 1].
    confidence: float = 1.0
    #: Age in days of the newest source; ``None`` when unknown.
    age_days: float | None = None

    def __post_init__(self) -> None:
        if not self.claim_key.strip() or not self.value.strip():
            raise ValidationError("evidence claim_key and value must be non-empty")
        if len(self.claim_key) > 120 or len(self.value) > 500:
            raise ValidationError("evidence claim_key or value is too long")
        if not isinstance(self.kind, EvidenceKind):
            object.__setattr__(self, "kind", EvidenceKind(self.kind))
        if not (0.0 <= float(self.confidence) <= 1.0):
            raise ValidationError("evidence confidence must be within [0, 1]")
        if self.age_days is not None and (not float(self.age_days) >= 0.0):
            raise ValidationError("evidence age_days must be >= 0 or None")
        sources = tuple(dict.fromkeys(s.strip() for s in self.sources if s and s.strip()))
        if len(sources) > MAX_SOURCES_PER_ITEM:
            raise ValidationError("too many sources on one evidence item")
        object.__setattr__(self, "sources", sources)

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_key": self.claim_key,
            "value": self.value,
            "kind": self.kind.value,
            "sources": list(self.sources),
            "confidence": self.confidence,
            "age_days": self.age_days,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvidenceItem:
        return cls(
            claim_key=str(data["claim_key"]),
            value=str(data["value"]),
            kind=EvidenceKind(str(data["kind"])),
            sources=tuple(str(s) for s in data.get("sources", ())),
            confidence=float(data.get("confidence", 1.0)),
            age_days=None if data.get("age_days") is None else float(data["age_days"]),
        )


@dataclass(frozen=True, slots=True)
class SpecialistReport:
    """A specialist's structured conclusion. Workers may return this instead of text."""

    stance: Stance = Stance.AGREE
    #: The option the specialist votes for. Required when stance is AGREE.
    conclusion: str | None = None
    evidence: tuple[EvidenceItem, ...] = ()
    rationale: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.stance, Stance):
            object.__setattr__(self, "stance", Stance(self.stance))
        conclusion = self.conclusion.strip() if self.conclusion else None
        if self.stance is Stance.AGREE and not conclusion:
            raise ValidationError("an agreeing report needs a conclusion")
        if self.stance is not Stance.AGREE:
            conclusion = None  # abstention carries no vote
        if conclusion is not None and len(conclusion) > MAX_CONCLUSION_CHARS:
            raise ValidationError("conclusion is too long")
        if len(self.evidence) > MAX_EVIDENCE_ITEMS:
            raise ValidationError("too many evidence items in one report")
        if len(self.rationale) > MAX_RATIONALE_CHARS:
            raise ValidationError("rationale is too long")
        object.__setattr__(self, "conclusion", conclusion)
        object.__setattr__(self, "evidence", tuple(self.evidence))

    def source_set(self) -> frozenset[str]:
        return frozenset(s for item in self.evidence for s in item.sources)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stance": self.stance.value,
            "conclusion": self.conclusion,
            "evidence": [item.to_dict() for item in self.evidence],
            "rationale": self.rationale,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SpecialistReport:
        return cls(
            stance=Stance(str(data.get("stance", "agree"))),
            conclusion=data.get("conclusion"),
            evidence=tuple(EvidenceItem.from_dict(e) for e in data.get("evidence", ())),
            rationale=str(data.get("rationale", "")),
        )
