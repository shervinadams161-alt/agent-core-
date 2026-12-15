"""Durable SQLite backend for memory records.

Implements :class:`agent_core.memory.store.MemoryStore` on top of the shared
:class:`~agent_core.persistence.database.SqliteDatabase` handle, so memory
writes take part in the same locking and transaction helper as everything else.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import datetime
from typing import Any

from ..clock import format_iso, parse_iso
from ..errors import ConflictError
from ..memory.store import MemoryList, MemoryStore
from ..models import MemoryRecord, MemoryScope, MemoryStatus
from .database import SqliteDatabase
from .repositories import timestamp_order_sql

_COLUMNS: tuple[str, ...] = (
    "id",
    "agent_id",
    "session_id",
    "scope",
    "kind",
    "key",
    "key_namespace",
    "content",
    "data",
    "tags",
    "importance",
    "confidence",
    "source",
    "status",
    "version",
    "supersedes_id",
    "created_at",
    "updated_at",
    "expires_at",
)
_COLUMN_LIST = ", ".join(_COLUMNS)


def _row_to_memory(row: sqlite3.Row) -> MemoryRecord:
    return MemoryRecord(
        id=row["id"],
        agent_id=row["agent_id"],
        session_id=row["session_id"],
        scope=MemoryScope(row["scope"]),
        kind=row["kind"],
        key=row["key"],
        content=row["content"],
        data=json.loads(row["data"]),
        tags=tuple(json.loads(row["tags"])),
        importance=float(row["importance"]),
        confidence=float(row["confidence"]),
        source=row["source"],
        status=MemoryStatus(row["status"]),
        version=int(row["version"]),
        supersedes_id=row["supersedes_id"],
        created_at=parse_iso(row["created_at"]),
        updated_at=parse_iso(row["updated_at"]),
        expires_at=parse_iso(row["expires_at"]) if row["expires_at"] else None,
    )


class SqliteMemoryStore:
    """Memory records persisted in the ``memories`` table (migration v4)."""

    def __init__(self, db: SqliteDatabase) -> None:
        self._db = db

    def add(self, record: MemoryRecord) -> None:
        try:
            self._db.execute(
                f"INSERT INTO memories ({_COLUMN_LIST}) VALUES ({', '.join('?' * len(_COLUMNS))})",
                self._values(record),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(
                f"memory already exists or its key is taken: {record.id}",
                details={"memory_id": record.id, "key": record.key},
            ) from exc

    @staticmethod
    def _values(record: MemoryRecord) -> tuple[Any, ...]:
        return (
            record.id,
            record.agent_id,
            record.session_id,
            record.scope.value,
            record.kind,
            record.key,
            record.key_namespace(),
            record.content,
            json.dumps(record.data),
            json.dumps(list(record.tags)),
            float(record.importance),
            float(record.confidence),
            record.source,
            record.status.value,
            int(record.version),
            record.supersedes_id,
            format_iso(record.created_at),
            format_iso(record.updated_at),
            format_iso(record.expires_at),
        )

    def get(self, memory_id: str) -> MemoryRecord | None:
        row = self._db.query_one("SELECT * FROM memories WHERE id = ?", (memory_id,))
        return _row_to_memory(row) if row else None

    def find_active_by_key(
        self, *, agent_id: str, key_namespace: str, key: str
    ) -> MemoryRecord | None:
        row = self._db.query_one(
            "SELECT * FROM memories WHERE agent_id = ? AND key_namespace = ? AND key = ? "
            "AND status = 'active'",
            (agent_id, key_namespace, key),
        )
        return _row_to_memory(row) if row else None

    def update(
        self, record: MemoryRecord, *, expected_version: int, expected_status: MemoryStatus
    ) -> bool:
        assignments = ", ".join(f"{column} = ?" for column in _COLUMNS)
        cursor = self._db.execute(
            f"UPDATE memories SET {assignments} WHERE id = ? AND version = ? AND status = ?",
            (*self._values(record), record.id, int(expected_version), expected_status.value),
        )
        return cursor.rowcount == 1

    def delete(self, memory_id: str) -> bool:
        cursor = self._db.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
        return cursor.rowcount == 1

    def list(
        self,
        *,
        agent_id: str | None = None,
        statuses: Collection[MemoryStatus] = (MemoryStatus.ACTIVE,),
        limit: int | None = None,
        include_shared: bool = False,
    ) -> MemoryList:
        wanted = [status.value for status in statuses]
        if not wanted:
            return []
        placeholders = ", ".join("?" * len(wanted))
        sql = f"SELECT * FROM memories WHERE status IN ({placeholders})"
        params: list[Any] = list(wanted)
        if agent_id is not None:
            sql += (
                " AND (agent_id = ? OR scope = 'shared')" if include_shared else " AND agent_id = ?"
            )
            params.append(agent_id)
        sql += f" ORDER BY {timestamp_order_sql('created_at')}, id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        return [_row_to_memory(row) for row in self._db.query_all(sql, tuple(params))]

    def count(self, *, agent_id: str, status: MemoryStatus = MemoryStatus.ACTIVE) -> int:
        row = self._db.query_one(
            "SELECT COUNT(*) AS n FROM memories WHERE agent_id = ? AND status = ?",
            (agent_id, status.value),
        )
        return int(row["n"]) if row else 0

    def expire_due(self, *, now: datetime) -> MemoryList:
        # Timestamps are compared as datetimes in Python: ISO strings with and
        # without fractional seconds do not order lexicographically.
        rows = self._db.query_all(
            "SELECT * FROM memories WHERE status = 'active' AND expires_at IS NOT NULL"
        )
        expired: MemoryList = []
        for row in rows:
            record = _row_to_memory(row)
            if record.expires_at is None or record.expires_at > now:
                continue
            updated = replace(record, status=MemoryStatus.EXPIRED, updated_at=now)
            if self.update(
                updated, expected_version=record.version, expected_status=MemoryStatus.ACTIVE
            ):
                expired.append(updated)
        return expired

    def transaction(self) -> AbstractContextManager[Any]:
        return self._db.transaction()

    def close(self) -> None:
        # The database handle is owned by the unit of work.
        return None


# Structural check kept close to the implementation: a missing method on the
# durable backend is a programming error, not a runtime surprise.
_: type[MemoryStore] = SqliteMemoryStore

__all__ = ["SqliteMemoryStore"]
