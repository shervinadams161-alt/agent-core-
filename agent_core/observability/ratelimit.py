"""Optional in-memory fixed-window rate limiter (per client, per process).

Disabled unless ``AGENT_CORE_API_RATE_LIMIT_PER_MINUTE`` is set to a positive
integer.  When enabled, every request that reaches the API — authenticated or
not — consumes one unit of the caller's window; a caller that exceeds the limit
receives ``429`` with ``Retry-After`` and the ``X-RateLimit-*`` headers.

Honest scope: the counters live in this process's memory.  They are lost on
restart, are not shared between processes or replicas, and a client is
identified by its socket peer address only.  Forwarding headers
(``X-Forwarded-For``) are **not** trusted, so every client behind one proxy
shares a single window.  Use an external limiter at the edge for anything
stronger.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

DEFAULT_WINDOW_SECONDS = 60.0
#: Upper bound on tracked clients so a spoofed source cannot grow memory
#: without limit; the least recently seen windows are dropped first.
DEFAULT_MAX_CLIENTS = 10_000


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    """Outcome of one :meth:`FixedWindowRateLimiter.check` call."""

    allowed: bool
    limit: int
    remaining: int
    reset_seconds: int

    def headers(self) -> dict[str, str]:
        """``X-RateLimit-*`` headers describing the caller's window."""
        return {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(self.remaining),
            "X-RateLimit-Reset": str(self.reset_seconds),
        }


class FixedWindowRateLimiter:
    """Allow at most ``limit`` requests per client per fixed window."""

    def __init__(
        self,
        limit_per_minute: int,
        *,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        time_fn: Callable[[], float] = time.monotonic,
        max_clients: int = DEFAULT_MAX_CLIENTS,
    ) -> None:
        if limit_per_minute < 1:
            raise ValueError("limit_per_minute must be >= 1 (0 disables the limiter)")
        self._limit = int(limit_per_minute)
        self._window = float(window_seconds)
        self._time = time_fn
        self._max_clients = max(1, int(max_clients))
        self._lock = threading.Lock()
        # client -> (window start, requests seen in the window); insertion
        # ordered, which is also least-recently-started first.
        self._windows: dict[str, tuple[float, int]] = {}

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def window_seconds(self) -> float:
        return self._window

    def tracked_clients(self) -> int:
        with self._lock:
            return len(self._windows)

    def reset(self) -> None:
        """Forget every window (process teardown and tests)."""
        with self._lock:
            self._windows.clear()

    def check(self, client: str) -> RateLimitDecision:
        """Count one request from ``client`` and decide whether it may proceed."""
        now = self._time()
        with self._lock:
            started, count = self._windows.get(client, (now, 0))
            if now - started >= self._window:
                started, count = now, 0
            count += 1
            if client in self._windows:
                del self._windows[client]  # re-insert so eviction is by recency
            self._windows[client] = (started, count)
            if len(self._windows) > self._max_clients:
                self._evict_locked(now)
            # Compute the remainder as ``window - elapsed`` rather than
            # ``(started + window) - now``: on a fresh window ``started == now``
            # and adding the window to a large monotonic timestamp before
            # subtracting it can round up to just past the window (e.g.
            # 60.000000000000114), which ``ceil`` would turn into 61.
            elapsed = now - started
            reset_seconds = max(0, math.ceil(self._window - elapsed))
            return RateLimitDecision(
                allowed=count <= self._limit,
                limit=self._limit,
                remaining=max(0, self._limit - count),
                reset_seconds=reset_seconds,
            )

    def _evict_locked(self, now: float) -> None:
        expired = [
            client
            for client, (started, _) in self._windows.items()
            if now - started >= self._window
        ]
        for client in expired:
            del self._windows[client]
        while len(self._windows) > self._max_clients:
            self._windows.pop(next(iter(self._windows)))


__all__ = [
    "DEFAULT_MAX_CLIENTS",
    "DEFAULT_WINDOW_SECONDS",
    "FixedWindowRateLimiter",
    "RateLimitDecision",
]
