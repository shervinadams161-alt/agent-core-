"""Tool-aware reasoning adapter integrating cleanly with canonical ToolRegistry controls."""

from __future__ import annotations

import inspect
import json
import logging
import time
import uuid
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from agent_core.errors import ApprovalExpiredError, ConflictError, ToolNotFoundError
from agent_core.models import ApprovalStatus
from agent_core.reasoning.lifecycle_models import (
    EvidenceItem,
    NormalizedToolResult,
    ToolCallProposal,
    redact_value,
)
from agent_core.tools.base import ToolContext

if TYPE_CHECKING:
    from agent_core.agents.service import AgentService
    from agent_core.events.bus import EventBus
    from agent_core.tasks.approvals import ApprovalService
    from agent_core.tools.intelligence import SqliteToolIdempotencyStore, ToolIdempotencyStore
    from agent_core.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

# Callable hooks that allow callers to plug in canonical ApprovalService / BudgetLedger checks
# without introducing circular imports or bypassing any governance control.
# ``approval_check`` may accept either:
#   (agent_id, tool_name, arguments)
# or:
#   (agent_id, tool_name, arguments, *, task_id=..., session_id=...)
ApprovalCheck = Callable[..., tuple[bool, str | None]]
BudgetCheck = Callable[[str, str, Mapping[str, Any]], tuple[bool, str | None]]


def make_canonical_approval_check(
    approval_service: ApprovalService,
) -> ApprovalCheck:
    """Build a fail-closed approval verifier backed by canonical :class:`ApprovalService`.

    Checks persisted, unexpired ``APPROVED`` approval records bound to the exact
    ``(task_id, agent_id, session_id, tool_name, arguments)`` invocation and atomically
    consumes the single-use approval before allowing execution.
    """

    def _verify(
        agent_id: str,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        task_id: str = "",
        session_id: str = "",
    ) -> tuple[bool, str | None]:
        if not task_id:
            return False, f"Approval verification requires task_id for tool {tool_name!r}"
        approval = approval_service.latest_for_task_tool(
            task_id,
            tool_name,
            arguments=dict(arguments),
        )
        if approval is None:
            return False, f"No persisted approval record found for tool {tool_name!r}"
        if approval.agent_id != agent_id:
            return (
                False,
                f"Approval {approval.id!r} belongs to agent {approval.agent_id!r}, "
                f"not {agent_id!r}",
            )
        if session_id and approval.session_id and approval.session_id != session_id:
            return (
                False,
                f"Approval {approval.id!r} belongs to session {approval.session_id!r}, "
                f"not {session_id!r}",
            )
        if approval.status is not ApprovalStatus.APPROVED:
            return (
                False,
                f"Approval {approval.id!r} is in status {approval.status.value!r}, not 'approved'",
            )
        try:
            approval_service.consume(approval.id)
        except (ConflictError, ApprovalExpiredError) as exc:
            return False, f"Approval {approval.id!r} could not be consumed: {exc}"
        return True, approval.id

    return _verify


def _invoke_approval_check(
    check: ApprovalCheck,
    agent_id: str,
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    task_id: str,
    session_id: str,
) -> tuple[bool, str | None]:
    """Invoke ``check`` passing context kwargs when supported, failing closed on bad returns."""
    try:
        sig = inspect.signature(check)
        params = sig.parameters
        accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {}
        if accepts_var_kw or "task_id" in params:
            kwargs["task_id"] = task_id
        if accepts_var_kw or "session_id" in params:
            kwargs["session_id"] = session_id
        raw = check(agent_id, tool_name, arguments, **kwargs)
    except Exception as exc:
        logger.warning(
            "reasoning.approval_check_error",
            extra={"agent_id": agent_id, "tool": tool_name, "error_type": type(exc).__name__},
        )
        return False, f"Approval verification failed: {type(exc).__name__}"

    if not isinstance(raw, tuple) or len(raw) != 2 or type(raw[0]) is not bool:
        logger.warning(
            "reasoning.approval_check_invalid_proof",
            extra={"agent_id": agent_id, "tool": tool_name},
        )
        return False, "Approval check returned invalid proof format (expected (bool, str | None))"

    approved, detail = raw
    if detail is not None and not isinstance(detail, str):
        detail = str(detail)
    return approved, detail


class ToolFeedbackExecutor:
    """Validate, authorize, execute, and normalize tool calls for iterative reasoning.

    Never bypasses ``ToolRegistry`` enable state, capability tokens, input/output
    schema validation, agent ``allowed_tools``, approval checks, or budget checks.

    Fail-closed approval contract:
      - Tools declaring ``requires_approval`` (``sensitive=True`` or ``risk >= high``)
        are **never** granted an execution capability unless a verified approval
        check (explicit ``approval_check`` or canonical ``ApprovalService``) returns
        strict ``(True, ...)`` for the exact ``(task_id, agent_id, session_id, tool, args)``
        invocation.
      - Non-approval tools execute with ``execution_capability=None``.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        agent_service: AgentService | None = None,
        idempotency_store: ToolIdempotencyStore | SqliteToolIdempotencyStore | None = None,
        approval_service: ApprovalService | None = None,
        approval_check: ApprovalCheck | None = None,
        budget_check: BudgetCheck | None = None,
        events: EventBus | None = None,
        max_output_chars: int = 8192,
        default_timeout_seconds: float | None = 30.0,
        max_idempotent_retries: int = 1,
    ) -> None:
        self._registry = registry
        self._agents = agent_service
        self._idempotency = idempotency_store
        self._approval_service = approval_service
        if approval_check is not None:
            self._approval_check: ApprovalCheck | None = approval_check
        elif approval_service is not None:
            self._approval_check = make_canonical_approval_check(approval_service)
        else:
            self._approval_check = None
        self._budget_check = budget_check
        self._events = events
        self._max_output_chars = max(64, max_output_chars)
        self._default_timeout = default_timeout_seconds
        self._max_idempotent_retries = max(0, min(max_idempotent_retries, 3))

    @property
    def approval_check(self) -> ApprovalCheck | None:
        """Configured approval verifier (None fails closed on approval-gated tools)."""
        return self._approval_check

    def _truncate_output(self, output: Any) -> tuple[Any, bool, int]:
        if output is None:
            return None, False, 0
        serialized = json.dumps(output, default=str) if not isinstance(output, str) else output
        orig_len = len(serialized)
        if orig_len <= self._max_output_chars:
            return redact_value(output, max_str_len=self._max_output_chars), False, orig_len
        truncated_text = serialized[: self._max_output_chars - 14] + "...[truncated]"
        return redact_value(truncated_text, max_str_len=self._max_output_chars), True, orig_len

    def _apply_schema_defaults(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        spec = self._registry.spec(tool_name)
        schema = spec.input_schema if isinstance(spec.input_schema, dict) else {}
        props = schema.get("properties", {}) if isinstance(schema, dict) else {}
        enriched = dict(args)
        if isinstance(props, dict):
            for prop_name, prop_schema in props.items():
                if (
                    prop_name not in enriched
                    and isinstance(prop_schema, dict)
                    and "default" in prop_schema
                ):
                    enriched[prop_name] = prop_schema["default"]
        return enriched

    def _make_evidence(self, result: NormalizedToolResult) -> EvidenceItem:
        if result.ok:
            summary = f"tool {result.tool_name} succeeded: {result.output}"
        else:
            summary = (
                f"tool {result.tool_name} failed ({result.status}): "
                f"{result.error_message or result.error_code or 'unknown error'}"
            )
        if len(summary) > 1024:
            summary = summary[:1010] + "...[truncated]"
        return EvidenceItem(
            evidence_id=f"ev_{uuid.uuid4().hex[:12]}",
            source=result.tool_name,
            kind="tool_result",
            summary=summary,
            correlation_id=result.correlation_id,
            verified=result.ok and result.verified_evidence,
            timestamp=result.timestamp,
        )

    def _approval_blocked(
        self,
        proposal: ToolCallProposal,
        *,
        correlation_id: str,
        agent_id: str,
        task_id: str,
        session_id: str,
        reason: str,
        error_code: str = "approval_required",
    ) -> tuple[NormalizedToolResult, EvidenceItem]:
        logger.warning(
            "reasoning.tool_approval_blocked",
            extra={
                "agent_id": agent_id,
                "task_id": task_id,
                "session_id": session_id,
                "tool": proposal.tool_name,
                "error_code": error_code,
                "reason": reason,
                "correlation_id": correlation_id,
            },
        )
        res = NormalizedToolResult(
            call_id=proposal.call_id,
            tool_name=proposal.tool_name,
            correlation_id=correlation_id,
            ok=False,
            status="approval_required",
            error_code=error_code,
            error_message=reason,
            verified_evidence=False,
        )
        return res, self._make_evidence(res)

    def execute_proposal(
        self,
        proposal: ToolCallProposal,
        *,
        task_id: str,
        agent_id: str,
        session_id: str,
        seen_fingerprints: set[str] | None = None,
        allow_duplicate: bool = False,
        timeout_seconds: float | None = None,
    ) -> tuple[NormalizedToolResult, EvidenceItem]:
        """Execute a single structured tool-call proposal with full guardrails."""
        correlation_id = proposal.correlation_id or f"cor_{uuid.uuid4().hex[:12]}"
        start = time.monotonic()

        # 1. Malformed proposal validation
        if not isinstance(proposal.tool_name, str) or not proposal.tool_name.strip():
            res = NormalizedToolResult(
                call_id=proposal.call_id,
                tool_name=str(proposal.tool_name),
                correlation_id=correlation_id,
                ok=False,
                status="invalid_args",
                error_code="malformed_tool_call",
                error_message="Tool call name must be a non-empty string",
                verified_evidence=False,
            )
            return res, self._make_evidence(res)

        if not isinstance(proposal.arguments, Mapping):
            res = NormalizedToolResult(
                call_id=proposal.call_id,
                tool_name=proposal.tool_name,
                correlation_id=correlation_id,
                ok=False,
                status="invalid_args",
                error_code="malformed_tool_call",
                error_message="Tool call arguments must be a mapping/object",
                verified_evidence=False,
            )
            return res, self._make_evidence(res)

        # 2. Availability / enabled checks
        try:
            spec = self._registry.spec(proposal.tool_name)
        except ToolNotFoundError:
            res = NormalizedToolResult(
                call_id=proposal.call_id,
                tool_name=proposal.tool_name,
                correlation_id=correlation_id,
                ok=False,
                status="unavailable",
                error_code="tool_not_found",
                error_message=f"Tool {proposal.tool_name!r} is not registered",
                verified_evidence=False,
            )
            return res, self._make_evidence(res)

        if not self._registry.is_enabled(proposal.tool_name):
            res = NormalizedToolResult(
                call_id=proposal.call_id,
                tool_name=proposal.tool_name,
                correlation_id=correlation_id,
                ok=False,
                status="disabled",
                error_code="tool_disabled",
                error_message=f"Tool {proposal.tool_name!r} is disabled",
                verified_evidence=False,
            )
            return res, self._make_evidence(res)

        # 3. Authorization check via canonical AgentService.allowed_tools
        if self._agents is not None:
            agent = self._agents.get(agent_id)
            if proposal.tool_name not in agent.allowed_tools:
                res = NormalizedToolResult(
                    call_id=proposal.call_id,
                    tool_name=proposal.tool_name,
                    correlation_id=correlation_id,
                    ok=False,
                    status="denied",
                    error_code="permission_denied",
                    error_message=(
                        f"Agent {agent_id!r} is not authorized to invoke tool "
                        f"{proposal.tool_name!r}"
                    ),
                    verified_evidence=False,
                )
                return res, self._make_evidence(res)

        # 4. Input schema validation (explicit defaults only)
        args = self._apply_schema_defaults(proposal.tool_name, dict(proposal.arguments))
        try:
            self._registry.validate(proposal.tool_name, args)
        except Exception as exc:
            res = NormalizedToolResult(
                call_id=proposal.call_id,
                tool_name=proposal.tool_name,
                correlation_id=correlation_id,
                ok=False,
                status="invalid_args",
                error_code="invalid_arguments",
                error_message=str(exc),
                verified_evidence=False,
            )
            return res, self._make_evidence(res)

        # 5. Duplicate-action guard (fingerprint check)
        fp = proposal.fingerprint()
        if not allow_duplicate and seen_fingerprints is not None and fp in seen_fingerprints:
            res = NormalizedToolResult(
                call_id=proposal.call_id,
                tool_name=proposal.tool_name,
                correlation_id=correlation_id,
                ok=False,
                status="duplicate",
                error_code="duplicate_action_prevented",
                error_message=(
                    f"Tool call {proposal.tool_name!r} with identical arguments "
                    "was already executed"
                ),
                verified_evidence=False,
            )
            return res, self._make_evidence(res)

        # Check budget before consuming single-use approval so denial never burns it.
        if self._budget_check is not None:
            allowed, reason = self._budget_check(agent_id, proposal.tool_name, args)
            if not allowed:
                res = NormalizedToolResult(
                    call_id=proposal.call_id,
                    tool_name=proposal.tool_name,
                    correlation_id=correlation_id,
                    ok=False,
                    status="budget_exceeded",
                    error_code="budget_exceeded",
                    error_message=reason
                    or f"Budget limit exceeded for tool {proposal.tool_name!r}",
                    verified_evidence=False,
                )
                return res, self._make_evidence(res)

        # 7. Idempotency cache lookup (if store configured & key provided)
        idem_key = proposal.idempotency_key
        is_idempotent = bool(getattr(spec, "idempotent", False) or idem_key)
        if self._idempotency is not None and idem_key:
            found, cached = self._idempotency.get(idem_key)
            if found and isinstance(cached, Mapping):
                output, truncated, orig_len = self._truncate_output(cached.get("output"))
                cached_ok = bool(cached.get("ok", False))
                cached_error = cached.get("error")
                res = NormalizedToolResult(
                    call_id=proposal.call_id,
                    tool_name=proposal.tool_name,
                    correlation_id=correlation_id,
                    ok=cached_ok,
                    status="succeeded" if cached_ok else "failed",
                    output=output,
                    error_code=(
                        cached_error.get("code") if isinstance(cached_error, Mapping) else None
                    ),
                    error_message=(
                        cached_error.get("message") if isinstance(cached_error, Mapping) else None
                    ),
                    duration_ms=(time.monotonic() - start) * 1000.0,
                    truncated=truncated,
                    original_size=orig_len,
                    attempts=0,
                    idempotent=True,
                    from_cache=True,
                    verified_evidence=cached_ok,
                )
                return res, self._make_evidence(res)

        # 8. Fail-closed Approval Gate — NEVER call _grant_execution without verified approval.
        requires_approval = bool(
            getattr(spec, "requires_approval", False) or getattr(spec, "sensitive", False)
        )
        approval_verified = False
        if requires_approval and self._approval_check is None:
            return self._approval_blocked(
                proposal,
                correlation_id=correlation_id,
                agent_id=agent_id,
                task_id=task_id,
                session_id=session_id,
                reason=(
                    f"Tool {proposal.tool_name!r} requires approval, "
                    "but no approval verifier is configured (fail closed)"
                ),
                error_code="approval_required",
            )

        if requires_approval:
            assert self._approval_check is not None
            approved, reason = _invoke_approval_check(
                self._approval_check,
                agent_id,
                proposal.tool_name,
                args,
                task_id=task_id,
                session_id=session_id,
            )
            if not approved:
                return self._approval_blocked(
                    proposal,
                    correlation_id=correlation_id,
                    agent_id=agent_id,
                    task_id=task_id,
                    session_id=session_id,
                    reason=reason or f"Tool {proposal.tool_name!r} requires approval",
                    error_code="approval_required",
                )
            approval_verified = True

        # 9. Canonical ToolRegistry execution.
        # Issue _grant_execution capability ONLY for approval-gated tools with verified approval.
        # Approval-gated tools are executed at most once per consumed approval (no blind retries).
        effective_timeout = (
            timeout_seconds if timeout_seconds is not None else self._default_timeout
        )
        max_attempts = (
            1 if requires_approval else ((1 + self._max_idempotent_retries) if is_idempotent else 1)
        )
        last_tool_result = None
        last_duration = 0.0
        attempts = 0
        for attempt in range(1, max_attempts + 1):
            attempts = attempt
            cap = (
                self._registry._grant_execution(proposal.tool_name)
                if (requires_approval and approval_verified)
                else None
            )
            ctx = ToolContext(
                agent_id=agent_id,
                session_id=session_id,
                task_id=task_id,
                trace_id=correlation_id,
            )
            tool_result, duration_ms = self._registry.execute(
                proposal.tool_name,
                args,
                ctx,
                timeout_seconds=effective_timeout,
                execution_capability=cap,
            )
            last_tool_result = tool_result
            last_duration += duration_ms
            if tool_result.ok:
                break
            err_code = (
                tool_result.error.get("code") if isinstance(tool_result.error, dict) else None
            )
            # Never blindly retry timed-out calls (prevents overlapping non-preemptable threads).
            if err_code in (
                "tool_timeout",
                "tool_disabled",
                "invalid_arguments",
                "invalid_output",
                "permission_denied",
                "approval_required",
                "execution_unauthorized",
            ):
                break

        assert last_tool_result is not None
        if self._idempotency is not None and idem_key and last_tool_result.ok:
            self._idempotency.put(idem_key, last_tool_result.to_dict())

        if seen_fingerprints is not None and last_tool_result.ok:
            seen_fingerprints.add(fp)

        err_code = (
            last_tool_result.error.get("code") if isinstance(last_tool_result.error, dict) else None
        )
        err_msg = (
            last_tool_result.error.get("message")
            if isinstance(last_tool_result.error, dict)
            else None
        )
        if last_tool_result.ok:
            status = "succeeded"
        elif err_code == "tool_timeout":
            status = "timed_out"
        elif err_code == "tool_disabled":
            status = "disabled"
        elif err_code == "invalid_arguments":
            status = "invalid_args"
        elif err_code == "approval_required":
            status = "approval_required"
        else:
            status = "failed"

        output, truncated, orig_len = self._truncate_output(last_tool_result.output)
        normalized = NormalizedToolResult(
            call_id=proposal.call_id,
            tool_name=proposal.tool_name,
            correlation_id=correlation_id,
            ok=last_tool_result.ok,
            status=status,
            output=output,
            error_code=err_code,
            error_message=err_msg,
            duration_ms=last_duration,
            truncated=truncated,
            original_size=orig_len,
            attempts=attempts,
            idempotent=is_idempotent,
            from_cache=False,
            verified_evidence=last_tool_result.ok,
        )
        return normalized, self._make_evidence(normalized)
