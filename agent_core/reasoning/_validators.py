"""Validation and redaction helpers for the reasoning engine."""

from __future__ import annotations

import math
import re
from typing import Any

from ..errors import ValidationError
from ..observability.redaction import redact_text

_IDENT_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def validate_identifier(value: Any, *, field: str = "identifier") -> str:
    if not isinstance(value, str) or not _IDENT_RE.match(value):
        raise ValidationError(f"{field} must be a valid identifier (1..128 safe chars)")
    return value


def validate_input(value: Any, *, field: str = "input", max_len: int = 100_000) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a string")
    if len(value) > max_len:
        raise ValidationError(f"{field} exceeds maximum length of {max_len}")
    if "\x00" in value:
        raise ValidationError(f"{field} must not contain null bytes")
    return value


def validate_timeout(
    value: Any, *, field: str = "timeout_seconds", maximum: float | None = None
) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValidationError(f"{field} must be a positive number")
    f = float(value)
    if not math.isfinite(f) or f <= 0:
        raise ValidationError(f"{field} must be a finite positive number")
    if maximum is not None and f > maximum:
        raise ValidationError(f"{field} must not exceed {maximum}")
    return f


class SecretRedactor:
    @staticmethod
    def redact(text: str) -> str:
        return redact_text(text)
