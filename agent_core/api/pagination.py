"""Consistent ``limit`` / ``offset`` pagination for every list endpoint.

The contract is the same everywhere:

* ``limit``  — page size; an integer, clamped to ``1..maximum`` (default
  :data:`DEFAULT_PAGE_LIMIT`, at most :data:`MAX_PAGE_LIMIT`).  A value that is
  not an integer is a ``400``.
* ``offset`` — number of items to skip; a non-negative integer.  A value that
  is not an integer, or is negative, is a ``400``.
* ordering is stable and total (the repository's ``ORDER BY`` always ends in a
  unique key), so two pages of the same unchanged data never overlap or skip.
* the response envelope keeps ``count`` (items on this page) and adds
  ``limit``, ``offset`` and ``has_more``.

Offset paging is not a snapshot: rows inserted before the requested offset
shift the page.  The audit endpoint additionally accepts the exclusive
``cursor`` (event id), which is stable under concurrent inserts.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from ..errors import ValidationError
from .router import Request

DEFAULT_PAGE_LIMIT = 100
MAX_PAGE_LIMIT = 1000

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class Page:
    """A validated ``(limit, offset)`` window."""

    limit: int
    offset: int

    @property
    def fetch(self) -> int:
        """Rows to request from the store: one extra row reveals ``has_more``."""
        return self.limit + 1


def _query_int(request: Request, name: str) -> int | None:
    raw = request.query_one(name)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ValidationError(f"{name} must be an integer", details={"field": name}) from exc


def parse_page(
    request: Request,
    *,
    default: int = DEFAULT_PAGE_LIMIT,
    maximum: int = MAX_PAGE_LIMIT,
) -> Page:
    """Parse and validate ``limit`` / ``offset`` from the query string."""
    limit = _query_int(request, "limit")
    offset = _query_int(request, "offset")
    if limit is None:
        limit = default
    limit = max(1, min(maximum, limit))
    if offset is None:
        offset = 0
    if offset < 0:
        raise ValidationError("offset must be a non-negative integer", details={"field": "offset"})
    return Page(limit=limit, offset=offset)


def paginate(items: Sequence[T], page: Page) -> tuple[list[T], bool]:
    """Page an already ordered in-memory sequence; returns ``(page, has_more)``."""
    window = list(items[page.offset : page.offset + page.fetch])
    return window[: page.limit], len(window) > page.limit


def page_envelope(
    items: Sequence[Any],
    key: str,
    page: Page,
    *,
    has_more: bool,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The standard list response body."""
    body: dict[str, Any] = {
        key: list(items),
        "count": len(items),
        "limit": page.limit,
        "offset": page.offset,
        "has_more": has_more,
    }
    if extra:
        body.update(extra)
    return body


__all__ = [
    "DEFAULT_PAGE_LIMIT",
    "MAX_PAGE_LIMIT",
    "Page",
    "page_envelope",
    "paginate",
    "parse_page",
]
