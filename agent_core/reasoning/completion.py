"""Dedicated evidence-based completion and self-evaluation verifier."""

from __future__ import annotations

from agent_core.reasoning.lifecycle_models import (
    CompletionVerdict,
    ReasoningOutcome,
    ReasoningSession,
)


class CompletionEvaluator:
    """Verify objective completion from execution evidence, never model claims alone."""

    def __init__(
        self,
        *,
        uncertainty_threshold: float = 0.6,
        require_tool_evidence_for_tool_steps: bool = True,
    ) -> None:
        self.uncertainty_threshold = max(0.0, min(1.0, uncertainty_threshold))
        self.require_tool_evidence_for_tool_steps = require_tool_evidence_for_tool_steps

    def evaluate(
        self,
        session: ReasoningSession,
        *,
        proposed_response: str | None = None,
        proposed_confidence: float = 0.8,
        assumptions: tuple[str, ...] = (),
        constraints_checked: tuple[str, ...] = (),
    ) -> CompletionVerdict:
        """Assess whether ``session`` has verified evidence to be marked completed."""
        if session.cancel_requested:
            return CompletionVerdict(
                outcome=ReasoningOutcome.CANCELLED,
                objective_achieved=False,
                confidence=0.0,
                required_actions_met=False,
                tool_evidence_present=False,
                constraints_satisfied=False,
                rationale="Session was cancelled before completion.",
            )

        verified_facts = tuple(
            ev.summary for ev in session.evidence if ev.verified and ev.kind != "assumption"
        )
        all_assumptions = list(assumptions)
        for ev in session.evidence:
            if (ev.kind == "assumption" or not ev.verified) and ev.summary not in all_assumptions:
                all_assumptions.append(ev.summary)

        # Check required plan steps
        incomplete_steps: list[str] = []
        requires_tool_evidence = False
        if session.plan is not None:
            for step in session.plan.steps:
                if step.is_required and step.status != "succeeded":
                    incomplete_steps.append(step.step_id)
                if step.is_required and step.action_type == "tool" and step.tool_name:
                    requires_tool_evidence = True

        # Check tool evidence
        successful_tool_results = [tr for tr in session.tool_results if tr.ok]
        failed_tool_results = [
            tr for tr in session.tool_results if not tr.ok and tr.status != "duplicate"
        ]
        tool_evidence_present = bool(successful_tool_results) or not requires_tool_evidence
        if self.require_tool_evidence_for_tool_steps and requires_tool_evidence:
            tool_evidence_present = bool(successful_tool_results)

        # Detect contradictory evidence (same source both verified=True and verified=False)
        contradictions: list[str] = []
        by_source: dict[str, set[bool]] = {}
        substantive = [
            ev
            for ev in session.evidence
            if ev.kind in ("tool_result", "verified_fact", "user_input")
            and "failed (duplicate):" not in ev.summary
        ]
        for ev in substantive:
            by_source.setdefault(ev.source, set()).add(bool(ev.verified))
        for src, flags in by_source.items():
            if True in flags and False in flags:
                # A contradiction remains unresolved when latest evidence is unverified.
                latest_for_src = [ev for ev in substantive if ev.source == src][-1]
                if not latest_for_src.verified:
                    contradictions.append(f"contradictory_evidence:{src}")

        # Check constraints
        missing_constraints: list[str] = []
        if session.constraints:
            checked_set = {c.casefold().strip() for c in constraints_checked}
            # Require an explicit check; keyword mentions in evidence do not count.
            # unless caller provided no constraint declarations at all.
            for constraint in session.constraints:
                if constraint.casefold().strip() not in checked_set:
                    missing_constraints.append(constraint)
        constraints_satisfied = not missing_constraints

        unresolved_errors = list(session.errors)
        for tr in failed_tool_results:
            # Only treat as unresolved if no later successful call to the same tool exists
            if not any(
                ok.tool_name == tr.tool_name and ok.timestamp >= tr.timestamp
                for ok in successful_tool_results
            ):
                unresolved_errors.append(f"{tr.tool_name}:{tr.error_code or tr.status}")

        required_actions_met = not incomplete_steps
        uncertainty_reasons: list[str] = []
        if proposed_confidence < self.uncertainty_threshold:
            uncertainty_reasons.append(
                f"confidence {proposed_confidence:.2f} below threshold "
                f"{self.uncertainty_threshold:.2f}"
            )
        if not tool_evidence_present:
            uncertainty_reasons.append("required tool actions lack verified tool evidence")
        if missing_constraints:
            uncertainty_reasons.append(f"unverified constraints: {', '.join(missing_constraints)}")
        if contradictions:
            uncertainty_reasons.extend(contradictions)

        has_response = bool(proposed_response and proposed_response.strip())
        objective_achieved = (
            has_response
            and required_actions_met
            and tool_evidence_present
            and constraints_satisfied
            and not unresolved_errors
            and not uncertainty_reasons
        )

        # Choose accurate outcome state — never blindly trust a model success message.
        if objective_achieved:
            outcome = ReasoningOutcome.COMPLETED
            rationale = (
                "All required actions executed, verified evidence collected, "
                "and constraints satisfied."
            )
        elif session.completed_actions and (
            incomplete_steps or unresolved_errors or not constraints_satisfied
        ):
            outcome = ReasoningOutcome.PARTIALLY_COMPLETED
            reasons: list[str] = []
            if incomplete_steps:
                reasons.append(f"incomplete steps: {', '.join(incomplete_steps)}")
            if unresolved_errors:
                reasons.append(f"unresolved errors: {', '.join(unresolved_errors[:5])}")
            if missing_constraints:
                reasons.append(f"unverified constraints: {', '.join(missing_constraints[:5])}")
            if not tool_evidence_present:
                reasons.append("missing verified tool evidence")
            rationale = "Partial progress completed; " + "; ".join(reasons)
        elif not tool_evidence_present and requires_tool_evidence:
            outcome = ReasoningOutcome.BLOCKED
            rationale = (
                "Cannot mark completed from response text alone: required tool steps "
                "have no verified execution evidence."
            )
        elif unresolved_errors and not session.completed_actions:
            outcome = ReasoningOutcome.FAILED
            rationale = (
                f"Objective failed due to unresolved errors: {', '.join(unresolved_errors[:5])}"
            )
        else:
            outcome = (
                ReasoningOutcome.PARTIALLY_COMPLETED if has_response else ReasoningOutcome.FAILED
            )
            rationale = "Insufficient evidence to confirm full objective completion: " + (
                "; ".join(uncertainty_reasons) if uncertainty_reasons else "no response produced"
            )

        return CompletionVerdict(
            outcome=outcome,
            objective_achieved=objective_achieved,
            confidence=max(0.0, min(1.0, float(proposed_confidence))),
            required_actions_met=required_actions_met,
            tool_evidence_present=tool_evidence_present,
            constraints_satisfied=constraints_satisfied,
            verified_facts=verified_facts,
            assumptions=tuple(all_assumptions),
            incomplete_steps=tuple(incomplete_steps),
            unresolved_errors=tuple(unresolved_errors),
            uncertainty_reasons=tuple(uncertainty_reasons),
            rationale=rationale,
        )
