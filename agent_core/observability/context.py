"""Context-local request identity.

``X-Request-Id`` is accepted from the caller (when it is well formed) or
generated, stored in a :mod:`contextvars` variable for the duration of the
request, and echoed on the response.  Because the value is context-local, the
logger can attach it to every record emitted while the request is handled
without any handler having to pass it along, and two requests served by two
threads never see each other's id.

The value is never trusted beyond identification: it is length- and
charset-limited so it cannot be used to forge log lines or smuggle control
characters into headers.
"""

from __future__ import annotations

import re
from contextvars import ContextVar, Token

from ..errors import ValidationError
from ..ids import new_id

REQUEST_ID_HEADER = "X-Request-Id"
TRACE_ID_HEADER = "X-Trace-Id"
MAX_REQUEST_ID_LENGTH = 128

#: Conservative identifier charset: letters, digits and ``. _ : -``.
_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_request_id: ContextVar[str | None] = ContextVar("agent_core_request_id", default=None)


def new_request_id() -> str:
    """Generate a request id (``req_<16 chars>``)."""
    return new_id("req", length=16)


def validate_request_id(value: str, *, field: str = REQUEST_ID_HEADER) -> str:
    """Return ``value`` when it is a well-formed id, else raise ``ValidationError``.

    The error never echoes the rejected value.
    """
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise ValidationError(
            f"{field} must be 1..{MAX_REQUEST_ID_LENGTH} characters from A-Z a-z 0-9 . _ : -",
            details={"field": field},
        )
    return value


def bind_request_id(request_id: str) -> Token[str | None]:
    """Bind ``request_id`` to the current context; returns the reset token."""
    return _request_id.set(request_id)


def reset_request_id(token: Token[str | None]) -> None:
    """Restore the request id that was bound before :func:`bind_request_id`."""
    _request_id.reset(token)


def current_request_id() -> str | None:
    """The request id bound to the current context, if any."""
    return _request_id.get()


__all__ = [
    "MAX_REQUEST_ID_LENGTH",
    "REQUEST_ID_HEADER",
    "TRACE_ID_HEADER",
    "bind_request_id",
    "current_request_id",
    "new_request_id",
    "reset_request_id",
    "validate_request_id",
]
