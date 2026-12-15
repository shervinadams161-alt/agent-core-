"""Persisted statistics: domain metrics derived from the database at scrape time.

The database is the source of truth for everything the runtime did, so the
metrics endpoints aggregate it instead of keeping a second, drifting copy in
memory.  Every figure here is an aggregate over persisted rows:

* entities by status (agents, sessions, tasks, approvals, memory records);
* task attempts by outcome and their durations;
* tool executions by tool and outcome (``ok`` / ``error`` / ``denied``), with
  durations and error codes;
* model invocations by provider, model and status, with token usage, latency
  and error codes;
* errors by code, per source (task, tool, model);
* events by type.

Only aggregates leave the database: no task input, tool argument, memory
content, prompt or credential is read into a metric.  The queries are
``GROUP BY`` scans, so the cost grows with the number of rows; there is no
incremental counter and no cache.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any, Protocol

from ..lifecycle.machines import TERMINAL_TASK_STATES
from ..models import AgentStatus, ApprovalStatus, MemoryStatus, SessionStatus, TaskStatus
from .metrics import DEFAULT_BUCKETS, PrometheusSample, histogram_samples

#: Terminal task statuses as stored values (one definition, in the state machine).
TERMINAL_TASK_STATUSES = frozenset(status.value for status in TERMINAL_TASK_STATES)

#: Outcome label of a failed tool execution whose error code is a denial.
_DENIED_TOOL_CODES = frozenset({"permission_denied"})


class SqlSource(Protocol):
    """The read-only slice of the database handle these queries need."""

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None: ...

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]: ...


def _int(value: Any) -> int:
    return int(value) if value is not None else 0


def _float(value: Any) -> float:
    return float(value) if value is not None else 0.0


def _with_known_statuses(counts: Mapping[str, int], statuses: Iterable[Any]) -> dict[str, int]:
    """Every known status, zero-filled, plus any unknown value found in the table."""
    result = {str(getattr(status, "value", status)): 0 for status in statuses}
    for status, count in counts.items():
        result[str(status)] = result.get(str(status), 0) + int(count)
    return result


def _bucket_cases(column: str) -> str:
    return ", ".join(
        f"SUM(CASE WHEN {column} <= ? THEN 1 ELSE 0 END) AS b{index}"
        for index in range(len(DEFAULT_BUCKETS))
    )


def _histogram_from_row(row: sqlite3.Row | None) -> dict[str, Any]:
    """Build a cumulative histogram snapshot from one aggregate row."""
    if row is None:
        count = 0
        total = 0.0
        maximum = 0.0
        cumulative = [0] * len(DEFAULT_BUCKETS)
    else:
        count = _int(row["n"])
        total = _float(row["total"])
        maximum = _float(row["max_value"])
        cumulative = [_int(row[f"b{index}"]) for index in range(len(DEFAULT_BUCKETS))]
    buckets = {str(bound): cumulative[index] for index, bound in enumerate(DEFAULT_BUCKETS)}
    buckets["+Inf"] = count
    return {
        "count": count,
        "sum": round(total, 6),
        "avg": round(total / count, 6) if count else 0.0,
        "max": round(maximum, 6),
        "buckets": buckets,
    }


class PersistedStatistics:
    """Aggregates over the persisted rows of one database."""

    def __init__(self, db: SqlSource) -> None:
        self._db = db

    # -- primitives ---------------------------------------------------------
    def _status_counts(self, table: str) -> dict[str, int]:
        rows = self._db.query_all(f"SELECT status, COUNT(*) AS n FROM {table} GROUP BY status")
        return {str(row["status"]): _int(row["n"]) for row in rows}

    def _histogram(self, source_sql: str, column: str) -> dict[str, Any]:
        row = self._db.query_one(
            f"SELECT COUNT(*) AS n, SUM({column}) AS total, MAX({column}) AS max_value, "
            f"{_bucket_cases(column)} FROM ({source_sql})",
            tuple(DEFAULT_BUCKETS),
        )
        return _histogram_from_row(row)

    # -- snapshot -----------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        """Every persisted aggregate as JSON-friendly data."""
        agents = _with_known_statuses(self._status_counts("agents"), AgentStatus)
        sessions = _with_known_statuses(self._status_counts("sessions"), SessionStatus)
        tasks = _with_known_statuses(self._status_counts("tasks"), TaskStatus)
        approvals = _with_known_statuses(self._status_counts("approvals"), ApprovalStatus)
        memories = _with_known_statuses(self._status_counts("memories"), MemoryStatus)

        attempt_rows = self._db.query_all(
            "SELECT status, COUNT(*) AS n FROM task_attempts GROUP BY status"
        )
        attempts_by_status = {str(row["status"]): _int(row["n"]) for row in attempt_rows}
        attempt_durations = self._histogram(
            "SELECT MAX(0.0, (julianday(ended_at) - julianday(started_at)) * 86400.0) AS dur "
            "FROM task_attempts WHERE ended_at IS NOT NULL AND started_at IS NOT NULL",
            "dur",
        )

        tools = self._tool_statistics()
        models = self._model_statistics()

        task_errors = {
            str(row["code"]): _int(row["n"])
            for row in self._db.query_all(
                "SELECT COALESCE(json_extract(error, '$.code'), 'unknown') AS code, "
                "COUNT(*) AS n FROM tasks "
                "WHERE status IN ('failed', 'timed_out') AND error IS NOT NULL GROUP BY code"
            )
        }

        event_rows = self._db.query_all(
            "SELECT event_type, COUNT(*) AS n FROM events GROUP BY event_type"
        )
        events_by_type = {str(row["event_type"]): _int(row["n"]) for row in event_rows}

        totals_row = self._db.query_one(
            """
            SELECT (SELECT COUNT(*) FROM agents) AS agents,
                   (SELECT COUNT(*) FROM sessions) AS sessions,
                   (SELECT COUNT(*) FROM tasks) AS tasks,
                   (SELECT COUNT(*) FROM memories) AS memories,
                   (SELECT COUNT(*) FROM approvals) AS approvals,
                   (SELECT COUNT(*) FROM messages) AS messages,
                   (SELECT COUNT(*) FROM task_attempts) AS task_attempts,
                   (SELECT COUNT(*) FROM task_steps) AS task_steps,
                   (SELECT COUNT(*) FROM tool_executions) AS tool_executions,
                   (SELECT COUNT(*) FROM model_invocations) AS model_invocations,
                   (SELECT COUNT(*) FROM events) AS events
            """
        )
        totals = {
            name: _int(totals_row[name]) if totals_row is not None else 0
            for name in (
                "agents",
                "sessions",
                "tasks",
                "memories",
                "approvals",
                "messages",
                "task_attempts",
                "task_steps",
                "tool_executions",
                "model_invocations",
                "events",
            )
        }

        terminal = sum(count for status, count in tasks.items() if status in TERMINAL_TASK_STATUSES)
        return {
            "entities": {
                "agents": agents,
                "sessions": sessions,
                "tasks": tasks,
                "approvals": approvals,
                "memories": memories,
            },
            "totals": totals,
            "tasks": {
                "by_status": tasks,
                "total": totals["tasks"],
                "terminal": terminal,
                "active": totals["tasks"] - terminal,
            },
            "attempts": {
                "by_status": attempts_by_status,
                "total": totals["task_attempts"],
                "durations_seconds": attempt_durations,
            },
            "tools": tools,
            "models": models,
            "errors": {
                "tasks": task_errors,
                "tools": tools["errors_by_code"],
                "models": models["errors_by_code"],
            },
            "events": {"total": totals["events"], "by_type": events_by_type},
        }

    def _tool_statistics(self) -> dict[str, Any]:
        rows = self._db.query_all(
            """
            SELECT tool_name, ok, COALESCE(json_extract(error, '$.code'), '') AS code,
                   COUNT(*) AS n, SUM(duration_ms) AS total_ms, MAX(duration_ms) AS max_ms
              FROM tool_executions
             GROUP BY tool_name, ok, code
             ORDER BY tool_name
            """
        )
        by_tool: dict[str, dict[str, Any]] = {}
        errors_by_code: dict[str, int] = {}
        for row in rows:
            name = str(row["tool_name"])
            entry = by_tool.setdefault(
                name,
                {
                    "tool": name,
                    "total": 0,
                    "ok": 0,
                    "error": 0,
                    "denied": 0,
                    "total_duration_ms": 0.0,
                    "max_duration_ms": 0.0,
                },
            )
            count = _int(row["n"])
            entry["total"] += count
            entry["total_duration_ms"] += _float(row["total_ms"])
            entry["max_duration_ms"] = max(entry["max_duration_ms"], _float(row["max_ms"]))
            if _int(row["ok"]) == 1:
                entry["ok"] += count
                continue
            code = str(row["code"]) or "unknown"
            errors_by_code[code] = errors_by_code.get(code, 0) + count
            if code in _DENIED_TOOL_CODES:
                entry["denied"] += count
            else:
                entry["error"] += count

        duration_rows = self._db.query_all(
            f"SELECT tool_name, COUNT(*) AS n, SUM(duration_ms / 1000.0) AS total, "
            f"MAX(duration_ms / 1000.0) AS max_value, {_bucket_cases('duration_ms / 1000.0')} "
            "FROM tool_executions GROUP BY tool_name",
            tuple(DEFAULT_BUCKETS),
        )
        durations = {str(row["tool_name"]): _histogram_from_row(row) for row in duration_rows}

        items: list[dict[str, Any]] = []
        for name in sorted(by_tool):
            entry = by_tool[name]
            total = entry["total"]
            items.append(
                {
                    "tool": name,
                    "total": total,
                    "ok": entry["ok"],
                    "error": entry["error"],
                    "denied": entry["denied"],
                    "avg_duration_ms": round(entry["total_duration_ms"] / total, 3)
                    if total
                    else 0.0,
                    "max_duration_ms": round(entry["max_duration_ms"], 3),
                    "durations_seconds": durations.get(name, _histogram_from_row(None)),
                }
            )
        return {
            "total": sum(item["total"] for item in items),
            "by_tool": items,
            "errors_by_code": dict(sorted(errors_by_code.items())),
        }

    def _model_statistics(self) -> dict[str, Any]:
        rows = self._db.query_all(
            """
            SELECT provider, model, status, COUNT(*) AS n,
                   SUM(latency_ms) AS total_ms, MAX(latency_ms) AS max_ms,
                   SUM(COALESCE(json_extract(usage, '$.input_tokens'), 0)) AS input_tokens,
                   SUM(COALESCE(json_extract(usage, '$.output_tokens'), 0)) AS output_tokens
              FROM model_invocations
             GROUP BY provider, model, status
             ORDER BY provider, model, status
            """
        )
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        errors_by_code: dict[str, int] = {}
        for row in rows:
            key = (str(row["provider"]), str(row["model"]))
            entry = grouped.setdefault(
                key,
                {
                    "provider": key[0],
                    "model": key[1],
                    "total": 0,
                    "succeeded": 0,
                    "failed": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "total_latency_ms": 0.0,
                    "max_latency_ms": 0.0,
                },
            )
            count = _int(row["n"])
            entry["total"] += count
            entry["total_latency_ms"] += _float(row["total_ms"])
            entry["max_latency_ms"] = max(entry["max_latency_ms"], _float(row["max_ms"]))
            entry["input_tokens"] += _int(row["input_tokens"])
            entry["output_tokens"] += _int(row["output_tokens"])
            if str(row["status"]) == "succeeded":
                entry["succeeded"] += count
            else:
                entry["failed"] += count

        for row in self._db.query_all(
            "SELECT COALESCE(error_code, 'unknown') AS code, COUNT(*) AS n "
            "FROM model_invocations WHERE status != 'succeeded' GROUP BY code"
        ):
            errors_by_code[str(row["code"])] = _int(row["n"])

        latency_rows = self._db.query_all(
            f"SELECT provider, COUNT(*) AS n, SUM(latency_ms / 1000.0) AS total, "
            f"MAX(latency_ms / 1000.0) AS max_value, {_bucket_cases('latency_ms / 1000.0')} "
            "FROM model_invocations GROUP BY provider",
            tuple(DEFAULT_BUCKETS),
        )
        latency = {str(row["provider"]): _histogram_from_row(row) for row in latency_rows}

        items: list[dict[str, Any]] = []
        for key in sorted(grouped):
            entry = grouped[key]
            total = entry["total"]
            items.append(
                {
                    "provider": entry["provider"],
                    "model": entry["model"],
                    "total": total,
                    "succeeded": entry["succeeded"],
                    "failed": entry["failed"],
                    "input_tokens": entry["input_tokens"],
                    "output_tokens": entry["output_tokens"],
                    "total_tokens": entry["input_tokens"] + entry["output_tokens"],
                    "avg_latency_ms": round(entry["total_latency_ms"] / total, 3) if total else 0.0,
                    "max_latency_ms": round(entry["max_latency_ms"], 3),
                }
            )
        return {
            "total": sum(item["total"] for item in items),
            "by_provider_model": items,
            "errors_by_code": dict(sorted(errors_by_code.items())),
            "latency_seconds_by_provider": dict(sorted(latency.items())),
        }

    # -- Prometheus ---------------------------------------------------------
    def prometheus_samples(
        self, snapshot: Mapping[str, Any] | None = None
    ) -> list[PrometheusSample]:
        """The snapshot rendered as Prometheus samples (counters and gauges)."""
        data = snapshot if snapshot is not None else self.snapshot()
        samples: list[PrometheusSample] = []

        def gauge(name: str, labels: Mapping[str, str], value: float, help_text: str) -> None:
            samples.append(
                PrometheusSample(
                    name=name, value=value, labels=dict(labels), family_type="gauge", help=help_text
                )
            )

        def counter(name: str, labels: Mapping[str, str], value: float, help_text: str) -> None:
            samples.append(
                PrometheusSample(
                    name=name,
                    value=value,
                    labels=dict(labels),
                    family_type="counter",
                    help=help_text,
                )
            )

        entities = data["entities"]
        for entity, help_text in (
            ("agents", "Agents by lifecycle status."),
            ("sessions", "Sessions by status."),
            ("tasks", "Tasks by status."),
            ("approvals", "Approvals by status."),
            ("memories", "Memory records by status."),
        ):
            for status, count in sorted(entities[entity].items()):
                gauge(f"agent_core_{entity}", {"status": status}, count, help_text)

        for status, count in sorted(data["attempts"]["by_status"].items()):
            counter(
                "agent_core_task_attempts_total",
                {"status": status},
                count,
                "Persisted task execution attempts by outcome.",
            )
        samples.extend(
            histogram_samples(
                "agent_core_task_attempt_duration_seconds",
                {},
                data["attempts"]["durations_seconds"],
                help_text="Duration of finished task attempts in seconds.",
            )
        )

        for item in data["tools"]["by_tool"]:
            for outcome in ("ok", "error", "denied"):
                counter(
                    "agent_core_tool_executions_total",
                    {"tool": item["tool"], "outcome": outcome},
                    item[outcome],
                    "Persisted tool executions by tool and outcome.",
                )
            samples.extend(
                histogram_samples(
                    "agent_core_tool_execution_duration_seconds",
                    {"tool": item["tool"]},
                    item["durations_seconds"],
                    help_text="Duration of persisted tool executions in seconds.",
                )
            )

        for item in data["models"]["by_provider_model"]:
            labels = {"provider": item["provider"], "model": item["model"]}
            for status in ("succeeded", "failed"):
                counter(
                    "agent_core_model_requests_total",
                    {**labels, "status": status},
                    item[status],
                    "Persisted model invocations by provider, model and status.",
                )
            for kind in ("input", "output"):
                counter(
                    "agent_core_model_tokens_total",
                    {**labels, "kind": kind},
                    item[f"{kind}_tokens"],
                    "Tokens reported by persisted model invocations.",
                )
        for provider, histogram in data["models"]["latency_seconds_by_provider"].items():
            samples.extend(
                histogram_samples(
                    "agent_core_model_request_duration_seconds",
                    {"provider": provider},
                    histogram,
                    help_text="Latency of persisted model invocations in seconds.",
                )
            )

        for source, codes in data["errors"].items():
            for code, count in sorted(codes.items()):
                counter(
                    "agent_core_errors_total",
                    {"source": source, "code": code},
                    count,
                    "Persisted errors by source (task, tool, model) and code.",
                )

        for event_type, count in sorted(data["events"]["by_type"].items()):
            counter(
                "agent_core_events_total",
                {"type": event_type},
                count,
                "Persisted events by type.",
            )
        return samples


__all__ = ["PersistedStatistics", "SqlSource"]
