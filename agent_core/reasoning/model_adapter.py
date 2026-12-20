"""Production ReasoningDecisionModel adapter backed by canonical ModelRouter & BudgetLedger."""

from __future__ import annotations

import json
import math
import re
import time
import uuid
from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from agent_core.errors import (
    BudgetExceededError,
    ProviderError,
    ProviderTimeoutError,
    ValidationError,
)
from agent_core.providers.base import ModelMessage, ModelRequest, ModelRequirements
from agent_core.reasoning._validators import SecretRedactor
from agent_core.reasoning.lifecycle_models import (
    ClarificationCategory,
    ClarificationRequest,
    ReasoningAction,
    ReasoningPlan,
    ReasoningSession,
    ReasoningStep,
    ToolCallProposal,
    redact_value,
)

if TYPE_CHECKING:
    from agent_core.providers.intelligence import BudgetLedger
    from agent_core.providers.router import ModelRouter

_MAX_PROMPT_CHARS = 24_000
_ALLOWED_ACTION_KINDS = frozenset({"tool_call", "respond", "clarify", "replan", "fail", "block"})
_SAFE_UPSTREAM_CODE_RE = re.compile(r"^[A-Z][A-Z_]{0,31}$")


def _system_prompt(mode: str) -> str:
    """Return a mode-specific, explicit JSON contract for the reasoning model."""
    common = (
        "You are the Agent Core reasoning engine. Return exactly one JSON object and no prose "
        "or chain-of-thought. Do not include Markdown fences."
    )
    if mode == "plan":
        return (
            f"{common} The required plan JSON schema is: "
            '{"steps":[{"step_id":"string","description":"string",'
            '"action_type":"tool|analyze|synthesize|clarify",'
            '"tool_name":"string|null","arguments":{},"dependencies":["string"],'
            '"preconditions":["string"],"postconditions":["string"],'
            '"expected_outcome":"string","is_required":true,"fallback_step_id":"string|null"}],'
            '"rationale":"string"}. The top-level "steps" array is required and non-empty; '
            'each step requires non-empty "step_id" and "description". Other listed step '
            'fields are optional. Do not return a "kind" field in plan mode.'
        )
    return (
        f"{common} The required decide JSON schema has required string field "
        '"kind", whose allowed values are exactly '
        "['block', 'clarify', 'fail', 'replan', 'respond', 'tool_call']. "
        'For kind="tool_call", include "tool_call":{"tool_name":"string",'
        '"arguments":{}}. For kind="respond", include non-empty string "response". '
        'For kind="clarify", include "clarification":{"question":"string"}. '
        'For kind="replan", include "plan_revision":{"steps":[{"step_id":"string",'
        '"description":"string"}]}, with non-empty steps and each step requiring '
        'step_id and description. For kind="block" or kind="fail", include a string '
        '"error" or "rationale". Optional common fields are "rationale":"string", '
        '"confidence":number, "assumptions":["string"], and '
        '"constraints_checked":["string"].'
    )


def _safe_provider_error(exc: ProviderError) -> ProviderError:
    """Copy a provider failure with only redacted message and safe upstream metadata."""
    details = exc.details if isinstance(exc.details, dict) else {}
    raw_status = details.get("upstream_status")
    status = raw_status if type(raw_status) is int and 100 <= raw_status <= 599 else None
    raw_code = details.get("upstream_code")
    code: str | None = None
    if isinstance(raw_code, str):
        candidate = SecretRedactor.redact(raw_code).strip().upper()
        if _SAFE_UPSTREAM_CODE_RE.fullmatch(candidate):
            code = candidate
    # Provider message/cause fields can contain arbitrary upstream text. Surface only
    # normalized error class plus allowlisted structured metadata, never raw text.
    summary = f"{exc.code} ({exc.classification})"
    if status is not None:
        summary += f" upstream_status={status}"
    if code is not None:
        summary += f" upstream_code={code}"
    return type(exc)(
        summary,
        provider=exc.provider,
        upstream_status=status,
        upstream_code=code,
    )


def _extract_json_object(raw: str) -> dict[str, Any]:
    """Parse strictly one JSON object from model output (rejects prose/multiple docs)."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValidationError("model returned empty response; expected a single JSON object")
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            text = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"model returned malformed JSON: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise ValidationError("model output must be a single JSON object")
    return parsed


def _parse_plan(data: Mapping[str, Any], session: ReasoningSession) -> ReasoningPlan:
    steps_raw = data.get("steps")
    if not isinstance(steps_raw, list) or not steps_raw:
        raise ValidationError("plan JSON must contain a non-empty 'steps' list")
    steps: list[ReasoningStep] = []
    for idx, item in enumerate(steps_raw):
        if not isinstance(item, Mapping):
            raise ValidationError(f"plan steps[{idx}] must be an object")
        step_id = str(item.get("step_id") or f"s{idx + 1}").strip()
        desc = str(item.get("description") or "").strip()
        if not desc:
            raise ValidationError(f"plan steps[{idx}] missing non-empty 'description'")
        steps.append(
            ReasoningStep(
                step_id=step_id,
                description=desc,
                action_type=str(item.get("action_type", "tool")),
                tool_name=str(item["tool_name"]) if item.get("tool_name") else None,
                arguments=dict(item.get("arguments") or {}),
                dependencies=tuple(str(d) for d in item.get("dependencies", ())),
                preconditions=tuple(str(p) for p in item.get("preconditions", ())),
                postconditions=tuple(str(p) for p in item.get("postconditions", ())),
                expected_outcome=str(item.get("expected_outcome", "")),
                is_required=bool(item.get("is_required", True)),
                fallback_step_id=(
                    str(item["fallback_step_id"]) if item.get("fallback_step_id") else None
                ),
            )
        )
    plan = ReasoningPlan(
        plan_id=str(data.get("plan_id") or f"pln_{uuid.uuid4().hex[:12]}"),
        revision=int(data.get("revision", len(session.plan_history) + 1)),
        objective=session.objective,
        constraints=session.constraints,
        steps=tuple(steps),
        rationale=str(data.get("rationale", ""))[:2048],
    )
    plan.validate()
    return plan


def _parse_action(data: Mapping[str, Any], session: ReasoningSession) -> ReasoningAction:
    kind = str(data.get("kind") or "").strip()
    if kind not in _ALLOWED_ACTION_KINDS:
        raise ValidationError(
            f"invalid action kind {kind!r}; expected one of {sorted(_ALLOWED_ACTION_KINDS)}"
        )

    confidence_raw = data.get("confidence", 0.8)
    try:
        confidence = float(confidence_raw)
        if not math.isfinite(confidence):
            raise ValueError("non-finite")
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"invalid action confidence: {confidence_raw!r}") from exc
    confidence = max(0.0, min(1.0, confidence))

    rationale = str(data.get("rationale", ""))[:2048]
    assumptions = tuple(str(a) for a in data.get("assumptions", ()) if str(a).strip())
    constraints_checked = tuple(
        str(c) for c in data.get("constraints_checked", ()) if str(c).strip()
    )

    if kind == "tool_call":
        tc = data.get("tool_call")
        if not isinstance(tc, Mapping):
            raise ValidationError("tool_call action must include a 'tool_call' object")
        tool_name = str(tc.get("tool_name") or "").strip()
        if not tool_name:
            raise ValidationError("tool_call.tool_name must be a non-empty string")
        args = tc.get("arguments", {})
        if not isinstance(args, Mapping):
            raise ValidationError("tool_call.arguments must be an object")
        proposal = ToolCallProposal(
            call_id=str(tc.get("call_id") or f"call_{uuid.uuid4().hex[:12]}"),
            tool_name=tool_name,
            arguments=dict(args),
            correlation_id=str(tc.get("correlation_id") or f"cor_{uuid.uuid4().hex[:12]}"),
            idempotency_key=(
                str(tc["idempotency_key"]) if tc.get("idempotency_key") is not None else None
            ),
            step_id=str(tc["step_id"]) if tc.get("step_id") is not None else None,
            rationale=str(tc.get("rationale", rationale))[:1024],
        )
        return ReasoningAction(
            kind="tool_call",
            tool_call=proposal,
            rationale=rationale,
            confidence=confidence,
            assumptions=assumptions,
            constraints_checked=constraints_checked,
        )

    if kind == "respond":
        response = data.get("response")
        if not isinstance(response, str) or not response.strip():
            raise ValidationError("respond action must include a non-empty 'response' string")
        return ReasoningAction(
            kind="respond",
            response=response,
            rationale=rationale,
            confidence=confidence,
            assumptions=assumptions,
            constraints_checked=constraints_checked,
        )

    if kind == "clarify":
        clr = data.get("clarification")
        if not isinstance(clr, Mapping):
            raise ValidationError("clarify action must include a 'clarification' object")
        question = str(clr.get("question") or "").strip()
        if not question:
            raise ValidationError("clarification.question must be non-empty")
        cat_raw = str(clr.get("category") or ClarificationCategory.MISSING_INFO.value)
        try:
            category = ClarificationCategory(cat_raw)
        except ValueError:
            category = ClarificationCategory.MISSING_INFO
        return ReasoningAction(
            kind="clarify",
            clarification=ClarificationRequest(
                id=str(clr.get("id") or f"clr_{uuid.uuid4().hex[:12]}"),
                category=category,
                question=question,
                context_summary=str(clr.get("context_summary", session.objective))[:2048],
                options=tuple(str(o) for o in clr.get("options", ())),
                blocking=bool(clr.get("blocking", True)),
            ),
            rationale=rationale,
            confidence=confidence,
            assumptions=assumptions,
            constraints_checked=constraints_checked,
        )

    if kind == "replan":
        plan_data = data.get("plan_revision")
        if not isinstance(plan_data, Mapping):
            raise ValidationError("replan action must include a 'plan_revision' object")
        revised = _parse_plan(plan_data, session)
        return ReasoningAction(
            kind="replan",
            plan_revision=revised,
            rationale=rationale,
            confidence=confidence,
            assumptions=assumptions,
            constraints_checked=constraints_checked,
        )

    if kind == "block":
        return ReasoningAction(
            kind="block",
            response=str(data.get("response")) if data.get("response") is not None else None,
            rationale=rationale,
            error=str(data.get("error") or rationale or "blocked"),
            confidence=confidence,
            assumptions=assumptions,
            constraints_checked=constraints_checked,
        )

    # kind == "fail"
    return ReasoningAction(
        kind="fail",
        rationale=rationale,
        error=str(data.get("error") or rationale or "model declared failure"),
        confidence=confidence,
        assumptions=assumptions,
        constraints_checked=constraints_checked,
    )


class ModelRouterDecisionModel:
    """Routes reasoning planning and step decisions through canonical :class:`ModelRouter`.

    Uses the canonical :class:`BudgetLedger` for admission. When the router owns that
    same ledger, it is the sole reservation and settlement owner; otherwise this adapter
    retains a local reservation for compatibility with simpler router implementations.
    """

    def __init__(
        self,
        router: ModelRouter,
        *,
        budget_ledger: BudgetLedger | None = None,
        provider: str | None = None,
        model: str | None = None,
        max_output_tokens: int = 1024,
        estimated_input_tokens: int = 512,
        temperature: float = 0.0,
        default_timeout_seconds: float = 30.0,
        require_json_output: bool = False,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._router = router
        self._budget = budget_ledger
        self._provider = provider
        self._model = model
        self._max_output_tokens = max(64, int(max_output_tokens))
        self._estimated_input_tokens = max(1, int(estimated_input_tokens))
        self._temperature = float(temperature)
        self._default_timeout = max(0.1, float(default_timeout_seconds))
        self._require_json_output = require_json_output
        self._clock = clock

    def _timeout_for(self, session: ReasoningSession) -> float:
        if session.deadline_at is None:
            return self._default_timeout
        remaining = session.deadline_at - float(self._clock())
        if remaining <= 0:
            raise TimeoutError("deadline_exceeded before model call")
        return min(self._default_timeout, remaining)

    def _build_prompt(self, session: ReasoningSession, *, mode: str) -> str:
        payload = {
            "mode": mode,
            "session_id": session.session_id,
            "task_id": session.task_id,
            "objective": session.objective,
            "original_request": session.original_request,
            "constraints": list(session.constraints),
            "iteration": session.iteration,
            "max_iterations": session.max_iterations,
            "plan": session.plan.to_dict() if session.plan is not None else None,
            "completed_actions": list(session.completed_actions[-20:]),
            "recent_tool_results": [r.to_dict() for r in session.tool_results[-10:]],
            "evidence": [e.to_dict() for e in session.evidence[-15:]],
            "errors": list(session.errors[-10:]),
            "context": redact_value(session.context, max_str_len=2048),
        }
        serialized = json.dumps(payload, separators=(",", ":"), default=str)
        if len(serialized) > _MAX_PROMPT_CHARS:
            serialized = serialized[: _MAX_PROMPT_CHARS - 14] + "...[truncated]"
        return serialized

    def _invoke(self, session: ReasoningSession, *, mode: str) -> dict[str, Any]:
        timeout = self._timeout_for(session)
        scope_list = [f"agent:{session.agent_id}", f"task:{session.task_id or session.session_id}"]
        for meta_key, kind in (
            ("mission_id", "mission"),
            ("supervisor_id", "supervisor"),
            ("role", "role"),
        ):
            val = session.metadata.get(meta_key) if isinstance(session.metadata, dict) else None
            if isinstance(val, str) and val.strip():
                scope_list.append(f"{kind}:{val.strip()}")
        scopes = tuple(scope_list)
        reservation_id = f"rsv_rsn_{uuid.uuid4().hex[:12]}"
        router_owns_budget = (
            self._budget is not None
            and getattr(self._router, "budget_ledger", None) is self._budget
        )
        reserved = False

        if self._budget is not None:
            exceeded = self._budget.check_admission(scopes)
            if exceeded is not None:
                raise BudgetExceededError(
                    "Budget limit exceeded before reasoning model call",
                    details=dict(exceeded),
                )
            if not router_owns_budget:
                est_tokens = self._estimated_input_tokens + self._max_output_tokens
                self._budget.reserve(
                    reservation_id,
                    tokens=est_tokens,
                    cost_usd=Decimal("0"),
                    cost_known=False,
                    input_tokens=self._estimated_input_tokens,
                    output_tokens=self._max_output_tokens,
                    scopes=scopes,
                    provider=self._provider,
                    model=self._model,
                )
                reserved = True

        system_prompt = _system_prompt(mode)
        req = ModelRequest(
            request_id=f"mrq_{uuid.uuid4().hex[:12]}",
            messages=(ModelMessage(role="user", content=self._build_prompt(session, mode=mode)),),
            system=system_prompt,
            provider=self._provider,
            model=self._model,
            max_output_tokens=self._max_output_tokens,
            temperature=self._temperature,
            timeout_seconds=timeout,
            requirements=ModelRequirements(structured_output=self._require_json_output),
            response_format={"type": "json_object"},
            metadata={
                "reasoning_session_id": session.session_id,
                "task_id": session.task_id,
                "agent_id": session.agent_id,
                "mode": mode,
            },
        )
        try:
            routed = self._router.generate(req)
            resp = routed.response
        except TimeoutError:
            if reserved and self._budget is not None:
                self._budget.mark_uncertain(reservation_id)
            raise
        except ProviderError as exc:
            if reserved and self._budget is not None:
                if isinstance(exc, ProviderTimeoutError):
                    self._budget.mark_uncertain(reservation_id)
                else:
                    self._budget.release(reservation_id)
            raise _safe_provider_error(exc) from exc
        except Exception as exc:
            if reserved and self._budget is not None:
                self._budget.release(reservation_id)
            safe_message = SecretRedactor.redact(str(exc) or type(exc).__name__)
            raise RuntimeError(f"provider_error:{type(exc).__name__}:{safe_message}") from exc

        if reserved and self._budget is not None and not router_owns_budget:
            usage = getattr(resp, "usage", None)
            in_tok = int(getattr(usage, "input_tokens", 0) or 0) if usage is not None else 0
            out_tok = int(getattr(usage, "output_tokens", 0) or 0) if usage is not None else 0
            total_tok = (
                int(getattr(usage, "total_tokens", 0) or 0) if usage is not None else 0
            ) or (in_tok + out_tok)
            usage_source = "provider" if usage is not None and total_tok > 0 else "missing"
            self._budget.commit(
                reservation_id,
                actual_tokens=total_tok,
                actual_cost_usd=None,
                cost_known=False,
                actual_input_tokens=in_tok if usage is not None else None,
                actual_output_tokens=out_tok if usage is not None else None,
                usage_source=usage_source,
                pricing_status="unknown",
                scopes=scopes,
                provider=getattr(resp, "provider", self._provider),
                model=getattr(resp, "model", self._model),
            )

        return _extract_json_object(resp.content)

    def build_plan(self, session: ReasoningSession) -> ReasoningPlan | None:
        data = self._invoke(session, mode="plan")
        if data.get("steps") is None:
            return None
        return _parse_plan(data, session)

    def decide_next(self, session: ReasoningSession) -> ReasoningAction:
        data = self._invoke(session, mode="decide")
        return _parse_action(data, session)
