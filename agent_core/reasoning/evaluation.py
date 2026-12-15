"""Deterministic self-evaluation against explicit acceptance criteria."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from agent_core.errors import ValidationError
from agent_core.reasoning.models import EvaluationCriteria, EvaluationResult
from agent_core.reasoning._validators import validate_input


@runtime_checkable
class Evaluator(Protocol):
    def evaluate(self, output: str, criteria: EvaluationCriteria) -> EvaluationResult:
        """Assess output without executing additional work."""
        ...


class SelfEvaluator:
    """Case-insensitive deterministic text evaluator (no model call)."""

    @staticmethod
    def _bounded_label(value: str) -> str:
        return value if len(value) <= 4096 else value[:4078] + "...[truncated]"

    def evaluate(self, output: str, criteria: EvaluationCriteria) -> EvaluationResult:
        validate_input(output, field="evaluation output", max_len=100_000)
        if not isinstance(criteria, EvaluationCriteria):
            raise ValidationError("criteria must be EvaluationCriteria")
        normalized = output.casefold()
        satisfied: list[str] = []
        missing: list[str] = []
        total = 1  # minimum output length is always one explicit check

        if len(output) >= criteria.min_chars:
            satisfied.append(f"min_chars>={criteria.min_chars}")
        else:
            missing.append(f"min_chars>={criteria.min_chars}")

        total += len(criteria.required_terms) + len(criteria.any_of) + len(criteria.forbidden_terms)
        for term in criteria.required_terms:
            label = self._bounded_label(f"required:{term}")
            if term.casefold() in normalized:
                satisfied.append(label)
            else:
                missing.append(label)
        for index, group in enumerate(criteria.any_of):
            found = next((term for term in group if term.casefold() in normalized), None)
            if found is not None:
                satisfied.append(self._bounded_label(f"any_of[{index}]:{found}"))
            else:
                missing.append(self._bounded_label(f"any_of[{index}]:{'|'.join(group)}"))
        forbidden = []
        for term in criteria.forbidden_terms:
            if term.casefold() in normalized:
                forbidden.append(term)
                missing.append(self._bounded_label(f"forbidden:{term}"))
            else:
                satisfied.append(self._bounded_label(f"not_forbidden:{term}"))

        passed = not missing
        confidence = len(satisfied) / max(total, 1)
        return EvaluationResult(
            passed=passed,
            satisfied=tuple(satisfied),
            missing=tuple(missing),
            forbidden_matches=tuple(forbidden),
            output_length=len(output),
            confidence=confidence,
        )
