"""HTTP server (stdlib ``ThreadingHTTPServer``) with auth, limits and JSON errors.

Security properties
-------------------
* Binds ``127.0.0.1`` by default; refuses a non-loopback bind without a token.
* Bearer-token auth with constant-time comparison on every non-public route.
* Request body capped at ``max_body_bytes`` (413 beyond).
* Errors are JSON ``{"error": {"code", "message", "details"?}}`` with no
  stack traces, file paths, or credentials; unexpected exceptions are logged
  server-side and returned as ``internal_error``.

Request identity and limits
---------------------------
* Every request gets a request id: a well-formed ``X-Request-Id`` from the
  caller, otherwise a generated ``req_…``.  It is bound to the request
  context (so every log record carries it) and echoed as ``X-Request-Id``.
* When ``AGENT_CORE_API_RATE_LIMIT_PER_MINUTE`` is set, requests are counted
  per socket peer address in a fixed one-minute window.  Every response
  carries ``X-RateLimit-Limit`` / ``-Remaining`` / ``-Reset``; exceeding the
  limit is ``429`` with ``Retry-After``.
* Requests are counted and timed in the in-process metrics registry, labelled
  by method, route template and status.
"""

from __future__ import annotations

import hmac
import json
import threading
import time
import traceback
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .. import __version__
from ..errors import AgentCoreError, AuthenticationError, ValidationError
from ..events.contracts import Event, EventType
from ..observability.context import (
    REQUEST_ID_HEADER,
    bind_request_id,
    new_request_id,
    reset_request_id,
    validate_request_id,
)
from ..observability.tracing import Span
from ..permissions.authorization import AuthorizationPolicy
from .openapi import spec_for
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
        self.rate_limiter = container.rate_limiter
        self.metrics = container.metrics
        self._httpd = ThreadingHTTPServer(
            (settings.api_host, settings.api_port), self._make_handler()
        )
        self._httpd.daemon_threads = True
        self._thread: threading.Thread | None = None
        self._serving = False

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._httpd.server_address[:2]
        return str(host), int(port)

    @property
    def port(self) -> int:
        return self.address[1]

    def serve_forever(self) -> None:
        self._serving = True
        try:
            self._httpd.serve_forever()
        finally:
            self._serving = False

    def start_background(self) -> None:
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Close the listening socket without waiting for a serve loop."""
        self._httpd.server_close()

    def shutdown(self) -> None:
        """Stop the serve loop, whether it runs in a background thread or the foreground.

        ``BaseServer.shutdown`` blocks until the loop exits, so it is called only while a loop
        is actually running. Calling it otherwise would wait forever.
        """
        if self._serving or self._thread is not None:
            self._httpd.shutdown()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._httpd.server_close()

    # -- request handling ---------------------------------------------------
    def handle(self, request: Request) -> Response:
        """Dispatch a parsed request. Exposed for tests without a socket.

        Around the dispatch: the request id is bound to the context and echoed,
        the rate limiter is consulted, and the call is counted and timed.
        """
        started = time.perf_counter()
        request_id = new_request_id()
        rejected: ValidationError | None = None
        supplied = request.header(REQUEST_ID_HEADER.lower())
        if supplied is not None:
            try:
                request_id = validate_request_id(supplied)
            except ValidationError as exc:
                rejected = exc  # answered with a generated id, never the bad one
        token = bind_request_id(request_id)
        try:
            # The limiter runs before anything else: a request over the limit
            # is rejected without being authenticated, routed or handled.
            decision = (
                self.rate_limiter.check(request.client or "in-process")
                if self.rate_limiter is not None
                else None
            )
            if decision is not None and not decision.allowed:
                route = "rate_limited"
                response = _error(
                    429,
                    "rate_limited",
                    "rate limit exceeded; retry after the window resets",
                    {
                        "limit_per_minute": decision.limit,
                        "retry_after_seconds": decision.reset_seconds,
                    },
                )
                if self.metrics is not None:
                    self.metrics.increment("agent_core_api_rate_limited_total")
            elif rejected is not None:
                route = "bad_request"
                response = _error(
                    rejected.http_status, rejected.code, rejected.message, rejected.details or None
                )
            else:
                response, route = self._dispatch(request)
        finally:
            reset_request_id(token)
        headers = dict(response.headers)
        headers[REQUEST_ID_HEADER] = request_id
        if decision is not None:
            headers.update(decision.headers())
            if not decision.allowed:
                headers["Retry-After"] = str(decision.reset_seconds)
        response = Response(status=response.status, body=response.body, headers=headers)
        if self.metrics is not None:
            method = request.method.upper()
            self.metrics.increment(
                "agent_core_api_requests_total", method=method, route=route, status=response.status
            )
            self.metrics.observe(
                "agent_core_api_request_duration_seconds",
                time.perf_counter() - started,
                method=method,
                route=route,
            )
        duration = time.perf_counter() - started
        if response.status in {401, 403}:
            event_type = (
                EventType.AUTHENTICATION_FAILED
                if response.status == 401
                else EventType.AUTHORIZATION_DENIED
            )
            with suppress(Exception):
                self.container.events.emit(
                    Event(
                        event_type=event_type,
                        aggregate_type="api_request",
                        aggregate_id=request_id,
                        payload={
                            "method": request.method.upper(),
                            "route": route,
                            "status": response.status,
                        },
                        trace_id=request_id,
                    )
                )
        # Do not trace the trace-pagination endpoint itself: that would mutate the
        # collection while it is being paged and make reads non-repeatable.
        if route != "/v1/traces":
            # Tracing is a best-effort side channel and must never fail the request.
            with suppress(Exception):
                self.container.tracer.record(
                    Span(
                        trace_id=request_id,
                        span_id=self.container.tracer.next_span_id(),
                        name="http.server.request",
                        started_at=time.time() - duration,
                        duration_ms=duration * 1000.0,
                        attributes={
                            "http.request.method": request.method.upper(),
                            "http.route": route,
                            "http.response.status_code": response.status,
                        },
                    )
                )
        return response

    def _dispatch(self, request: Request) -> tuple[Response, str]:
        """Authenticate, route and run one request; returns ``(response, route)``.

        The second value is the route template the request was matched to (the
        bounded label metrics are recorded under), or ``unmatched`` /
        ``method_not_allowed`` when no handler ran.
        """
        route = "unmatched"
        try:
            path = urlsplit(request.path).path.rstrip("/") or "/"
            if not request.query:
                # Callers that build a Request directly (tests, embedders) may
                # leave the query string in the path; parse it like the
                # socket handler does.
                request.query = parse_query(request.path)
            try:
                matched = self.router.resolve(request.method, request.path)
            except _MethodNotAllowed:
                return (
                    _error(
                        405, "method_not_allowed", f"method {request.method} not allowed for {path}"
                    ),
                    "method_not_allowed",
                )
            if matched is None:
                return (
                    _error(404, "not_found", f"no route for {request.method} {path}"),
                    "unmatched",
                )
            handler, params, route = matched
            if self.container.settings.api_token and path not in PUBLIC_PATHS:
                self._require_bearer(request, route_template=route)
            request.params = params
            return handler(request), route
        except AuthenticationError as exc:
            return _error(exc.http_status, exc.code, exc.message, exc.details), route
        except AgentCoreError as exc:
            return _error(exc.http_status, exc.code, exc.message, exc.details or None), route
        except Exception as exc:
            self.container.logger.error(
                "api.unhandled_error",
                path=request.path,
                method=request.method,
                error_type=type(exc).__name__,
                error_message=str(exc)[:500],
                # Bounded traceback: stderr only, never returned to the client.
                traceback=traceback.format_exc()[-4000:],
            )
            return _error(500, "internal_error", "an unexpected error occurred"), route

    @staticmethod
    def _required_scope(method: str, route_template: str) -> str:
        return AuthorizationPolicy.required_scope(method, route_template)

    def _require_bearer(self, request: Request, *, route_template: str = "") -> None:
        header = request.header("authorization") or ""
        if not header.lower().startswith("bearer "):
            raise AuthenticationError("missing bearer token", details={"reason": "missing_token"})
        supplied = header.split(" ", 1)[1].strip()
        expected = self.container.settings.api_token or ""
        if expected and hmac.compare_digest(supplied.encode(), expected.encode()):
            request.agent_identity = None
            return
        if self.container.token_authority is not None and "." in supplied:
            from ..errors import PermissionDeniedError

            tpl = route_template or request.path
            spec = spec_for(request.method, tpl)
            if spec is not None and spec.auth == "operator":
                raise PermissionDeniedError(
                    "Operator privileges are required for this endpoint",
                    details={"method": request.method, "route": tpl},
                )
            req_scope = AuthorizationPolicy.required_scope(request.method, tpl)
            try:
                identity = self.container.token_authority.verify(supplied)
            except PermissionDeniedError as exc:
                raise AuthenticationError(exc.message, details={"reason": "invalid_token"}) from exc
            # A valid, unexpired, unrevoked token is not enough: the agent it names must still
            # be active. Suspended or archived agents keep no API access until an operator
            # restores them, whatever scopes their token carries.
            from ..errors import NotFoundError
            from ..models import AgentStatus

            try:
                agent = self.container.agents.get(identity.agent_id)
            except NotFoundError:
                raise AuthenticationError(
                    "token names an unknown agent", details={"reason": "invalid_token"}
                ) from None
            if agent.status in (AgentStatus.SUSPENDED, AgentStatus.ARCHIVED):
                raise PermissionDeniedError(
                    f"Agent {identity.agent_id!r} is {agent.status.value}",
                    details={"reason": "agent_inactive", "agent_id": identity.agent_id},
                )
            if not identity.has_scope(req_scope):
                raise PermissionDeniedError(
                    f"Agent {identity.agent_id!r} lacks required scope {req_scope!r}",
                    details={"required_scope": req_scope, "agent_id": identity.agent_id},
                )
            request.agent_identity = identity
            return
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
                    client=str(self.client_address[0]) if self.client_address else None,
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
