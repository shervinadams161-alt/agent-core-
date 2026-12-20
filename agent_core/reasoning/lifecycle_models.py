"""Typed contracts and state machine for the iterative reasoning lifecycle."""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

from agent_core.errors import ValidationError
from agent_core.reasoning._validators import SecretRedactor


class ReasoningOutcome(str, Enum):
    """Explicit terminal or paused outcomes for a reasoning session."""

    COMPLETED = "completed"
    PARTIALLY_COMPLETED = "partially_completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    AWAITING_CLARIFICATION = "awaiting_clarification"
    AWAITING_APPROVAL = "awaiting_approval"
    CANCELLED = "cancelled"


class ReasoningState(str, Enum):
    """Lifecycle states for a stateful iterative reasoning session."""

    CREATED = "created"
    ANALYZING = "analyzing"
    PLANNING = "planning"
    SELECTING_ACTION = "selecting_action"
    EXECUTING = "executing"
    EVALUATING = "evaluating"
    REPLANNING = "replanning"
    AWAITING_CLARIFICATION = "awaiting_clarification"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    PARTIALLY_COMPLETED = "partially_completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"


TERMINAL_REASONING_STATES: frozenset[ReasoningState] = frozenset(
    {
        ReasoningState.COMPLETED,
        ReasoningState.PARTIALLY_COMPLETED,
        ReasoningState.FAILED,
        ReasoningState.BLOCKED,
        ReasoningState.CANCELLED,
    }
)

VALID_REASONING_TRANSITIONS: Mapping[ReasoningState, frozenset[ReasoningState]] = {
    ReasoningState.CREATED: frozenset(
        {
            ReasoningState.ANALYZING,
            ReasoningState.CANCELLED,
            ReasoningState.FAILED,
            ReasoningState.BLOCKED,
        }
    ),
    ReasoningState.ANALYZING: frozenset(
        {
            ReasoningState.PLANNING,
            ReasoningState.SELECTING_ACTION,
            ReasoningState.AWAITING_CLARIFICATION,
            ReasoningState.EVALUATING,
            ReasoningState.COMPLETED,
            ReasoningState.PARTIALLY_COMPLETED,
            ReasoningState.BLOCKED,
            ReasoningState.FAILED,
            ReasoningState.CANCELLED,
        }
    ),
    ReasoningState.PLANNING: frozenset(
        {
            ReasoningState.SELECTING_ACTION,
            ReasoningState.AWAITING_CLARIFICATION,
            ReasoningState.EVALUATING,
            ReasoningState.BLOCKED,
            ReasoningState.FAILED,
            ReasoningState.CANCELLED,
        }
    ),
    ReasoningState.SELECTING_ACTION: frozenset(
        {
            ReasoningState.EXECUTING,
            ReasoningState.EVALUATING,
            ReasoningState.REPLANNING,
            ReasoningState.AWAITING_CLARIFICATION,
            ReasoningState.COMPLETED,
            ReasoningState.PARTIALLY_COMPLETED,
            ReasoningState.BLOCKED,
            ReasoningState.FAILED,
            ReasoningState.CANCELLED,
        }
    ),
    ReasoningState.EXECUTING: frozenset(
        {
            ReasoningState.SELECTING_ACTION,
            ReasoningState.EVALUATING,
            ReasoningState.REPLANNING,
            ReasoningState.AWAITING_CLARIFICATION,
            ReasoningState.AWAITING_APPROVAL,
            ReasoningState.PARTIALLY_COMPLETED,
            ReasoningState.BLOCKED,
            ReasoningState.FAILED,
            ReasoningState.CANCELLED,
        }
    ),
    ReasoningState.EVALUATING: frozenset(
        {
            ReasoningState.SELECTING_ACTION,
            ReasoningState.REPLANNING,
            ReasoningState.AWAITING_CLARIFICATION,
            ReasoningState.COMPLETED,
            ReasoningState.PARTIALLY_COMPLETED,
            ReasoningState.BLOCKED,
            ReasoningState.FAILED,
            ReasoningState.CANCELLED,
        }
    ),
    ReasoningState.REPLANNING: frozenset(
        {
            ReasoningState.SELECTING_ACTION,
            ReasoningState.AWAITING_CLARIFICATION,
            ReasoningState.EVALUATING,
            ReasoningState.PARTIALLY_COMPLETED,
            ReasoningState.BLOCKED,
            ReasoningState.FAILED,
            ReasoningState.CANCELLED,
        }
    ),
    ReasoningState.AWAITING_CLARIFICATION: frozenset(
        {
            ReasoningState.ANALYZING,
            ReasoningState.PLANNING,
            ReasoningState.SELECTING_ACTION,
            ReasoningState.REPLANNING,
            ReasoningState.EVALUATING,
            ReasoningState.CANCELLED,
            ReasoningState.FAILED,
            ReasoningState.BLOCKED,
        }
    ),
    ReasoningState.AWAITING_APPROVAL: frozenset(
        {
            ReasoningState.ANALYZING,
            ReasoningState.SELECTING_ACTION,
            ReasoningState.EXECUTING,
            ReasoningState.REPLANNING,
            ReasoningState.EVALUATING,
            ReasoningState.CANCELLED,
            ReasoningState.FAILED,
            ReasoningState.BLOCKED,
        }
    ),
    ReasoningState.COMPLETED: frozenset(),
    ReasoningState.PARTIALLY_COMPLETED: frozenset(),
    ReasoningState.FAILED: frozenset(),
    ReasoningState.BLOCKED: frozenset(),
    ReasoningState.CANCELLED: frozenset(),
}


def validate_reasoning_transition(current: ReasoningState, target: ReasoningState) -> None:
    """Raise ValidationError when ``current -> target`` is not allowed."""
    if current == target:
        return
    allowed = VALID_REASONING_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise ValidationError(
            f"Invalid reasoning state transition: {current.value!r} -> {target.value!r}"
        )


class ClarificationCategory(str, Enum):
    """Structured taxonomy distinguishing why execution paused or needs input."""

    MISSING_INFO = "missing_info"
    AMBIGUOUS_INTENT = "ambiguous_intent"
    CONFLICTING_CONSTRAINTS = "conflicting_constraints"
    UNCERTAIN_EXTERNAL_INFO = "uncertain_external_info"
    TOOL_FAILURE = "tool_failure"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    UNSUPPORTED_REQUEST = "unsupported_request"


_SENSITIVE_KEY_TOKENS = (
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "authorization",
    "credential",
    "private_key",
)


def redact_value(value: Any, *, max_str_len: int = 8192) -> Any:
    """Recursively redact secret-looking keys and values for safe persistence."""
    if isinstance(value, str):
        redacted = SecretRedactor.redact(value)
        if len(redacted) > max_str_len:
            return redacted[: max_str_len - 14] + "...[truncated]"
        return redacted
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if any(tok in key_str.casefold() for tok in _SENSITIVE_KEY_TOKENS):
                out[key_str] = "[REDACTED]"
            else:
                out[key_str] = redact_value(v, max_str_len=max_str_len)
        return out
    if isinstance(value, list | tuple):
        return [redact_value(item, max_str_len=max_str_len) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def canonical_fingerprint(tool_name: str, arguments: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 fingerprint for loop and duplicate-action detection."""
    payload = json.dumps(
        {"tool": tool_name, "arguments": dict(arguments)},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True)
class ClarificationRequest:
    id: str
    category: ClarificationCategory
    question: str
    context_summary: str = ""
    options: tuple[str, ...] = ()
    blocking: bool = True
    created_at: float = field(default_factory=time.time)
    answered_at: float | None = None
    answer: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category": self.category.value,
            "question": redact_value(self.question, max_str_len=2048),
            "context_summary": redact_value(self.context_summary, max_str_len=4096),
            "options": [str(o) for o in self.options],
            "blocking": self.blocking,
            "created_at": self.created_at,
            "answered_at": self.answered_at,
            "answer": redact_value(self.answer, max_str_len=4096)
            if self.answer is not None
            else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClarificationRequest:
        return cls(
            id=str(data["id"]),
            category=ClarificationCategory(data["category"]),
            question=str(data["question"]),
            context_summary=str(data.get("context_summary", "")),
            options=tuple(str(o) for o in data.get("options", ())),
            blocking=bool(data.get("blocking", True)),
            created_at=float(data.get("created_at", time.time())),
            answered_at=float(data["answered_at"]) if data.get("answered_at") is not None else None,
            answer=str(data["answer"]) if data.get("answer") is not None else None,
        )


@dataclass(frozen=True)
class ReasoningStep:
    step_id: str
    description: str
    action_type: str = "tool"  # tool | analyze | synthesize | clarify
    tool_name: str | None = None
    arguments: dict[str, Any] = field(default_factory=dict)
    dependencies: tuple[str, ...] = ()
    preconditions: tuple[str, ...] = ()
    postconditions: tuple[str, ...] = ()
    expected_outcome: str = ""
    status: str = "pending"  # pending | running | succeeded | failed | skipped | blocked
    attempts: int = 0
    idempotency_key: str | None = None
    is_required: bool = True
    fallback_step_id: str | None = None
    result_summary: str | None = None
    evidence_refs: tuple[str, ...] = ()
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "description": redact_value(self.description, max_str_len=2048),
            "action_type": self.action_type,
            "tool_name": self.tool_name,
            "arguments": redact_value(self.arguments),
            "dependencies": list(self.dependencies),
            "preconditions": list(self.preconditions),
            "postconditions": list(self.postconditions),
            "expected_outcome": redact_value(self.expected_outcome, max_str_len=1024),
            "status": self.status,
            "attempts": self.attempts,
            "idempotency_key": self.idempotency_key,
            "is_required": self.is_required,
            "fallback_step_id": self.fallback_step_id,
            "result_summary": redact_value(self.result_summary, max_str_len=4096)
            if self.result_summary is not None
            else None,
            "evidence_refs": list(self.evidence_refs),
            "error": redact_value(self.error, max_str_len=2048) if self.error is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReasoningStep:
        return cls(
            step_id=str(data["step_id"]),
            description=str(data["description"]),
            action_type=str(data.get("action_type", "tool")),
            tool_name=str(data["tool_name"]) if data.get("tool_name") is not None else None,
            arguments=dict(data.get("arguments") or {}),
            dependencies=tuple(str(d) for d in data.get("dependencies", ())),
            preconditions=tuple(str(p) for p in data.get("preconditions", ())),
            postconditions=tuple(str(p) for p in data.get("postconditions", ())),
            expected_outcome=str(data.get("expected_outcome", "")),
            status=str(data.get("status", "pending")),
            attempts=int(data.get("attempts", 0)),
            idempotency_key=(
                str(data["idempotency_key"]) if data.get("idempotency_key") is not None else None
            ),
            is_required=bool(data.get("is_required", True)),
            fallback_step_id=(
                str(data["fallback_step_id"]) if data.get("fallback_step_id") is not None else None
            ),
            result_summary=(
                str(data["result_summary"]) if data.get("result_summary") is not None else None
            ),
            evidence_refs=tuple(str(e) for e in data.get("evidence_refs", ())),
            error=str(data["error"]) if data.get("error") is not None else None,
        )


@dataclass(frozen=True)
class ReasoningPlan:
    plan_id: str
    revision: int
    objective: str
    constraints: tuple[str, ...] = ()
    steps: tuple[ReasoningStep, ...] = ()
    rationale: str = ""
    created_at: float = field(default_factory=time.time)

    def validate(self) -> tuple[str, ...]:
        """Validate DAG integrity and return dependency-aware topological step order."""
        if not self.objective.strip():
            raise ValidationError("ReasoningPlan objective must not be empty")
        by_id: dict[str, ReasoningStep] = {}
        for step in self.steps:
            if not step.step_id.strip():
                raise ValidationError("ReasoningStep step_id must not be empty")
            if step.step_id in by_id:
                raise ValidationError(f"Duplicate step_id in ReasoningPlan: {step.step_id!r}")
            by_id[step.step_id] = step

        for step in self.steps:
            for dep in step.dependencies:
                if dep == step.step_id:
                    raise ValidationError(f"Step {step.step_id!r} cannot depend on itself")
                if dep not in by_id:
                    raise ValidationError(f"Step {step.step_id!r} depends on missing step {dep!r}")

        # Kahn's topological sort with cycle detection.
        indegree: dict[str, int] = {s.step_id: len(s.dependencies) for s in self.steps}
        children: dict[str, list[str]] = {s.step_id: [] for s in self.steps}
        for step in self.steps:
            for dep in step.dependencies:
                children[dep].append(step.step_id)

        ready = [s.step_id for s in self.steps if indegree[s.step_id] == 0]
        ordered: list[str] = []
        while ready:
            current = ready.pop(0)
            ordered.append(current)
            for nxt in children[current]:
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    ready.append(nxt)
        if len(ordered) != len(self.steps):
            raise ValidationError("ReasoningPlan contains a dependency cycle")
        return tuple(ordered)

    def ordered_steps(self) -> tuple[ReasoningStep, ...]:
        order = self.validate()
        by_id = {s.step_id: s for s in self.steps}
        return tuple(by_id[sid] for sid in order)

    def next_runnable_step(self) -> ReasoningStep | None:
        by_id = {s.step_id: s for s in self.steps}
        for step in self.ordered_steps():
            if step.status != "pending":
                continue
            if all(by_id[dep].status == "succeeded" for dep in step.dependencies):
                return step
        return None

    def unresolved_steps(self) -> tuple[ReasoningStep, ...]:
        return tuple(s for s in self.steps if s.status not in ("succeeded", "skipped"))

    def update_step(self, step_id: str, **changes: Any) -> ReasoningPlan:
        updated: list[ReasoningStep] = []
        found = False
        for step in self.steps:
            if step.step_id == step_id:
                updated.append(replace(step, **changes))
                found = True
            else:
                updated.append(step)
        if not found:
            raise ValidationError(f"Step {step_id!r} not found in plan {self.plan_id!r}")
        return replace(self, steps=tuple(updated))

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "revision": self.revision,
            "objective": redact_value(self.objective, max_str_len=4096),
            "constraints": [str(c) for c in self.constraints],
            "steps": [s.to_dict() for s in self.steps],
            "rationale": redact_value(self.rationale, max_str_len=2048),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReasoningPlan:
        return cls(
            plan_id=str(data["plan_id"]),
            revision=int(data.get("revision", 1)),
            objective=str(data["objective"]),
            constraints=tuple(str(c) for c in data.get("constraints", ())),
            steps=tuple(ReasoningStep.from_dict(s) for s in data.get("steps", ())),
            rationale=str(data.get("rationale", "")),
            created_at=float(data.get("created_at", time.time())),
        )


@dataclass(frozen=True)
class ToolCallProposal:
    call_id: str
    tool_name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    correlation_id: str = ""
    idempotency_key: str | None = None
    step_id: str | None = None
    rationale: str = ""

    def fingerprint(self) -> str:
        return canonical_fingerprint(self.tool_name, self.arguments)

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "tool_name": self.tool_name,
            "arguments": redact_value(self.arguments),
            "correlation_id": self.correlation_id,
            "idempotency_key": self.idempotency_key,
            "step_id": self.step_id,
            "rationale": redact_value(self.rationale, max_str_len=1024),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ToolCallProposal:
        return cls(
            call_id=str(data["call_id"]),
            tool_name=str(data["tool_name"]),
            arguments=dict(data.get("arguments") or {}),
            correlation_id=str(data.get("correlation_id", "")),
            idempotency_key=(
                str(data["idempotency_key"]) if data.get("idempotency_key") is not None else None
            ),
            step_id=str(data["step_id"]) if data.get("step_id") is not None else None,
            rationale=str(data.get("rationale", "")),
        )


@dataclass(frozen=True)
class NormalizedToolResult:
    call_id: str
    tool_name: str
    correlation_id: str
    ok: bool
    # succeeded | failed | timed_out | denied | disabled | unavailable | invalid_args |
    # budget_exceeded | approval_required | duplicate
    status: str
    output: Any = None
    error_code: str | None = None
    error_message: str | None = None
    duration_ms: float = 0.0
    truncated: bool = False
    original_size: int = 0
    attempts: int = 1
    idempotent: bool = False
    from_cache: bool = False
    verified_evidence: bool = True
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "tool_name": self.tool_name,
            "correlation_id": self.correlation_id,
            "ok": self.ok,
            "status": self.status,
            "output": redact_value(self.output),
            "error_code": self.error_code,
            "error_message": redact_value(self.error_message, max_str_len=2048)
            if self.error_message is not None
            else None,
            "duration_ms": self.duration_ms,
            "truncated": self.truncated,
            "original_size": self.original_size,
            "attempts": self.attempts,
            "idempotent": self.idempotent,
            "from_cache": self.from_cache,
            "verified_evidence": self.verified_evidence,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NormalizedToolResult:
        return cls(
            call_id=str(data["call_id"]),
            tool_name=str(data["tool_name"]),
            correlation_id=str(data.get("correlation_id", "")),
            ok=bool(data.get("ok", False)),
            status=str(data.get("status", "failed")),
            output=data.get("output"),
            error_code=str(data["error_code"]) if data.get("error_code") is not None else None,
            error_message=(
                str(data["error_message"]) if data.get("error_message") is not None else None
            ),
            duration_ms=float(data.get("duration_ms", 0.0)),
            truncated=bool(data.get("truncated", False)),
            original_size=int(data.get("original_size", 0)),
            attempts=int(data.get("attempts", 1)),
            idempotent=bool(data.get("idempotent", False)),
            from_cache=bool(data.get("from_cache", False)),
            verified_evidence=bool(data.get("verified_evidence", True)),
            timestamp=float(data.get("timestamp", time.time())),
        )


@dataclass(frozen=True)
class EvidenceItem:
    evidence_id: str
    source: str
    kind: str  # tool_result | user_input | verified_fact | assumption | model_output
    summary: str
    correlation_id: str | None = None
    verified: bool = True
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "source": self.source,
            "kind": self.kind,
            "summary": redact_value(self.summary, max_str_len=4096),
            "correlation_id": self.correlation_id,
            "verified": self.verified,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvidenceItem:
        return cls(
            evidence_id=str(data["evidence_id"]),
            source=str(data["source"]),
            kind=str(data.get("kind", "verified_fact")),
            summary=str(data.get("summary", "")),
            correlation_id=(
                str(data["correlation_id"]) if data.get("correlation_id") is not None else None
            ),
            verified=bool(data.get("verified", True)),
            timestamp=float(data.get("timestamp", time.time())),
        )


@dataclass(frozen=True)
class CompletionVerdict:
    outcome: ReasoningOutcome
    objective_achieved: bool
    confidence: float
    required_actions_met: bool
    tool_evidence_present: bool
    constraints_satisfied: bool
    verified_facts: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()
    incomplete_steps: tuple[str, ...] = ()
    unresolved_errors: tuple[str, ...] = ()
    uncertainty_reasons: tuple[str, ...] = ()
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "objective_achieved": self.objective_achieved,
            "confidence": self.confidence,
            "required_actions_met": self.required_actions_met,
            "tool_evidence_present": self.tool_evidence_present,
            "constraints_satisfied": self.constraints_satisfied,
            "verified_facts": [redact_value(v, max_str_len=1024) for v in self.verified_facts],
            "assumptions": [redact_value(v, max_str_len=1024) for v in self.assumptions],
            "incomplete_steps": list(self.incomplete_steps),
            "unresolved_errors": [
                redact_value(v, max_str_len=1024) for v in self.unresolved_errors
            ],
            "uncertainty_reasons": [
                redact_value(v, max_str_len=1024) for v in self.uncertainty_reasons
            ],
            "rationale": redact_value(self.rationale, max_str_len=2048),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompletionVerdict:
        return cls(
            outcome=ReasoningOutcome(data["outcome"]),
            objective_achieved=bool(data.get("objective_achieved", False)),
            confidence=float(data.get("confidence", 0.0)),
            required_actions_met=bool(data.get("required_actions_met", False)),
            tool_evidence_present=bool(data.get("tool_evidence_present", False)),
            constraints_satisfied=bool(data.get("constraints_satisfied", False)),
            verified_facts=tuple(str(v) for v in data.get("verified_facts", ())),
            assumptions=tuple(str(v) for v in data.get("assumptions", ())),
            incomplete_steps=tuple(str(v) for v in data.get("incomplete_steps", ())),
            unresolved_errors=tuple(str(v) for v in data.get("unresolved_errors", ())),
            uncertainty_reasons=tuple(str(v) for v in data.get("uncertainty_reasons", ())),
            rationale=str(data.get("rationale", "")),
        )


@dataclass(frozen=True)
class ReasoningAction:
    """One decision emitted by a reasoning model or strategy on an iteration."""

    kind: str  # tool_call | respond | clarify | replan | fail | block
    tool_call: ToolCallProposal | None = None
    response: str | None = None
    clarification: ClarificationRequest | None = None
    plan_revision: ReasoningPlan | None = None
    rationale: str = ""
    confidence: float = 0.8
    assumptions: tuple[str, ...] = ()
    constraints_checked: tuple[str, ...] = ()
    error: str | None = None
    pending_approval_id: str | None = None


@dataclass(frozen=True)
class ReasoningSession:
    """Canonical persisted state for an iterative reasoning lifecycle session."""

    session_id: str
    task_id: str
    agent_id: str
    original_request: str
    objective: str
    conversation_session_id: str | None = None
    constraints: tuple[str, ...] = ()
    context: dict[str, Any] = field(default_factory=dict)
    state: ReasoningState = ReasoningState.CREATED
    outcome: ReasoningOutcome | None = None
    plan: ReasoningPlan | None = None
    plan_history: tuple[ReasoningPlan, ...] = ()
    iteration: int = 0
    max_iterations: int = 8
    completed_actions: tuple[str, ...] = ()
    pending_tool_calls: tuple[ToolCallProposal, ...] = ()
    tool_results: tuple[NormalizedToolResult, ...] = ()
    evidence: tuple[EvidenceItem, ...] = ()
    errors: tuple[str, ...] = ()
    recovery_notes: tuple[str, ...] = ()
    clarification: ClarificationRequest | None = None
    clarification_history: tuple[ClarificationRequest, ...] = ()
    final_response: str | None = None
    completion_verdict: CompletionVerdict | None = None
    deadline_at: float | None = None
    cancel_requested: bool = False
    revision: int = 1
    active_attempt_id: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    completed_at: float | None = None
    budget_state: dict[str, Any] = field(default_factory=dict)
    approval_refs: tuple[str, ...] = ()
    pending_approval_id: str | None = None
    memory_refs: tuple[str, ...] = ()
    retry_history: tuple[dict[str, Any], ...] = ()
    iteration_history: tuple[dict[str, Any], ...] = ()
    max_tool_calls: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_REASONING_STATES

    def transition(self, target: ReasoningState, **changes: Any) -> ReasoningSession:
        validate_reasoning_transition(self.state, target)
        return replace(self, state=target, **changes)

    def to_snapshot(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "conversation_session_id": self.conversation_session_id,
            "original_request": redact_value(self.original_request, max_str_len=16384),
            "objective": redact_value(self.objective, max_str_len=4096),
            "constraints": [redact_value(c, max_str_len=1024) for c in self.constraints],
            "context": redact_value(self.context),
            "state": self.state.value,
            "outcome": self.outcome.value if self.outcome is not None else None,
            "plan": self.plan.to_dict() if self.plan is not None else None,
            "plan_history": [p.to_dict() for p in self.plan_history],
            "iteration": self.iteration,
            "max_iterations": self.max_iterations,
            "completed_actions": list(self.completed_actions),
            "pending_tool_calls": [tc.to_dict() for tc in self.pending_tool_calls],
            "tool_results": [tr.to_dict() for tr in self.tool_results],
            "evidence": [ev.to_dict() for ev in self.evidence],
            "errors": [redact_value(e, max_str_len=2048) for e in self.errors],
            "recovery_notes": [redact_value(n, max_str_len=2048) for n in self.recovery_notes],
            "clarification": self.clarification.to_dict()
            if self.clarification is not None
            else None,
            "clarification_history": [c.to_dict() for c in self.clarification_history],
            "final_response": redact_value(self.final_response, max_str_len=32768)
            if self.final_response is not None
            else None,
            "completion_verdict": (
                self.completion_verdict.to_dict() if self.completion_verdict is not None else None
            ),
            "deadline_at": self.deadline_at,
            "cancel_requested": self.cancel_requested,
            "revision": self.revision,
            "active_attempt_id": self.active_attempt_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
            "budget_state": redact_value(self.budget_state),
            "approval_refs": list(self.approval_refs),
            "pending_approval_id": self.pending_approval_id,
            "memory_refs": list(self.memory_refs),
            "retry_history": [redact_value(r) for r in self.retry_history],
            "iteration_history": [redact_value(i) for i in self.iteration_history],
            "max_tool_calls": self.max_tool_calls,
            "metadata": redact_value(self.metadata),
        }

    @classmethod
    def from_snapshot(cls, data: Mapping[str, Any]) -> ReasoningSession:
        return cls(
            session_id=str(data["session_id"]),
            task_id=str(data["task_id"]),
            agent_id=str(data["agent_id"]),
            original_request=str(data["original_request"]),
            objective=str(data["objective"]),
            conversation_session_id=(
                str(data["conversation_session_id"])
                if data.get("conversation_session_id") is not None
                else None
            ),
            constraints=tuple(str(c) for c in data.get("constraints", ())),
            context=dict(data.get("context") or {}),
            state=ReasoningState(data["state"]),
            outcome=ReasoningOutcome(data["outcome"]) if data.get("outcome") is not None else None,
            plan=ReasoningPlan.from_dict(data["plan"]) if data.get("plan") is not None else None,
            plan_history=tuple(ReasoningPlan.from_dict(p) for p in data.get("plan_history", ())),
            iteration=int(data.get("iteration", 0)),
            max_iterations=int(data.get("max_iterations", 8)),
            completed_actions=tuple(str(a) for a in data.get("completed_actions", ())),
            pending_tool_calls=tuple(
                ToolCallProposal.from_dict(tc) for tc in data.get("pending_tool_calls", ())
            ),
            tool_results=tuple(
                NormalizedToolResult.from_dict(tr) for tr in data.get("tool_results", ())
            ),
            evidence=tuple(EvidenceItem.from_dict(ev) for ev in data.get("evidence", ())),
            errors=tuple(str(e) for e in data.get("errors", ())),
            recovery_notes=tuple(str(n) for n in data.get("recovery_notes", ())),
            clarification=(
                ClarificationRequest.from_dict(data["clarification"])
                if data.get("clarification") is not None
                else None
            ),
            clarification_history=tuple(
                ClarificationRequest.from_dict(c) for c in data.get("clarification_history", ())
            ),
            final_response=(
                str(data["final_response"]) if data.get("final_response") is not None else None
            ),
            completion_verdict=(
                CompletionVerdict.from_dict(data["completion_verdict"])
                if data.get("completion_verdict") is not None
                else None
            ),
            deadline_at=float(data["deadline_at"]) if data.get("deadline_at") is not None else None,
            cancel_requested=bool(data.get("cancel_requested", False)),
            revision=int(data.get("revision", 1)),
            active_attempt_id=(
                str(data["active_attempt_id"])
                if data.get("active_attempt_id") is not None
                else None
            ),
            created_at=float(data.get("created_at", time.time())),
            updated_at=float(data.get("updated_at", time.time())),
            completed_at=(
                float(data["completed_at"]) if data.get("completed_at") is not None else None
            ),
            budget_state=dict(data.get("budget_state") or {}),
            approval_refs=tuple(str(a) for a in data.get("approval_refs", ())),
            pending_approval_id=(
                str(data["pending_approval_id"])
                if data.get("pending_approval_id") is not None
                else None
            ),
            memory_refs=tuple(str(m) for m in data.get("memory_refs", ())),
            retry_history=tuple(dict(r) for r in data.get("retry_history", ())),
            iteration_history=tuple(dict(i) for i in data.get("iteration_history", ())),
            max_tool_calls=(
                int(data["max_tool_calls"]) if data.get("max_tool_calls") is not None else None
            ),
            metadata=dict(data.get("metadata") or {}),
        )
