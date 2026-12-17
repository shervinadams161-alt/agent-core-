"""Programmatic step gates: post-step expectations over a step's own output.

A step in a tool plan (or in a multi-step plan compiled to one) may declare
``expect``: a small, deterministic predicate language evaluated over the
step's *own* output.  The runtime evaluates every gate **after** the tool
succeeded and **before** the step is checkpointed as ``succeeded``; a violated
gate fails the step and the task with ``error.code = "expectation_failed"`` —
a deterministic failure that is never retried automatically.  This turns
"check the result before continuing" into an explicit, verifiable contract
instead of a prompt instruction.

The language is plain JSON (persisted with the step, no code execution):

* a single condition object, or a non-empty list of condition objects (all
  must hold);
* every condition may name a ``path`` into the step output (dot/bracket
  notation, the same syntax ``$from`` references use — ``"a.b[0]"``; an empty
  or missing ``path`` means the whole output);
* operators: ``equals`` (JSON equality), ``exists`` (path resolvable),
  ``contains`` (substring of a string / member of a list), ``in`` (member of
  a literal list), and the numeric comparisons ``gte`` / ``lte`` / ``gt`` /
  ``lt``.  Multiple operators in one condition must all hold.

Unknown keys, empty conditions and malformed operands are rejected at parse
time (:class:`~agent_core.errors.ValidationError`), so an invalid gate is
never persisted or executed.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

from ..errors import ValidationError

MAX_CONDITIONS = 20
MAX_PATH_LENGTH = 256

_PATH_TOKEN_RE = re.compile(r"[^.\[\]]+")
_OPERATORS = frozenset({"equals", "exists", "contains", "in", "gte", "lte", "gt", "lt"})
_CONDITION_KEYS = _OPERATORS | {"path"}


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _validate_condition(raw: Any, *, index: int) -> dict[str, Any]:
    path = f"$.expect[{index}]" if index >= 0 else "$.expect"
    if not isinstance(raw, dict):
        raise ValidationError(
            f"{path} must be an object", details={"path": path, "reason": "expected_object"}
        )
    unknown = sorted(set(raw) - _CONDITION_KEYS)
    if unknown:
        raise ValidationError(
            f"{path} has unknown keys: {unknown}",
            details={"path": path, "unknown": unknown},
        )
    operators = set(raw) & _OPERATORS
    if not operators:
        raise ValidationError(f"{path} must declare at least one operator", details={"path": path})
    condition: dict[str, Any] = {}
    spec = raw.get("path", "")
    if not isinstance(spec, str):
        raise ValidationError(f"{path}.path must be a string", details={"path": f"{path}.path"})
    if len(spec) > MAX_PATH_LENGTH:
        raise ValidationError(
            f"{path}.path supports at most {MAX_PATH_LENGTH} characters",
            details={"path": f"{path}.path", "max_length": MAX_PATH_LENGTH},
        )
    if spec:
        condition["path"] = spec
    if "equals" in raw:
        condition["equals"] = raw["equals"]
    if "exists" in raw:
        if not isinstance(raw["exists"], bool):
            raise ValidationError(
                f"{path}.exists must be a boolean", details={"path": f"{path}.exists"}
            )
        condition["exists"] = raw["exists"]
    if "contains" in raw:
        value = raw["contains"]
        if not isinstance(value, str | list | dict | int | float | bool | type(None)):
            raise ValidationError(
                f"{path}.contains must be a JSON value", details={"path": f"{path}.contains"}
            )
        if isinstance(value, float) and not math.isfinite(value):
            raise ValidationError(
                f"{path}.contains must be a finite JSON number",
                details={"path": f"{path}.contains"},
            )
        condition["contains"] = value
    if "in" in raw:
        allowed = raw["in"]
        if not isinstance(allowed, list) or not allowed or len(allowed) > 1000:
            raise ValidationError(
                f"{path}.in must be a non-empty array of at most 1000 values",
                details={"path": f"{path}.in"},
            )
        condition["in"] = list(allowed)
    for name in ("gte", "lte", "gt", "lt"):
        if name not in raw:
            continue
        value = raw[name]
        if not _is_number(value):
            raise ValidationError(
                f"{path}.{name} must be a finite number", details={"path": f"{path}.{name}"}
            )
        condition[name] = value
    lower = condition.get("gte", condition.get("gt"))
    upper = condition.get("lte", condition.get("lt"))
    if lower is not None and upper is not None and float(lower) > float(upper):
        raise ValidationError(f"{path} declares an empty numeric range", details={"path": path})
    return condition


def parse_expectations(raw: Any) -> tuple[dict[str, Any], ...]:
    """Parse and validate a step's ``expect`` declaration.

    Accepts ``None`` (no gates), one condition object, or a list of condition
    objects.  Returns a tuple of normalized conditions.
    """
    if raw is None:
        return ()
    if isinstance(raw, dict):
        return (_validate_condition(raw, index=-1),)
    if isinstance(raw, list):
        if not raw:
            return ()
        if len(raw) > MAX_CONDITIONS:
            raise ValidationError(
                f"expect supports at most {MAX_CONDITIONS} conditions",
                details={"max_conditions": MAX_CONDITIONS},
            )
        return tuple(_validate_condition(item, index=i) for i, item in enumerate(raw))
    raise ValidationError(
        "expect must be an object or an array of condition objects",
        details={"path": "$.expect"},
    )


# --- evaluation ---------------------------------------------------------------


def _resolve_path(value: Any, spec: str) -> tuple[bool, Any]:
    """Resolve ``a.b[0]`` against ``value``; returns ``(found, resolved)``."""
    if spec == "":
        return True, value
    current = value
    for token in _PATH_TOKEN_RE.findall(spec):
        if isinstance(current, dict):
            if token not in current:
                return False, None
            current = current[token]
        elif isinstance(current, list):
            try:
                index = int(token)
            except ValueError:
                return False, None
            if not -len(current) <= index < len(current):
                return False, None
            current = current[index]
        else:
            return False, None
    return True, current


def json_equal(left: Any, right: Any) -> bool:
    """Type-aware JSON equality (``true`` never equals ``1``; NaN never equal)."""
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, int | float) and isinstance(right, int | float):
        lf, rf = float(left), float(right)
        if math.isnan(lf) or math.isnan(rf):
            return False
        return lf == rf
    if isinstance(left, dict) and isinstance(right, dict):
        return set(left) == set(right) and all(json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if type(left) is not type(right):
        return False
    return left == right


@dataclass(frozen=True, slots=True)
class ExpectationViolation:
    """One violated gate condition, carrying the structured failure detail."""

    index: int
    path: str
    operator: str
    expected: Any
    reason: str

    def to_error(self) -> dict[str, Any]:
        path = self.path or "$"
        return {
            "code": "expectation_failed",
            "message": (f"step output failed the {self.operator!r} gate at {path}: {self.reason}"),
            "details": {
                "condition": self.index,
                "path": path,
                "operator": self.operator,
                "expected": self.expected,
                "reason": self.reason,
            },
        }


def _first_violation(
    condition: dict[str, Any], output: Any, *, index: int
) -> ExpectationViolation | None:
    spec = condition.get("path", "")
    found, resolved = _resolve_path(output, spec)

    def violation(operator: str, expected: Any, reason: str) -> ExpectationViolation:
        return ExpectationViolation(
            index=index, path=spec, operator=operator, expected=expected, reason=reason
        )

    if "exists" in condition:
        expected_exists = condition["exists"]
        if found != expected_exists:
            reason = "path did not resolve" if expected_exists else "path resolved"
            return violation("exists", expected_exists, reason)
        if not expected_exists:
            # The only operator that can succeed on a missing path is a
            # negative existence check; combined operators still apply below.
            pass
    if not found:
        remaining = [key for key in condition if key not in ("path", "exists")]
        if remaining:
            return violation(remaining[0], condition[remaining[0]], "path did not resolve")
        return None
    for operator in ("equals", "contains", "in", "gte", "lte", "gt", "lt"):
        if operator not in condition:
            continue
        expected = condition[operator]
        if operator == "equals":
            if not json_equal(resolved, expected):
                return violation(operator, expected, "value is not equal")
        elif operator == "contains":
            if isinstance(resolved, str) and isinstance(expected, str):
                if expected not in resolved:
                    return violation(operator, expected, "substring not found")
            elif isinstance(resolved, list):
                if not any(json_equal(item, expected) for item in resolved):
                    return violation(operator, expected, "value not in list")
            else:
                return violation(operator, expected, "value is not a string or a list")
        elif operator == "in":
            if not any(json_equal(resolved, item) for item in expected):
                return violation(operator, expected, "value is not one of the allowed values")
        else:
            if not _is_number(resolved):
                return violation(operator, expected, "value is not a number")
            value = float(resolved)
            bound = float(expected)
            failed = (
                (operator == "gte" and value < bound)
                or (operator == "lte" and value > bound)
                or (operator == "gt" and value <= bound)
                or (operator == "lt" and value >= bound)
            )
            if failed:
                return violation(operator, expected, "numeric bound violated")
    return None


def evaluate_expectations(
    expect: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    output: Any,
) -> ExpectationViolation | None:
    """Return the first violated condition, or ``None`` when every gate holds."""
    for index, condition in enumerate(expect):
        violation = _first_violation(condition, output, index=index)
        if violation is not None:
            return violation
    return None


__all__ = [
    "MAX_CONDITIONS",
    "ExpectationViolation",
    "evaluate_expectations",
    "json_equal",
    "parse_expectations",
]
