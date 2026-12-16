"""One-call operational snapshot: is the runtime healthy, and what is it doing?

``GET /v1/diagnostics`` answers the questions an operator asks first when
something looks wrong, without needing shell access:

* can the database be reached, which schema version is applied, how big is it;
* how long has this process been up;
* how many entities exist, by status (the persisted aggregates);
* which ``running`` tasks have not made progress for too long (*stuck*);
* the health of every registered model provider and the tool registry;
* the most recent task, tool and model errors;
* the effective configuration (secrets reduced to presence flags).

Nothing here exposes a file path, a credential, a prompt, a tool argument or a
memory record.  Error messages are passed through the shared redactor before
they leave the process.

``status`` is ``failing`` when the database cannot be read, ``degraded`` when a
task is stuck or a provider that should be able to serve cannot, and ``ok``
otherwise.  A provider that is *disabled by configuration* is not a problem.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from typing import Any, Protocol

from .. import __version__
from ..clock import Clock, SystemClock, format_iso, parse_iso
from ..config import Settings
from ..errors import ValidationError
from .metrics import MetricsRegistry
from .redaction import redact_text
from .statistics import PersistedStatistics

RECENT_ERRORS_LIMIT = 10
STUCK_TASK_LIMIT = 100
#: Provider health statuses that mean "not a problem".
_BENIGN_PROVIDER_STATUSES = frozenset({"disabled"})


class _ToolRegistry(Protocol):
    def list_specs(self) -> list[Any]: ...

    def is_enabled(self, name: str) -> bool: ...


class _Providers(Protocol):
    def health_snapshot(self) -> list[Any]: ...

    def names(self) -> list[str]: ...


class _Worker(Protocol):
    def status(self) -> dict[str, Any]: ...


class _BudgetLedger(Protocol):
    def snapshot(self) -> Any: ...

    @property
    def limits(self) -> Any: ...


def _error_fields(raw: Any) -> tuple[str | None, str | None]:
    """``(code, message)`` of a stored error JSON, redacted."""
    if not raw:
        return None, None
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return "unknown", None
    if not isinstance(parsed, dict):
        return "unknown", None
    code = parsed.get("code")
    message = parsed.get("message")
    return (
        str(code) if code is not None else "unknown",
        redact_text(str(message)) if message is not None else None,
    )


class Diagnostics:
    """Builds the diagnostics snapshot from the wired services."""

    def __init__(
        self,
        db: Any,
        *,
        statistics: PersistedStatistics,
        metrics: MetricsRegistry,
        settings: Settings,
        clock: Clock | None = None,
        providers: _Providers | None = None,
        registry: _ToolRegistry | None = None,
        worker: _Worker | None = None,
        stuck_after_seconds: int | None = None,
        budget_ledger: _BudgetLedger | None = None,
    ) -> None:
        self._db = db
        self._statistics = statistics
        self._metrics = metrics
        self._settings = settings
        self._clock = clock or SystemClock()
        self._providers = providers
        self._registry = registry
        self._worker = worker
        self._budget_ledger = budget_ledger
        self._stuck_after = (
            settings.diagnostics_stuck_task_seconds
            if stuck_after_seconds is None
            else int(stuck_after_seconds)
        )

    # -- sections -----------------------------------------------------------
    def _database(self) -> dict[str, Any]:
        try:
            self._db.query_one("SELECT 1 AS ok")
            version_row = self._db.query_one("SELECT MAX(version) AS v FROM schema_migrations")
            page_count = self._db.query_one("PRAGMA page_count")
            page_size = self._db.query_one("PRAGMA page_size")
            journal = self._db.query_one("PRAGMA journal_mode")
        except sqlite3.Error as exc:
            return {"reachable": False, "error": type(exc).__name__}
        size = int(page_count["page_count"]) * int(page_size["page_size"])
        return {
            "reachable": True,
            "schema_version": int(version_row["v"]) if version_row and version_row["v"] else 0,
            "size_bytes": size,
            "journal_mode": str(journal["journal_mode"]) if journal else None,
        }

    def _stuck_tasks(self, threshold: int) -> list[dict[str, Any]]:
        now = self._clock.now()
        cutoff = now - timedelta(seconds=threshold)
        rows = self._db.query_all(
            """
            SELECT id, agent_id, title, started_at, updated_at
              FROM tasks
             WHERE status = 'running' AND julianday(updated_at) < julianday(?)
             ORDER BY updated_at
             LIMIT ?
            """,
            (format_iso(cutoff), STUCK_TASK_LIMIT),
        )
        stuck: list[dict[str, Any]] = []
        for row in rows:
            updated_at = parse_iso(str(row["updated_at"]))
            stuck.append(
                {
                    "task_id": str(row["id"]),
                    "agent_id": str(row["agent_id"]),
                    "title": str(row["title"]),
                    "started_at": row["started_at"],
                    "updated_at": str(row["updated_at"]),
                    "idle_seconds": round(max(0.0, (now - updated_at).total_seconds()), 3),
                }
            )
        return stuck

    def _recent_errors(self) -> dict[str, list[dict[str, Any]]]:
        task_rows = self._db.query_all(
            """
            SELECT id, status, error, updated_at FROM tasks
             WHERE status IN ('failed', 'timed_out') AND error IS NOT NULL
             ORDER BY updated_at DESC, id DESC LIMIT ?
            """,
            (RECENT_ERRORS_LIMIT,),
        )
        tool_rows = self._db.query_all(
            """
            SELECT id, tool_name, error, created_at FROM tool_executions
             WHERE ok = 0 AND error IS NOT NULL
             ORDER BY created_at DESC, id DESC LIMIT ?
            """,
            (RECENT_ERRORS_LIMIT,),
        )
        model_rows = self._db.query_all(
            """
            SELECT id, provider, model, error_code, error_message, created_at
              FROM model_invocations
             WHERE status != 'succeeded'
             ORDER BY created_at DESC, id DESC LIMIT ?
            """,
            (RECENT_ERRORS_LIMIT,),
        )
        tasks = []
        for row in task_rows:
            code, message = _error_fields(row["error"])
            tasks.append(
                {
                    "task_id": str(row["id"]),
                    "status": str(row["status"]),
                    "code": code,
                    "message": message,
                    "at": str(row["updated_at"]),
                }
            )
        tools = []
        for row in tool_rows:
            code, message = _error_fields(row["error"])
            tools.append(
                {
                    "execution_id": str(row["id"]),
                    "tool": str(row["tool_name"]),
                    "code": code,
                    "message": message,
                    "at": str(row["created_at"]),
                }
            )
        models = [
            {
                "invocation_id": str(row["id"]),
                "provider": str(row["provider"]),
                "model": str(row["model"]),
                "code": str(row["error_code"]) if row["error_code"] else "unknown",
                "message": redact_text(str(row["error_message"])) if row["error_message"] else None,
                "at": str(row["created_at"]),
            }
            for row in model_rows
        ]
        return {"tasks": tasks, "tools": tools, "models": models}

    def _provider_health(self) -> list[dict[str, Any]]:
        if self._providers is None:
            return []
        return [health.to_dict() for health in self._providers.health_snapshot()]

    def _budget(self) -> dict[str, Any] | None:
        if self._budget_ledger is None:
            return None
        snapshot = self._budget_ledger.snapshot()
        limits = self._budget_ledger.limits
        return {
            "limits": {
                "max_tokens": limits.max_tokens,
                "max_cost_usd": limits.max_cost_usd,
                "fail_on_unknown_pricing": limits.fail_on_unknown_pricing,
            },
            **snapshot.to_dict(),
        }

    def _tools(self) -> dict[str, Any]:
        if self._registry is None:
            return {"registered": 0, "enabled": 0, "disabled": []}
        names = [str(spec.name) for spec in self._registry.list_specs()]
        disabled = [name for name in names if not self._registry.is_enabled(name)]
        return {
            "registered": len(names),
            "enabled": len(names) - len(disabled),
            "disabled": sorted(disabled),
        }

    # -- snapshot -----------------------------------------------------------
    def snapshot(self, *, stuck_after_seconds: int | None = None) -> dict[str, Any]:
        """The full diagnostics document."""
        threshold = self._stuck_after if stuck_after_seconds is None else int(stuck_after_seconds)
        if threshold < 1:
            raise ValidationError(
                "stuck_after_seconds must be a positive integer",
                details={"field": "stuck_after_seconds"},
            )
        now = self._clock.now()
        database = self._database()
        providers = self._provider_health()
        stuck = self._stuck_tasks(threshold) if database["reachable"] else []
        if not database["reachable"]:
            status = "failing"
            persisted: dict[str, Any] = {}
        else:
            persisted = self._statistics.snapshot()
            unusable = [
                health
                for health in providers
                if not health["available"] and health["status"] not in _BENIGN_PROVIDER_STATUSES
            ]
            status = "degraded" if stuck or unusable else "ok"

        return {
            "status": status,
            "version": __version__,
            "api": "v1",
            "checked_at": format_iso(now),
            "process": {
                "started_at": format_iso(self._metrics.started_at),
                "uptime_seconds": round(self._metrics.uptime_seconds(), 3),
            },
            "database": database,
            "entities": persisted.get("entities", {}),
            "totals": persisted.get("totals", {}),
            "tasks": {
                "by_status": persisted.get("tasks", {}).get("by_status", {}),
                "stuck_after_seconds": threshold,
                "stuck": stuck,
            },
            "worker": self._worker.status() if self._worker is not None else None,
            "providers": providers,
            "budget": self._budget() if database["reachable"] else None,
            "tools": self._tools(),
            "recent_errors": self._recent_errors() if database["reachable"] else {},
            "configuration": self._settings.to_public_dict(include_paths=False),
        }


__all__ = ["Diagnostics"]
