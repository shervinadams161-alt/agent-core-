"""Security boundaries (Scope I).

Defensive helpers: secret redaction, input validation, and constant-time
API-key comparison. These are intentionally small and dependency-free.
"""

from __future__ import annotations

import hmac
import math
import re
import unicodedata

from agent_core.errors import ValidationError

# Patterns that look like credentials. Redaction is best-effort defence
# in depth; callers must still avoid logging secrets in the first place.
_SECRET_PATTERNS = [
    re.compile(r"(?i)(?:api[_-]?key|secret|password|token|authorization)\s*[:=]\s*(?:bearer\s+)?\S+"),
    re.compile(r"(?i)bearer\s+\S+"),
    re.compile(r"sk-[A-Za-z0-9\-_]{8,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{8,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{8,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
]
_SENSITIVE_KEY = re.compile(r"(?i)(api[_-]?key|secret|password|token|authorization|credential)")

_MAX_INPUT_LEN = 100_000


class SecretRedactor:
    """Redacts credential-like substrings from text before logging."""

    REPLACEMENT = "[REDACTED]"

    @classmethod
    def redact(cls, text: str) -> str:
        if not isinstance(text, str):
            text = str(text)
        out = text
        for pattern in _SECRET_PATTERNS:
            out = pattern.sub(cls.REPLACEMENT, out)
        return out

    @classmethod
    def redact_mapping(cls, mapping: dict) -> dict:
        """Return a recursively copied mapping with sensitive values removed."""
        def clean(value):
            if isinstance(value, dict):
                return {
                    key: cls.REPLACEMENT if _SENSITIVE_KEY.search(str(key)) else clean(item)
                    for key, item in value.items()
                }
            if isinstance(value, (list, tuple)):
                return [clean(item) for item in value]
            return cls.redact(value if isinstance(value, str) else str(value))

        if not isinstance(mapping, dict):
            raise ValidationError("mapping must be a dict")
        return clean(mapping)


def validate_input(value, *, field: str = "input", max_len: int = _MAX_INPUT_LEN) -> str:
    """Validate a caller-supplied string.

    Rejects non-strings, NUL bytes, overlong input, and control
    characters other than tab/newline/carriage-return. Returns the
    validated string unchanged.
    """
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a string, got {type(value).__name__}")
    if len(value) > max_len:
        raise ValidationError(f"{field} exceeds maximum length {max_len}")
    if "\x00" in value:
        raise ValidationError(f"{field} contains NUL byte")
    for ch in value:
        code = ord(ch)
        if unicodedata.category(ch) == "Cc" and ch not in ("\t", "\n", "\r"):
            raise ValidationError(f"{field} contains disallowed control character U+{code:04X}")
    return value


def validate_identifier(value, *, field: str = "id") -> str:
    """Validate an entity identifier (task/agent/tool id)."""
    validate_input(value, field=field, max_len=256)
    if not value.strip():
        raise ValidationError(f"{field} must not be empty")
    if any(c.isspace() for c in value):
        raise ValidationError(f"{field} must not contain whitespace")
    return value


def validate_timeout(value, *, field: str = "timeout", maximum: float = 600.0) -> float:
    """Validate finite, positive numeric timeouts and normalize to float."""
    try:
        finite = math.isfinite(float(value))
    except (OverflowError, TypeError, ValueError):
        finite = False
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not finite
        or not (0 < value <= maximum)
    ):
        raise ValidationError(f"{field} must be finite and in (0, {maximum}]")
    return float(value)


def keys_match(provided: str, expected: str) -> bool:
    """Constant-time comparison for bounded API key strings."""
    if (
        not isinstance(provided, str)
        or not isinstance(expected, str)
        or len(provided) > 4096
        or len(expected) > 4096
    ):
        return False
    return hmac.compare_digest(provided, expected)
