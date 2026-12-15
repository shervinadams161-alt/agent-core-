"""Tiny path router and JSON request helpers (stdlib only).

Routes are matched on ``(method, path)`` with ``{param}`` placeholders.
Nothing here knows about domain logic; handlers registered in
:mod:`agent_core.api.routes` close over the service container.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..errors import ValidationError

Handler = Callable[["Request"], "Response"]


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, list[str]] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    params: dict[str, str] = field(default_factory=dict)
    #: Socket peer address when the request arrived over HTTP; ``None`` for
    #: in-process calls (``ApiServer.handle`` from tests or embedders).
    client: str | None = None
    agent_identity: Any = None

    def json(self) -> dict[str, Any]:
        if not self.body:
            return {}
        try:
            parsed = json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError(
                "request body is not valid JSON", details={"reason": "invalid_json"}
            ) from exc
        if not isinstance(parsed, dict):
            raise ValidationError(
                "request body must be a JSON object", details={"reason": "expected_object"}
            )
        return parsed

    def query_one(self, name: str) -> str | None:
        values = self.query.get(name)
        return values[0] if values else None

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


@dataclass(frozen=True)
class Response:
    status: int
    body: dict[str, Any] | list[Any] | str | None = None
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _Route:
    method: str
    pattern: re.Pattern[str]
    handler: Handler
    name: str


class Router:
    def __init__(self) -> None:
        self._routes: list[_Route] = []

    def add(self, method: str, path: str, handler: Handler, *, name: str = "") -> None:
        pattern = re.compile("^" + re.sub(r"\{([a-zA-Z_]+)\}", r"(?P<\1>[^/]+)", path) + "$")
        self._routes.append(
            _Route(method=method.upper(), pattern=pattern, handler=handler, name=name or path)
        )

    def resolve(self, method: str, path: str) -> tuple[Handler, dict[str, str], str] | None:
        """Match a request; returns ``(handler, path params, route template)``.

        The route template (``/v1/agents/{agent_id}``) is the bounded label
        metrics are recorded under — never the concrete path.
        """
        parts = urlsplit(path)
        clean_path = parts.path.rstrip("/") or "/"
        matched_path = False
        for route in self._routes:
            match = route.pattern.match(clean_path)
            if not match:
                continue
            matched_path = True
            if route.method == method.upper():
                return route.handler, match.groupdict(), route.name
        if matched_path:
            raise _MethodNotAllowed(path)
        return None

    def route(self, method: str, path: str) -> tuple[Handler, dict[str, str]] | None:
        matched = self.resolve(method, path)
        return None if matched is None else (matched[0], matched[1])

    def routes(self) -> list[tuple[str, str]]:
        return [(r.method, r.name) for r in self._routes]


class _MethodNotAllowed(Exception):
    pass


def parse_query(path: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(path).query, keep_blank_values=False)
