"""Centralized redaction for everything that leaves the process as text.

Two independent layers are applied together:

* **key-based** — a field whose *name* looks like a credential is replaced as
  a whole (``api_key``, ``x-goog-api-key``, ``authorization``, ``cookie`` …);
* **value-based** — a string that *looks* like a credential is replaced
  wherever it appears (``sk-ant-…``, ``AIza…``, ``Bearer …``, a URL carrying a
  password or a ``token=`` query parameter), and every secret registered with
  :func:`register_secrets` (API token, operator key, provider keys) is replaced
  by exact match.

This module is the single source of truth: the JSON logger, the model context
builder and the diagnostics endpoint all redact through it.  Redaction is a
best-effort defence in depth — callers must still never pass credentials in —
and it never logs, stores or returns the values it removes.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Iterable, Mapping
from typing import Any

REDACTED = "[redacted]"

#: Shortest value treated as a secret when registered by exact value.  Shorter
#: strings would redact ordinary text (``ok``, ``dev``) by accident.
MIN_SECRET_LENGTH = 6

# A field name is sensitive when, after normalisation (lower case, every run of
# non-alphanumeric characters collapsed to ``_``), it *ends* with one of these
# words.  ``max_output_tokens`` and ``token_count`` are therefore kept, while
# ``api_token``, ``x-goog-api-key`` and ``set-cookie`` are removed.  A bare
# ``key`` is deliberately not sensitive: memory records have a ``key`` field.
_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|_)(?:api_?key|token|secret|secret_?key|password|passwd|passphrase|credentials?"
    r"|authorization|cookie|private_?key|operator_?key|approval_?token|client_?secret"
    r"|encryption_?key|access_?key|session_?key)$"
)

#: Bare credential-looking strings (second line of defence, longest first).
SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}"),  # Anthropic
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),  # OpenAI-style
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),  # GitHub
    re.compile(r"xox[baprs]-[0-9A-Za-z-]{10,}"),  # Slack
    re.compile(r"AKIA[0-9A-Z]{16}"),  # AWS access key id
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b"),  # Google standard API keys
    re.compile(r"\bAQ\.[0-9A-Za-z_\-]{20,}\b"),  # Google authorization (auth) keys
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]{20,}"),  # Authorization headers
    re.compile(r"Basic\s+[A-Za-z0-9+/=]{16,}"),  # Basic Authorization headers
)

# ``scheme://user:password@host`` — the password is removed, the user kept.
_URL_CREDENTIALS_RE = re.compile(
    r"(?P<scheme>\b[a-z][a-z0-9+.\-]*://)(?P<user>[^/\s:@]+):(?P<secret>[^/\s@]+)@",
    re.IGNORECASE,
)
# ``?token=…`` / ``&api_key=…`` in a URL.
_URL_QUERY_SECRET_RE = re.compile(
    r"([?&](?:api_?key|key|token|access_token|secret|password)=)[^&\s]+",
    re.IGNORECASE,
)

_lock = threading.Lock()
_secrets: tuple[str, ...] = ()


def normalize_key(name: object) -> str:
    """Lower-case ``name`` and collapse punctuation so ``X-Api-Key`` == ``x_api_key``."""
    return re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")


def is_sensitive_key(name: object) -> bool:
    """True when a field with this name must never be emitted verbatim."""
    return _SENSITIVE_KEY_RE.search(normalize_key(name)) is not None


def register_secrets(values: Iterable[str | None]) -> None:
    """Register exact secret values to redact wherever they appear in text.

    Registered values are kept in memory only, longest first so a longer secret
    is replaced before a shorter one it contains.
    """
    global _secrets
    found = {
        value for value in values if isinstance(value, str) and len(value) >= MIN_SECRET_LENGTH
    }
    if not found:
        return
    with _lock:
        _secrets = tuple(sorted(set(_secrets) | found, key=len, reverse=True))


def clear_secrets() -> None:
    """Forget every registered secret (process teardown and tests)."""
    global _secrets
    with _lock:
        _secrets = ()


def registered_secrets() -> tuple[str, ...]:
    with _lock:
        return _secrets


def redact_text_with(text: str, secrets: Iterable[str] = ()) -> str:
    """Redact ``secrets`` (exact) and credential-shaped substrings from ``text``."""
    if not text:
        return text
    result = text
    for secret in secrets:
        if secret and secret in result:
            result = result.replace(secret, REDACTED)
    for pattern in SECRET_VALUE_PATTERNS:
        result = pattern.sub(REDACTED, result)
    result = _URL_CREDENTIALS_RE.sub(
        lambda match: f"{match.group('scheme')}{match.group('user')}:{REDACTED}@", result
    )
    result = _URL_QUERY_SECRET_RE.sub(lambda match: f"{match.group(1)}{REDACTED}", result)
    return result


def redact_text(text: str) -> str:
    """Redact registered secrets and credential-shaped substrings from ``text``."""
    return redact_text_with(text, _secrets)


def redact_value(value: Any) -> Any:
    """Recursively redact a JSON-like value: sensitive keys and secret strings."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {
            str(key): REDACTED if is_sensitive_key(key) else redact_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact_value(item) for item in value]
    return value


def redact_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Redact a mapping of log/diagnostic fields."""
    redacted = redact_value(dict(fields))
    return redacted if isinstance(redacted, dict) else {}


__all__ = [
    "MIN_SECRET_LENGTH",
    "REDACTED",
    "SECRET_VALUE_PATTERNS",
    "clear_secrets",
    "is_sensitive_key",
    "normalize_key",
    "redact_fields",
    "redact_text",
    "redact_text_with",
    "redact_value",
    "register_secrets",
    "registered_secrets",
]
