"""Minimal stdlib HTTP transport for model providers (no external dependencies).

Providers never call ``urllib`` directly: they go through :class:`HttpTransport`
so tests can inject a deterministic fake (mocked HTTP responses) without real
network access, and so timeouts / error normalization live in one place.

Security notes
--------------
* Authorization headers are only ever placed in the outgoing request headers;
  they are never logged, persisted, or included in exception messages.
* Responses are size-capped to bound memory use on a hostile/broken endpoint.
* Redirects are disabled so an authorization header is never forwarded to
  another host.
"""

from __future__ import annotations

import contextlib
import json
import socket
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..errors import ProviderTimeoutError, ProviderUnavailableError

DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("response body is not valid JSON") from exc

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def header(self, name: str) -> str | None:
        lowered = name.lower()
        for key, value in self.headers.items():
            if key.lower() == lowered:
                return value
        return None


class HttpTransport(Protocol):
    """Single-request transport. Providers depend on this Protocol, not urllib."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout_seconds: float = 30.0,
    ) -> HttpResponse: ...

    def stream_lines(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout_seconds: float = 30.0,
    ) -> Any: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> urllib.request.Request | None:
        return None


class UrllibTransport:
    """stdlib HTTP transport built on :mod:`urllib.request`."""

    def __init__(
        self,
        *,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        opener: Callable[[], urllib.request.OpenerDirector] | None = None,
    ) -> None:
        self._max_bytes = max_response_bytes
        self._opener = opener or (lambda: urllib.request.build_opener(_NoRedirect()))

    def _build_request(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> urllib.request.Request:
        req = urllib.request.Request(url, data=body, method=method)
        for key, value in headers.items():
            req.add_header(key, value)
        return req

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout_seconds: float = 30.0,
    ) -> HttpResponse:
        req = self._build_request(method, url, headers, body)
        try:
            with self._opener().open(req, timeout=timeout_seconds) as response:
                payload = response.read(self._max_bytes + 1)
                if len(payload) > self._max_bytes:
                    raise ProviderUnavailableError(
                        "provider response exceeded the maximum allowed size",
                        cause="response_too_large",
                    )
                return HttpResponse(
                    status=int(response.status),
                    headers={k: v for k, v in response.headers.items()},
                    body=payload,
                )
        except urllib.error.HTTPError as exc:
            # An HTTP error response is a valid response; the provider maps
            # the status code to a normalized ProviderError.
            return HttpResponse(
                status=int(exc.code),
                headers={k: v for k, v in (exc.headers or {}).items()},
                body=exc.read(self._max_bytes) if exc.fp is not None else b"",
            )
        except TimeoutError as exc:
            raise ProviderTimeoutError(
                "provider request timed out", cause=f"timeout: {type(exc).__name__}"
            ) from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, TimeoutError | socket.timeout):
                raise ProviderTimeoutError(
                    "provider request timed out", cause=f"timeout: {type(reason).__name__}"
                ) from exc
            raise ProviderUnavailableError(
                "provider is unreachable", cause=f"url_error: {type(reason).__name__}"
            ) from exc
        except OSError as exc:
            raise ProviderUnavailableError(
                "provider connection failed", cause=f"os_error: {type(exc).__name__}"
            ) from exc

    def stream_lines(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout_seconds: float = 30.0,
    ) -> Any:
        """Open a streaming response and yield decoded text lines.

        Raises the same normalized transport errors as :meth:`request`.  The
        caller iterates the returned object inside a ``with`` block.
        """
        req = self._build_request(method, url, headers, body)
        try:
            return _LineStream(self._opener().open(req, timeout=timeout_seconds), self._max_bytes)
        except urllib.error.HTTPError as exc:
            return _ErrorStream(exc)
        except TimeoutError as exc:
            raise ProviderTimeoutError(
                "provider stream timed out", cause=f"timeout: {type(exc).__name__}"
            ) from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, TimeoutError | socket.timeout):
                raise ProviderTimeoutError(
                    "provider stream timed out", cause=f"timeout: {type(reason).__name__}"
                ) from exc
            raise ProviderUnavailableError(
                "provider is unreachable", cause=f"url_error: {type(reason).__name__}"
            ) from exc


class _LineStream:
    """Iterable over a live HTTP response body, decoded line by line."""

    def __init__(self, response: Any, max_bytes: int) -> None:
        self._response = response
        self._max_bytes = max_bytes

    def __enter__(self) -> _LineStream:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._response.close()

    def __iter__(self) -> Any:
        read = 0
        while True:
            try:
                raw = self._response.readline()
            except TimeoutError as exc:
                raise ProviderTimeoutError(
                    "provider stream timed out", cause=f"timeout: {type(exc).__name__}"
                ) from exc
            except OSError as exc:
                raise ProviderUnavailableError(
                    "provider stream interrupted", cause=f"os_error: {type(exc).__name__}"
                ) from exc
            if not raw:
                return
            read += len(raw)
            if read > self._max_bytes:
                raise ProviderUnavailableError(
                    "provider stream exceeded the maximum allowed size",
                    cause="response_too_large",
                )
            yield raw.decode("utf-8", errors="replace")


class _ErrorStream:
    """Wraps an HTTP error response for the streaming path; yields one JSON body line."""

    def __init__(self, error: urllib.error.HTTPError) -> None:
        self._error = error

    def __enter__(self) -> _ErrorStream:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        try:
            if self._error.fp is not None:
                self._error.close()
        except Exception:
            pass

    def status(self) -> int:
        return int(self._error.code)

    def headers(self) -> dict[str, str]:
        raw_headers = getattr(self._error, "headers", None)
        if raw_headers is None:
            return {}
        try:
            return {k: v for k, v in raw_headers.items()}
        except Exception:
            return {}

    def body(self) -> bytes:
        try:
            return self._error.read() if self._error.fp is not None else b""
        except Exception:
            return b""

    def __iter__(self) -> Any:
        return iter(())


__all__ = [
    "HttpResponse",
    "HttpTransport",
    "UrllibTransport",
]
