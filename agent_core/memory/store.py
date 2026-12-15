"""Memory storage interface and an in-memory backend.

:class:`MemoryStore` is the Protocol every backend implements.  The durable
backend is :class:`agent_core.persistence.memory_store.SqliteMemoryStore`;
:class:`InMemoryMemoryStore` is a real, complete implementation for tests and
ephemeral runs (it enforces the same invariants: key uniqueness among active
records, compare-and-set on ``(version, status)``, ordered listing).

Every write is compare-and-set, so two concurrent updates of one record can
never silently overwrite each other.
"""

from __future__ import annotations

import threading
from collections.abc import Collection
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from datetime import datetime
from typing import Any, Protocol

from ..errors import ConflictError
from ..models import MemoryRecord, MemoryScope, MemoryStatus

#: ``list`` is a method name on the stores, so annotations use this alias.
MemoryList = list[MemoryRecord]


class MemoryStore(Protocol):
    def add(self, record: MemoryRecord) -> None: ...

    def get(self, memory_id: str) -> MemoryRecord | None: ...

    def find_active_by_key(
        self, *, agent_id: str, key_namespace: str, key: str
    ) -> MemoryRecord | None: ...

    def update(
        self, record: MemoryRecord, *, expected_version: int, expected_status: MemoryStatus
    ) -> bool:
        """Compare-and-set write; True only when version and status still matched."""
        ...

    def delete(self, memory_id: str) -> bool: ...

    def list(
        self,
        *,
        agent_id: str | None = None,
        statuses: Collection[MemoryStatus] = (MemoryStatus.ACTIVE,),
        limit: int | None = None,
        include_shared: bool = False,
    ) -> MemoryList:
        """Records in creation order; ``include_shared`` also returns shared
        records owned by other agents when ``agent_id`` is given."""
        ...

    def count(self, *, agent_id: str, status: MemoryStatus = MemoryStatus.ACTIVE) -> int: ...

    def expire_due(self, *, now: datetime) -> MemoryList:
        """Mark every active record whose ``expires_at`` has passed; return them."""
        ...

    def transaction(self) -> AbstractContextManager[Any]: ...

    def close(self) -> None: ...


class InMemoryMemoryStore:
    """Thread-safe, process-local memory store."""

    def __init__(self) -> None:
        self._records: dict[str, MemoryRecord] = {}
        self._lock = threading.RLock()

    def add(self, record: MemoryRecord) -> None:
        with self._lock:
            if record.id in self._records:
                raise ConflictError(f"memory already exists: {record.id}")
            if record.key is not None and record.status is MemoryStatus.ACTIVE:
                namespace = record.key_namespace()
                for other in self._records.values():
                    if (
                        other.status is MemoryStatus.ACTIVE
                        and other.agent_id == record.agent_id
                        and other.key == record.key
                        and other.key_namespace() == namespace
                    ):
                        raise ConflictError(
                            "an active memory with this key already exists",
                            details={"key": record.key, "memory_id": other.id},
                        )
            self._records[record.id] = record

    def get(self, memory_id: str) -> MemoryRecord | None:
        with self._lock:
            return self._records.get(memory_id)

    def find_active_by_key(
        self, *, agent_id: str, key_namespace: str, key: str
    ) -> MemoryRecord | None:
        with self._lock:
            for record in self._records.values():
                if (
                    record.status is MemoryStatus.ACTIVE
                    and record.agent_id == agent_id
                    and record.key == key
                    and record.key_namespace() == key_namespace
                ):
                    return record
        return None

    def update(
        self, record: MemoryRecord, *, expected_version: int, expected_status: MemoryStatus
    ) -> bool:
        with self._lock:
            current = self._records.get(record.id)
            if (
                current is None
                or current.version != expected_version
                or current.status is not expected_status
            ):
                return False
            self._records[record.id] = record
            return True

    def delete(self, memory_id: str) -> bool:
        with self._lock:
            return self._records.pop(memory_id, None) is not None

    def list(
        self,
        *,
        agent_id: str | None = None,
        statuses: Collection[MemoryStatus] = (MemoryStatus.ACTIVE,),
        limit: int | None = None,
        include_shared: bool = False,
    ) -> MemoryList:
        wanted = set(statuses)
        with self._lock:
            records = [
                record
                for record in self._records.values()
                if record.status in wanted
                and (
                    agent_id is None
                    or record.agent_id == agent_id
                    or (include_shared and record.scope is MemoryScope.SHARED)
                )
            ]
        records.sort(key=lambda record: (record.created_at, record.id))
        return records if limit is None else records[:limit]

    def count(self, *, agent_id: str, status: MemoryStatus = MemoryStatus.ACTIVE) -> int:
        with self._lock:
            return sum(
                1
                for record in self._records.values()
                if record.agent_id == agent_id and record.status is status
            )

    def expire_due(self, *, now: datetime) -> MemoryList:
        expired: list[MemoryRecord] = []
        with self._lock:
            due = [
                record
                for record in self._records.values()
                if record.status is MemoryStatus.ACTIVE
                and record.expires_at is not None
                and record.expires_at <= now
            ]
            for record in due:
                updated = replace(record, status=MemoryStatus.EXPIRED, updated_at=now)
                if self.update(
                    updated,
                    expected_version=record.version,
                    expected_status=MemoryStatus.ACTIVE,
                ):
                    expired.append(updated)
        return expired

    def transaction(self) -> AbstractContextManager[Any]:
        # Single-process store behind one lock: a write sequence is already atomic.
        return nullcontext()

    def close(self) -> None:
        return None


__all__ = ["InMemoryMemoryStore", "MemoryList", "MemoryStore"]
