"""Tool ecosystem upgrades: idempotency store, health monitoring, and dependency
cycle validation."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..errors import ValidationError


class ToolIdempotencyStore:
    """Caches deterministic tool outputs by idempotency key to prevent duplicate side effects."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._entries: dict[str, Any] = {}

    def get(self, key: str) -> tuple[bool, Any]:
        with self._lock:
            if key in self._entries:
                return True, self._entries[key]
            return False, None

    def put(self, key: str, result: Any) -> None:
        with self._lock:
            self._entries[key] = result


@dataclass
class _ToolHealthStats:
    calls: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    total_ms: float = 0.0
    healthy: bool = True


class ToolHealthMonitor:
    """Tracks tool execution reliability and flags degraded tools."""

    def __init__(self, *, unhealthy_threshold: int = 3) -> None:
        self._threshold = max(1, unhealthy_threshold)
        self._lock = threading.RLock()
        self._stats: dict[str, _ToolHealthStats] = {}

    def record(self, tool_name: str, *, succeeded: bool, latency_ms: float) -> bool:
        with self._lock:
            st = self._stats.setdefault(tool_name, _ToolHealthStats())
            st.calls += 1
            st.total_ms += max(0.0, latency_ms)
            if succeeded:
                st.consecutive_failures = 0
                st.healthy = True
            else:
                st.failures += 1
                st.consecutive_failures += 1
                if st.consecutive_failures >= self._threshold:
                    st.healthy = False
            return st.healthy

    def is_healthy(self, tool_name: str) -> bool:
        with self._lock:
            st = self._stats.get(tool_name)
            return True if st is None else st.healthy

    def summary(self, tool_name: str) -> dict[str, Any]:
        with self._lock:
            st = self._stats.get(tool_name)
            if st is None:
                return {"calls": 0, "failures": 0, "healthy": True, "avg_latency_ms": 0.0}
            return {
                "calls": st.calls,
                "failures": st.failures,
                "healthy": st.healthy,
                "avg_latency_ms": round(st.total_ms / st.calls, 3) if st.calls else 0.0,
            }


def validate_tool_dependencies(dependencies: Mapping[str, Sequence[str]]) -> list[str]:
    """Validate that all tool dependencies exist and form a DAG; returns topological order."""
    for tool_name, deps in dependencies.items():
        for dep in deps:
            if dep not in dependencies:
                raise ValidationError(f"Tool {tool_name!r} depends on unregistered tool {dep!r}")
    in_deg = {t: len(deps) for t, deps in dependencies.items()}
    adj: dict[str, list[str]] = {t: [] for t in dependencies}
    for t, deps in dependencies.items():
        for dep in deps:
            adj[dep].append(t)
    q = sorted(t for t, d in in_deg.items() if d == 0)
    order: list[str] = []
    while q:
        cur = q.pop(0)
        order.append(cur)
        for nxt in adj[cur]:
            in_deg[nxt] -= 1
            if in_deg[nxt] == 0:
                q.append(nxt)
                q.sort()
    if len(order) != len(dependencies):
        raise ValidationError("Tool dependency graph contains a cycle")
    return order


class SqliteToolIdempotencyStore:
    """SQLite-backed persistent tool idempotency store (survives process restarts)."""

    def __init__(self, db: Any) -> None:
        self._db = db
        self._lock = threading.RLock()

    def get(self, key: str) -> tuple[bool, Any]:
        import json

        with self._lock:
            with self._db.transaction() as conn:
                row = conn.execute(
                    "SELECT result_json FROM tool_idempotency WHERE scope_key = ?",
                    (key,),
                ).fetchone()
            if row is None:
                return False, None
            return True, json.loads(row["result_json"])

    def put(self, key: str, result: Any, *, tool_name: str = "tool") -> None:
        import json
        from datetime import UTC, datetime

        payload = json.dumps(result, sort_keys=True)
        now_iso = datetime.now(UTC).isoformat()
        with self._lock, self._db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO tool_idempotency (
                    scope_key, tool_name, result_json, created_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (key, tool_name, payload, now_iso),
            )
