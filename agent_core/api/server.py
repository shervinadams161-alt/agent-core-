"""HTTP server (stdlib ``ThreadingHTTPServer``) with auth, limits and JSON errors.

Security properties
-------------------
* Binds ``127.0.0.1`` by default; refuses a non-loopback bind without a token.
* Bearer-token auth with constant-time comparison on every non-public route.
* Request body capped at ``max_body_bytes`` (413 beyond).
* Errors are JSON ``{"error": {"code", "message", "details"?}}`` with no
  stack traces, file paths, or credentials; unexpected exceptions are logged
  server-side and returned as ``internal_error``.
"""

from __future__ import annotations

import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .. import __version__
from ..errors import AgentCoreError, AuthenticationError, ValidationError
from .router import Request, Response, Router, _MethodNotAllowed, parse_query
from .routes import PUBLIC_PATHS, build_router

if TYPE_CHECKING:
    from ..bootstrap import Container


class ApiServer:
    """Owns the HTTP server lifecycle for one :class:`Container`."""

    def __init__(self, container: Container) -> None:
        self.container = container
        self.router: Router = build_router(container)
        settings = container.settings
        self._httpd = ThreadingHTTPServer(
            (settings.api_host, settings.api_port), self._make_handler()
        )
        self._httpd.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._httpd.server_address[:2]
        return str(host), int(port)

    @property
    def port(self) -> int:
        return self.address[1]

    def serve_forever(self) -> None:
        self._httpd.serve_forever()

    def start_background(self) -> None:
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Close the listening socket without waiting for a serve loop."""
        self._httpd.server_close()

    def shutdown(self) -> None:
        """Stop a running server (must only be called after serve_forever started)."""
        if self._thread is not None:
            self._httpd.shutdown()
            self._thread.join(timeout=5)
        self._httpd.server_close()

    # -- request handling ---------------------------------------------------
    def handle(self, request: Request) -> Response:
        """Dispatch a parsed request. Exposed for tests without a socket."""
        try:
            path = urlsplit(request.path).path.rstrip("/") or "/"
            if not request.query:
                # Callers that build a Request directly (tests, embedders) may
                # leave the query string in the path; parse it like the
                # socket handler does.
                request.query = parse_query(request.path)
            if self.container.settings.api_token and path not in PUBLIC_PATHS:
                self._require_bearer(request)
            try:
                matched = self.router.route(request.method, request.path)
            except _MethodNotAllowed:
                return _error(
                    405, "method_not_allowed", f"method {request.method} not allowed for {path}"
                )
            if matched is None:
                return _error(404, "not_found", f"no route for {request.method} {path}")
            handler, params = matched
            request.params = params
            return handler(request)
        except AuthenticationError as exc:
            return _error(exc.http_status, exc.code, exc.message, exc.details)
        except AgentCoreError as exc:
            return _error(exc.http_status, exc.code, exc.message, exc.details or None)
        except Exception as exc:
            self.container.logger.error(
                "api.unhandled_error",
                path=request.path,
                method=request.method,
                error_type=type(exc).__name__,
            )
            return _error(500, "internal_error", "an unexpected error occurred")

    def _require_bearer(self, request: Request) -> None:
        header = request.header("authorization") or ""
        if not header.lower().startswith("bearer "):
            raise AuthenticationError("missing bearer token", details={"reason": "missing_token"})
        supplied = header.split(" ", 1)[1].strip()
        expected = self.container.settings.api_token or ""
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            raise AuthenticationError("invalid bearer token", details={"reason": "invalid_token"})

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class Handler(BaseHTTPRequestHandler):
            server_version = f"SELF-AgentCore/{__version__}"
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                # Suppress default stderr access logs; we emit structured logs instead.
                server.container.logger.info(
                    "api.request",
                    method=getattr(self, "command", None),
                    path=getattr(self, "path", None),
                )

            def _read_body(self) -> bytes:
                length_raw = self.headers.get("Content-Length")
                if not length_raw:
                    return b""
                try:
                    length = int(length_raw)
                except ValueError as exc:
                    raise ValidationError("invalid Content-Length") from exc
                if length < 0:
                    raise ValidationError("invalid Content-Length")
                limit = server.container.settings.max_body_bytes
                if length > limit:
                    raise _BodyTooLarge(length, limit)
                return self.rfile.read(length) if length else b""

            def _dispatch(self) -> None:
                try:
                    body = self._read_body()
                except _BodyTooLarge as exc:
                    self._send(_error(413, "body_too_large", str(exc)))
                    return
                except AgentCoreError as exc:
                    self._send(_error(exc.http_status, exc.code, exc.message))
                    return
                headers = {k.lower(): v for k, v in self.headers.items()}
                request = Request(
                    method=self.command,
                    path=self.path,
                    query=parse_query(self.path),
                    headers=headers,
                    body=body,
                )
                response = server.handle(request)
                self._send(response)

            def _send(self, response: Response) -> None:
                if isinstance(response.body, str):
                    payload = response.body.encode("utf-8")
                    content_type = response.headers.get("Content-Type", "text/html; charset=utf-8")
                elif response.body is None:
                    payload = b""
                    content_type = "application/json"
                else:
                    payload = json.dumps(response.body, default=str).encode("utf-8")
                    content_type = "application/json"
                self.send_response(response.status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("X-Content-Type-Options", "nosniff")
                for key, value in response.headers.items():
                    if key.lower() not in ("content-type", "content-length"):
                        self.send_header(key, value)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(payload)

            def do_GET(self) -> None:
                self._dispatch()

            def do_POST(self) -> None:
                self._dispatch()

            def do_PUT(self) -> None:
                self._dispatch()

            def do_DELETE(self) -> None:
                self._dispatch()

            def do_PATCH(self) -> None:
                self._dispatch()

            def do_HEAD(self) -> None:
                self._dispatch()

        return Handler


class _BodyTooLarge(Exception):
    def __init__(self, length: int, limit: int) -> None:
        super().__init__(f"request body {length} bytes exceeds limit {limit} bytes")
        self.length = length
        self.limit = limit


def _error(status: int, code: str, message: str, details: dict[str, Any] | None = None) -> Response:
    error: dict[str, Any] = {"code": code, "message": message}
    if details:
        error["details"] = details
    return Response(status=status, body={"error": error})


def create_server(container: Container) -> ApiServer:
    """Validate bind settings and construct the server."""
    container.settings.validate_for_bind()
    return ApiServer(container)
