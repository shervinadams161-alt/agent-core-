"""Recovery decisions and reconciliation rules, as pure functions over persisted state.

Nothing here talks to a worker or the database. Given the state stored in a
checkpoint, :func:`plan_recovery` says what each step may do on resume, and
:func:`apply_reconciliation` says how an operator's resolution of an uncertain
step changes that state. The supervisor and the tests call the same functions,
so the rules are stated once.

Decision rules (per step, from persisted state only):

* A result is persisted and not parked            -> ``KEEP``   (never re-run)
* Result persisted with ``unknown_outcome``        -> ``RECONCILE`` (operator decides)
* Started, no result, idempotent                   -> ``RERUN`` (same idempotency key)
* Started, no result, not idempotent               -> ``RECONCILE`` (never auto-repeated)
* Not started                                      -> ``RUN``
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..errors import ConflictError, ValidationError
from .contracts import DelegationResult, DelegationState
from .durable import result_to_dict

UNKNOWN_OUTCOME = "unknown_outcome"
#: A step skipped only because its dependency's outcome is uncertain. Not final.
DEPENDENCY_UNCERTAIN = "dependency_uncertain"
RECONCILED_FAILED = "reconciled_failed"
MAX_RECONCILE_OUTPUT = 64 * 1024


class RecoveryAction(StrEnum):
    KEEP = "keep"
    RUN = "run"
    RERUN = "rerun"
    RECONCILE = "reconcile"


class Resolution(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    RERUN = "rerun"


@dataclass(frozen=True, slots=True)
class StepPlan:
    step_id: str
    action: RecoveryAction
    reason: str


def idempotency_key(coordination_id: str, step_id: str) -> str:
    """Stable key for one step of one mission.

    The same key is sent on every attempt, on failover, and after a restart, so a
    worker that supports idempotency can recognise a repeated request. Derived by
    hash so it contains no caller-controlled characters.
    """
    digest = hashlib.sha256(f"{coordination_id}\x1f{step_id}".encode()).hexdigest()
    return f"idem_{digest[:32]}"


def plan_recovery(
    state: Mapping[str, Any],
    step_ids: Sequence[str],
    idempotent: Mapping[str, bool],
) -> dict[str, StepPlan]:
    """Decide what each step may do on resume. Pure; reads only ``state``."""
    results = dict(state.get("results", {}))
    started = set(state.get("started", []))
    plans: dict[str, StepPlan] = {}
    for sid in step_ids:
        data = results.get(sid)
        if data is not None and data.get("state") != DelegationState.WAITING.value:
            if data.get("error_code") == UNKNOWN_OUTCOME:
                plans[sid] = StepPlan(sid, RecoveryAction.RECONCILE, "outcome unknown")
            else:
                plans[sid] = StepPlan(sid, RecoveryAction.KEEP, "finished before interruption")
        elif sid in started:
            if idempotent.get(sid, False):
                plans[sid] = StepPlan(
                    sid, RecoveryAction.RERUN, "started, not finished; idempotent"
                )
            else:
                plans[sid] = StepPlan(
                    sid, RecoveryAction.RECONCILE, "started, not finished; not idempotent"
                )
        else:
            plans[sid] = StepPlan(sid, RecoveryAction.RUN, "not started")
    return plans


def apply_reconciliation(
    state: Mapping[str, Any],
    step_id: str,
    *,
    resolution: Resolution,
    idempotent: bool,
    coordination_id: str,
    output: str = "",
) -> dict[str, Any]:
    """Return a new state with one uncertain step resolved. The input is not modified.

    * ``succeeded`` needs the output the operator verified. The result keeps
      ``side_effects_possible`` set, because the effect did happen at some point.
    * ``failed`` records the step as failed and does not retry it.
    * ``rerun`` is allowed only for idempotent steps. It drops the stored outcome, so
      the next resume repeats the step under its idempotency key.
    """
    new_state: dict[str, Any] = _deep_copy(state)
    results: dict[str, Any] = new_state.setdefault("results", {})
    current = results.get(step_id)
    if current is None or current.get("error_code") != UNKNOWN_OUTCOME:
        raise ConflictError(
            "step has no unknown outcome to reconcile",
            details={"step_id": step_id},
        )
    if resolution is Resolution.RERUN:
        if not idempotent:
            raise ValidationError(
                "a non-idempotent step cannot be re-run after an uncertain outcome; "
                "reconcile it as succeeded or failed",
                details={"step_id": step_id},
            )
        del results[step_id]
        new_state["started"] = [s for s in new_state.get("started", []) if s != step_id]
        _note(new_state, step_id, "rerun")
        return new_state
    if resolution is Resolution.SUCCEEDED:
        if not isinstance(output, str) or not output.strip():
            raise ValidationError(
                "reconciling a step as succeeded requires the verified output",
                details={"step_id": step_id},
            )
        if len(output.encode("utf-8")) > MAX_RECONCILE_OUTPUT:
            raise ValidationError("reconciled output is too large", details={"step_id": step_id})
        reconciled = DelegationResult(
            step_id=step_id,
            agent_id="reconciled",
            succeeded=True,
            output=output,
            verified=False,
            state=DelegationState.SUCCEEDED,
            side_effects_possible=True,
            coordination_id=coordination_id,
        )
    else:
        reconciled = DelegationResult(
            step_id=step_id,
            agent_id="reconciled",
            succeeded=False,
            error="outcome reconciled as failed by an operator",
            error_code=RECONCILED_FAILED,
            state=DelegationState.FAILED,
            side_effects_possible=True,
            coordination_id=coordination_id,
        )
    results[step_id] = result_to_dict(reconciled)
    _note(new_state, step_id, resolution.value)
    return new_state


def _note(state: dict[str, Any], step_id: str, resolution: str) -> None:
    recovery = state.setdefault("recovery", {})
    log = recovery.setdefault("reconciliations", {})
    log[step_id] = resolution


def _deep_copy(state: Mapping[str, Any]) -> dict[str, Any]:
    import copy

    return copy.deepcopy(dict(state))
