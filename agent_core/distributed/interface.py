"""Broker-independent distributed transport interface and deterministic local broker.

``SqlTransport`` remains the default durable SQLite work transport with explicit
**at-least-once** delivery semantics, fencing, and dead-lettering. This module
adds a transport-agnostic protocol and a deterministic in-memory broker adapter
for offline multi-node testing and backend configurability without requiring any
external message broker dependency.
"""

from __future__ import annotations

import copy
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from ..errors import AuthenticationError, ConflictError, NotFoundError, ValidationError


@dataclass(frozen=True, slots=True)
class DeliveryMetadata:
    """Metadata attached to every leased/consumed transport delivery."""

    message_id: str
    queue: str
    attempts: int
    fence: int
    owner: str
    expires_at: float
    correlation_id: str = ""
    idempotency_key: str = ""
    delivery_semantics: str = "at_least_once"


@dataclass(frozen=True, slots=True)
class BrokerMessage:
    """Message returned by a broker-independent transport consume/lease call."""

    metadata: DeliveryMetadata
    body: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TransportHealth:
    """Readiness and operational health snapshot for a transport backend."""

    backend: str
    ready: bool
    shutting_down: bool
    delivery_semantics: str = "at_least_once"
    details: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class MessageTransport(Protocol):
    """Broker-independent contract for at-least-once work transports."""

    def publish(
        self,
        queue: str,
        body: dict[str, Any],
        *,
        message_id: str,
        correlation_id: str = "",
        idempotency_key: str = "",
        priority: int = 0,
        max_attempts: int | None = None,
    ) -> bool: ...

    def consume(
        self,
        queue: str,
        worker_id: str,
        *,
        limit: int = 1,
    ) -> list[BrokerMessage]: ...

    def ack(self, message_id: str, worker_id: str, *, fence: int) -> str: ...

    def nack(
        self,
        message_id: str,
        worker_id: str,
        *,
        fence: int,
        error: str = "",
        delay_seconds: float | None = None,
    ) -> str: ...

    def dead_letters(self, queue: str) -> list[dict[str, Any]]: ...

    def health(self) -> TransportHealth: ...

    def shutdown(self) -> None: ...


class _InMemoryRecord:
    __slots__ = (
        "attempts",
        "body",
        "correlation_id",
        "created_at",
        "expires_at",
        "fence",
        "idempotency_key",
        "last_error",
        "max_attempts",
        "message_id",
        "owner",
        "priority",
        "queue",
        "state",
        "visible_at",
    )

    def __init__(
        self,
        *,
        message_id: str,
        queue: str,
        body: dict[str, Any],
        correlation_id: str,
        idempotency_key: str,
        priority: int,
        max_attempts: int,
        now: float,
    ) -> None:
        self.message_id = message_id
        self.queue = queue
        self.body = body
        self.correlation_id = correlation_id
        self.idempotency_key = idempotency_key
        self.priority = priority
        self.max_attempts = max_attempts
        self.attempts = 0
        self.fence = 0
        self.state = "ready"
        self.owner: str | None = None
        self.expires_at: float | None = None
        self.visible_at = now
        self.last_error: str | None = None
        self.created_at = now


class InMemoryBrokerTransport:
    """Deterministic local broker adapter implementing :class:`MessageTransport`.

    Intended for offline tests and local simulation. Provides explicit
    **at-least-once** delivery semantics, idempotency deduplication, fencing,
    delayed retry with exponential backoff, dead-lettering, failure injection,
    health reporting, and graceful shutdown.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        lease_seconds: float = 30.0,
        max_attempts: int = 3,
        backoff_base_seconds: float = 1.0,
        backoff_cap_seconds: float = 60.0,
    ) -> None:
        if lease_seconds <= 0:
            raise ValidationError("lease_seconds must be positive")
        if max_attempts < 1:
            raise ValidationError("max_attempts must be at least 1")
        self._clock = clock
        self._lease_seconds = lease_seconds
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base_seconds
        self._backoff_cap = backoff_cap_seconds
        self._lock = threading.RLock()
        self._messages: dict[str, _InMemoryRecord] = {}
        self._idempotency_keys: dict[str, str] = {}
        self._workers: dict[str, dict[str, Any]] = {}
        self._shutting_down = False
        self._fail_next_publish = False
        self._history: deque[tuple[str, str]] = deque(maxlen=1000)

    def register_worker(self, worker_id: str, *, capacity: int = 1, token: str = "") -> None:
        if not worker_id.strip():
            raise ValidationError("worker_id must be non-empty")
        with self._lock:
            self._workers[worker_id] = {
                "worker_id": worker_id,
                "capacity": max(0, int(capacity)),
                "token": token,
                "state": "active",
                "last_heartbeat_at": self._clock(),
            }

    def inject_publish_failure(self, enabled: bool = True) -> None:
        """Deterministic fault injection for offline broker-failure tests."""
        with self._lock:
            self._fail_next_publish = enabled

    def _backoff(self, attempts: int) -> float:
        return min(self._backoff_base * (2 ** max(attempts - 1, 0)), self._backoff_cap)

    def _reap_locked(self, now: float, queue: str | None = None) -> int:
        reaped = 0
        for rec in self._messages.values():
            if queue is not None and rec.queue != queue:
                continue
            if rec.state == "leased" and rec.expires_at is not None and rec.expires_at <= now:
                self._retry_or_dead_locked(rec, now, "lease_expired", delay_seconds=None)
                reaped += 1
        return reaped

    def _retry_or_dead_locked(
        self, rec: _InMemoryRecord, now: float, error: str, *, delay_seconds: float | None
    ) -> str:
        rec.owner = None
        rec.expires_at = None
        rec.last_error = error[:500]
        if rec.attempts >= rec.max_attempts:
            rec.state = "dead"
            self._history.append(("dead", rec.message_id))
            return "dead"
        delay = self._backoff(rec.attempts) if delay_seconds is None else max(0.0, delay_seconds)
        rec.state = "ready"
        rec.visible_at = now + delay
        self._history.append(("retry", rec.message_id))
        return "retry"

    def publish(
        self,
        queue: str,
        body: dict[str, Any],
        *,
        message_id: str,
        correlation_id: str = "",
        idempotency_key: str = "",
        priority: int = 0,
        max_attempts: int | None = None,
    ) -> bool:
        if not queue.strip() or not message_id.strip():
            raise ValidationError("queue and message_id must be non-empty")
        with self._lock:
            if self._shutting_down:
                raise ConflictError("transport is shutting down")
            if self._fail_next_publish:
                self._fail_next_publish = False
                raise RuntimeError("injected broker publish failure")
            if message_id in self._messages:
                return False
            if idempotency_key and idempotency_key in self._idempotency_keys:
                return False
            now = self._clock()
            rec = _InMemoryRecord(
                message_id=message_id,
                queue=queue,
                body=copy.deepcopy(body),
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
                priority=priority,
                max_attempts=self._max_attempts if max_attempts is None else max(1, max_attempts),
                now=now,
            )
            self._messages[message_id] = rec
            if idempotency_key:
                self._idempotency_keys[idempotency_key] = message_id
            self._history.append(("publish", message_id))
            return True

    def consume(
        self,
        queue: str,
        worker_id: str,
        *,
        limit: int = 1,
        token: str | None = None,
    ) -> list[BrokerMessage]:
        if limit < 1:
            raise ValidationError("limit must be at least 1")
        with self._lock:
            if self._shutting_down:
                return []
            if worker_id in self._workers:
                worker = self._workers[worker_id]
                if token is not None and worker["token"] and worker["token"] != token:
                    raise AuthenticationError("worker authentication failed")
                if worker["state"] != "active":
                    return []
                in_flight = sum(
                    1
                    for r in self._messages.values()
                    if r.state == "leased" and r.owner == worker_id
                )
                allowed = min(limit, max(0, int(worker["capacity"]) - in_flight))
            else:
                allowed = limit
            if allowed <= 0:
                return []
            now = self._clock()
            self._reap_locked(now, queue)
            candidates = sorted(
                (
                    r
                    for r in self._messages.values()
                    if r.queue == queue and r.state == "ready" and r.visible_at <= now
                ),
                key=lambda r: (-r.priority, r.created_at, r.message_id),
            )
            out: list[BrokerMessage] = []
            for rec in candidates[:allowed]:
                rec.state = "leased"
                rec.attempts += 1
                rec.fence += 1
                rec.owner = worker_id
                rec.expires_at = now + self._lease_seconds
                self._history.append(("consume", rec.message_id))
                out.append(
                    BrokerMessage(
                        metadata=DeliveryMetadata(
                            message_id=rec.message_id,
                            queue=rec.queue,
                            attempts=rec.attempts,
                            fence=rec.fence,
                            owner=worker_id,
                            expires_at=rec.expires_at,
                            correlation_id=rec.correlation_id,
                            idempotency_key=rec.idempotency_key,
                        ),
                        body=copy.deepcopy(rec.body),
                    )
                )
            return out

    def ack(self, message_id: str, worker_id: str, *, fence: int) -> str:
        with self._lock:
            rec = self._messages.get(message_id)
            if rec is None:
                raise NotFoundError("transport message not found")
            if rec.state == "done":
                if rec.owner == worker_id and rec.fence == fence:
                    return "duplicate"
                raise ConflictError("message already completed by another lease")
            now = self._clock()
            if (
                rec.state != "leased"
                or rec.owner != worker_id
                or rec.fence != fence
                or rec.expires_at is None
                or rec.expires_at <= now
            ):
                raise ConflictError("caller does not hold the current lease")
            rec.state = "done"
            rec.expires_at = None
            rec.last_error = None
            self._history.append(("ack", message_id))
            return "completed"

    def nack(
        self,
        message_id: str,
        worker_id: str,
        *,
        fence: int,
        error: str = "",
        delay_seconds: float | None = None,
    ) -> str:
        with self._lock:
            rec = self._messages.get(message_id)
            if rec is None:
                raise NotFoundError("transport message not found")
            now = self._clock()
            if (
                rec.state != "leased"
                or rec.owner != worker_id
                or rec.fence != fence
                or rec.expires_at is None
                or rec.expires_at <= now
            ):
                raise ConflictError("caller does not hold the current lease")
            return self._retry_or_dead_locked(rec, now, error, delay_seconds=delay_seconds)

    def dead_letters(self, queue: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "message_id": r.message_id,
                    "attempts": r.attempts,
                    "last_error": r.last_error,
                    "correlation_id": r.correlation_id,
                }
                for r in self._messages.values()
                if r.queue == queue and r.state == "dead"
            ]

    def counts(self, queue: str) -> dict[str, int]:
        with self._lock:
            out: dict[str, int] = {}
            for r in self._messages.values():
                if r.queue == queue:
                    out[r.state] = out.get(r.state, 0) + 1
            return out

    def health(self) -> TransportHealth:
        with self._lock:
            return TransportHealth(
                backend="in_memory",
                ready=not self._shutting_down,
                shutting_down=self._shutting_down,
                delivery_semantics="at_least_once",
                details={
                    "messages_total": len(self._messages),
                    "workers_total": len(self._workers),
                },
            )

    def shutdown(self) -> None:
        with self._lock:
            self._shutting_down = True


def create_transport(backend: str = "sqlite", **kwargs: Any) -> Any:
    """Configurable transport backend factory (no external broker deps required)."""
    name = backend.strip().lower()
    if name == "sqlite":
        from .transport import SqlTransport

        return SqlTransport(**kwargs)
    if name in {"memory", "in_memory", "local_broker"}:
        return InMemoryBrokerTransport(**kwargs)
    raise ValidationError(f"unsupported transport backend: {backend!r}")


__all__ = [
    "BrokerMessage",
    "DeliveryMetadata",
    "InMemoryBrokerTransport",
    "MessageTransport",
    "TransportHealth",
    "create_transport",
]
