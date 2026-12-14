"""Storage contracts and offline adapters for layered memory.

``InMemoryMemoryStorage`` is the default, bounded adapter. ``FileMemoryStorage``
adds atomic JSON snapshots over the existing ``FileStore`` and migrates legacy
v1 key/value snapshots without dropping their values.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from agent_core.errors import MemoryConflictError, ValidationError
from agent_core.memory_types import ConflictPolicy, MemoryLayer, MemoryRecord
from agent_core.persistence import FileStore
from agent_core.security import validate_identifier, validate_input


@dataclass(frozen=True, slots=True)
class MemoryWriteResult:
    """Outcome of an atomic storage write."""

    record: MemoryRecord
    created: bool
    updated: bool
    deduplicated: bool = False
    evicted: tuple[MemoryRecord, ...] = ()


class MemoryStorage(Protocol):
    """Owner-scoped repository contract used by managers and retrievers."""

    def get(
        self,
        owner_id: str,
        key: str,
        *,
        layer: MemoryLayer = MemoryLayer.LONG_TERM,
        task_id: str | None = None,
        touch: bool = False,
    ) -> MemoryRecord | None: ...

    def get_by_id(self, owner_id: str, record_id: str, *, touch: bool = False) -> MemoryRecord | None: ...

    def list_records(
        self, owner_id: str, *, layer: MemoryLayer | None = None
    ) -> tuple[MemoryRecord, ...]: ...

    def put(
        self,
        record: MemoryRecord,
        *,
        conflict_policy: ConflictPolicy = ConflictPolicy.REJECT,
        expected_version: int | None = None,
    ) -> MemoryWriteResult: ...

    def delete(
        self,
        owner_id: str,
        key: str,
        *,
        layer: MemoryLayer = MemoryLayer.LONG_TERM,
        task_id: str | None = None,
        expected_version: int | None = None,
    ) -> bool: ...

    def delete_by_id(self, owner_id: str, record_id: str, *, expected_version: int | None = None) -> bool: ...

    def delete_owner(self, owner_id: str) -> tuple[MemoryRecord, ...]: ...

    def purge_expired(self, now: float, *, owner_id: str | None = None) -> tuple[MemoryRecord, ...]: ...

    def touch(self, owner_id: str, record_ids: Sequence[str]) -> None: ...

    def count(self, owner_id: str | None = None) -> int: ...

    def snapshot(self) -> dict: ...

    def restore(self, data: dict) -> bool: ...


def _layer(value: MemoryLayer | str | None) -> MemoryLayer | None:
    if value is None:
        return None
    try:
        return value if isinstance(value, MemoryLayer) else MemoryLayer(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"unknown memory layer: {value!r}") from exc


_TASK_SCOPED_LAYERS = frozenset({MemoryLayer.WORKING, MemoryLayer.EPISODIC})
_Identity = tuple[str, MemoryLayer, str | None, str]


def _same_content(left: MemoryRecord, right: MemoryRecord) -> bool:
    return " ".join(left.content.casefold().split()) == " ".join(right.content.casefold().split())


def _unique_events(*groups) -> tuple:
    """Deduplicate immutable event values without relying on mapping hashes."""
    seen: set[str] = set()
    result = []
    for event in (item for group in groups for item in group):
        key = json.dumps(event.to_dict(), sort_keys=True, separators=(",", ":"))
        if key not in seen:
            seen.add(key)
            result.append(event)
    return tuple(result)


def _merge_records(current: MemoryRecord, incoming: MemoryRecord) -> MemoryRecord:
    """Deterministically merge metadata while preserving both content/provenance."""
    contents: list[str] = []
    for text in (current.content, incoming.content):
        if text and all(" ".join(text.casefold().split()) != " ".join(item.casefold().split()) for item in contents):
            contents.append(text)
    content = "\n\n".join(contents)
    if len(content) > 100_000:
        raise ValidationError("merged memory content exceeds maximum length 100000")
    provenance = {
        "merge_policy": "merge",
        "prior": current.to_dict()["provenance"],
        "incoming": incoming.to_dict()["provenance"],
    }
    return replace(
        incoming,
        id=current.id,
        created_at=current.created_at,
        updated_at=max(current.updated_at, incoming.updated_at),
        content=content,
        tags=tuple(dict.fromkeys((*current.tags, *incoming.tags))),
        relationships=tuple(dict.fromkeys((*current.relationships, *incoming.relationships))),
        events=_unique_events(current.events, incoming.events)[-10_000:],
        provenance=provenance,
        task_id=incoming.task_id or current.task_id,
        outcome=incoming.outcome or current.outcome,
        procedure_version=max(
            (value for value in (current.procedure_version, incoming.procedure_version) if value is not None),
            default=None,
        ),
        importance=max(current.importance, incoming.importance),
        confidence=max(current.confidence, incoming.confidence),
        version=current.version + 1,
    )


def _legacy_id(owner_id: str, key: str) -> str:
    digest = hashlib.sha256(f"agent-core-memory-v1\0{owner_id}\0{key}".encode()).hexdigest()[:32]
    return f"legacy-{digest}"


def migrate_memory_snapshot(data: dict) -> tuple[list[MemoryRecord], bool]:
    """Parse v2 snapshots and upgrade v1/legacy key-value data in memory.

    Legacy entries become non-expiring ``long_term`` records with deterministic
    IDs and their original owner, key, and value. The returned flag reports
    whether an on-disk rewrite to v2 is appropriate.
    """
    if type(data) is not dict:
        raise ValidationError("memory snapshot must be a plain dict")
    raw_records: list[Mapping] = []
    migrated = False
    version = data.get("version")
    if type(version) is int and version == 2 and isinstance(data.get("records"), list):
        raw_records = data["records"]
    elif type(version) is int and version == 1 and isinstance(data.get("entries"), list):
        migrated = True
        for index, entry in enumerate(data["entries"]):
            if not isinstance(entry, Mapping) or set(entry) != {"agent_id", "key", "value"}:
                raise ValidationError(f"legacy memory entry {index} must contain agent_id, key, and value")
            owner_id, key, content = entry["agent_id"], entry["key"], entry["value"]
            validate_identifier(owner_id, field="agent_id")
            if not isinstance(key, str) or not isinstance(content, str):
                raise ValidationError("legacy memory key and value must be strings")
            raw_records.append(
                {
                    "id": _legacy_id(owner_id, key),
                    "owner_id": owner_id,
                    "key": key,
                    "content": content,
                    "layer": MemoryLayer.LONG_TERM.value,
                    "created_at": 0.0,
                    "updated_at": 0.0,
                    "expires_at": None,
                    "tags": [],
                    "relationships": [],
                    "events": [],
                    "provenance": {"source": "legacy_snapshot_v1", "migration": "v1_to_v2"},
                    "version": 1,
                }
            )
    elif "version" not in data and "entries" not in data:
        # Original nested snapshot: {agent_id: {key: value}}.
        migrated = True
        for owner_id, values in data.items():
            validate_identifier(owner_id, field="agent_id")
            if not isinstance(values, dict):
                raise ValidationError(f"snapshot[{owner_id!r}] must be a dict")
            for key, content in values.items():
                if not isinstance(key, str) or not isinstance(content, str):
                    raise ValidationError("legacy memory key and value must be strings")
                raw_records.append(
                    {
                        "id": _legacy_id(owner_id, key),
                        "owner_id": owner_id,
                        "key": key,
                        "content": content,
                        "layer": MemoryLayer.LONG_TERM.value,
                        "created_at": 0.0,
                        "updated_at": 0.0,
                        "expires_at": None,
                        "tags": [],
                        "relationships": [],
                        "events": [],
                        "provenance": {"source": "legacy_nested_snapshot", "migration": "v1_to_v2"},
                        "version": 1,
                    }
                )
    else:
        raise ValidationError("memory snapshot must have version=2 and records, version=1 and entries, or legacy namespaces")

    records: list[MemoryRecord] = []
    identities: set[_Identity] = set()
    ids: set[str] = set()
    for index, raw in enumerate(raw_records):
        if not isinstance(raw, Mapping):
            raise ValidationError(f"memory record {index} must be a mapping")
        record = MemoryRecord.from_dict(raw)
        task_scope = record.task_id if record.layer in _TASK_SCOPED_LAYERS else None
        identity = (record.owner_id, record.layer, task_scope, record.key)
        if identity in identities:
            raise ValidationError(
                f"duplicate memory record {record.owner_id!r}/{record.layer.value}/{record.key!r}"
            )
        if record.id in ids:
            raise ValidationError(f"duplicate memory id {record.id!r}")
        identities.add(identity)
        ids.add(record.id)
        records.append(record)
    return records, migrated


class InMemoryMemoryStorage:
    """Thread-safe owner-scoped storage with global LRU capacity semantics."""

    def __init__(self, max_entries: int = 10_000):
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ValidationError("max_entries must be a positive integer")
        self.max_entries = max_entries
        self._lock = threading.RLock()
        self._records: dict[_Identity, MemoryRecord] = {}
        self._order: OrderedDict[_Identity, None] = OrderedDict()

    @staticmethod
    def _identity(
        owner_id: str,
        key: str,
        layer: MemoryLayer | str,
        task_id: str | None = None,
    ) -> _Identity:
        validate_identifier(owner_id, field="owner_id")
        if not isinstance(key, str) or not key:
            raise ValidationError("memory key must be a non-empty string")
        validate_input(key, field="memory key", max_len=1024)
        selected_layer = _layer(layer) or MemoryLayer.LONG_TERM
        if selected_layer in _TASK_SCOPED_LAYERS:
            if task_id is None:
                raise ValidationError(f"{selected_layer.value} storage lookup requires task_id")
            validate_identifier(task_id, field="task_id")
            scope = task_id
        else:
            scope = None
        return owner_id, selected_layer, scope, key

    def get(
        self,
        owner_id: str,
        key: str,
        *,
        layer: MemoryLayer = MemoryLayer.LONG_TERM,
        task_id: str | None = None,
        touch: bool = False,
    ) -> MemoryRecord | None:
        identity = self._identity(owner_id, key, layer, task_id)
        with self._lock:
            record = self._records.get(identity)
            if record is not None and touch:
                self._order.move_to_end(identity)
            return record

    def get_by_id(self, owner_id: str, record_id: str, *, touch: bool = False) -> MemoryRecord | None:
        validate_identifier(owner_id, field="owner_id")
        validate_identifier(record_id, field="memory_id")
        with self._lock:
            for identity, record in self._records.items():
                if record.owner_id == owner_id and record.id == record_id:
                    if touch:
                        self._order.move_to_end(identity)
                    return record
        return None

    def list_records(
        self, owner_id: str, *, layer: MemoryLayer | None = None
    ) -> tuple[MemoryRecord, ...]:
        validate_identifier(owner_id, field="owner_id")
        selected_layer = _layer(layer)
        with self._lock:
            return tuple(
                self._records[identity]
                for identity in self._order
                if identity[0] == owner_id and (selected_layer is None or identity[1] is selected_layer)
            )

    def put(
        self,
        record: MemoryRecord,
        *,
        conflict_policy: ConflictPolicy = ConflictPolicy.REJECT,
        expected_version: int | None = None,
    ) -> MemoryWriteResult:
        if not isinstance(record, MemoryRecord):
            raise ValidationError("storage accepts MemoryRecord values")
        try:
            policy = conflict_policy if isinstance(conflict_policy, ConflictPolicy) else ConflictPolicy(conflict_policy)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"unknown memory conflict policy: {conflict_policy!r}") from exc
        if expected_version is not None and (
            isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0
        ):
            raise ValidationError("expected_version must be a non-negative integer or None")
        identity = self._identity(record.owner_id, record.key, record.layer, record.task_id)
        with self._lock:
            current = self._records.get(identity)
            if expected_version is not None:
                actual = current.version if current is not None else 0
                if actual != expected_version:
                    raise MemoryConflictError(
                        f"memory version conflict for {record.owner_id}/{record.layer.value}/{record.key} "
                        f"(expected {expected_version}, found {actual})"
                    )
            if current is not None:
                if (
                    record.layer is MemoryLayer.PROCEDURAL
                    and policy in (ConflictPolicy.REPLACE, ConflictPolicy.MERGE)
                    and record.procedure_version <= (current.procedure_version or 0)
                ):
                    raise MemoryConflictError("procedure_version must increase when a procedure is updated")
                if policy is ConflictPolicy.KEEP_EXISTING:
                    self._order.move_to_end(identity)
                    return MemoryWriteResult(current, created=False, updated=False)
                if policy is ConflictPolicy.REJECT:
                    if _same_content(current, record):
                        self._order.move_to_end(identity)
                        return MemoryWriteResult(current, created=False, updated=False, deduplicated=True)
                    raise MemoryConflictError(
                        f"memory key already exists: {record.owner_id}/{record.layer.value}/{record.key}"
                    )
                if policy is ConflictPolicy.MERGE:
                    written = _merge_records(current, record)
                else:
                    written = replace(
                        record,
                        id=current.id,
                        created_at=current.created_at,
                        updated_at=max(current.updated_at, record.updated_at),
                        version=current.version + 1,
                    )
                self._records[identity] = written
                self._order.move_to_end(identity)
                return MemoryWriteResult(written, created=False, updated=True)
            if expected_version not in (None, 0):
                raise MemoryConflictError("memory record was deleted before the expected version could be updated")
            written = replace(record, version=1)
            self._records[identity] = written
            self._order[identity] = None
            evicted: list[MemoryRecord] = []
            while len(self._order) > self.max_entries:
                oldest, _ = self._order.popitem(last=False)
                removed = self._records.pop(oldest)
                evicted.append(removed)
            return MemoryWriteResult(written, created=True, updated=False, evicted=tuple(evicted))

    def delete(
        self,
        owner_id: str,
        key: str,
        *,
        layer: MemoryLayer = MemoryLayer.LONG_TERM,
        task_id: str | None = None,
        expected_version: int | None = None,
    ) -> bool:
        identity = self._identity(owner_id, key, layer, task_id)
        with self._lock:
            record = self._records.get(identity)
            if record is None:
                return False
            if expected_version is not None and record.version != expected_version:
                raise MemoryConflictError(
                    f"memory version conflict for {owner_id}/{identity[1].value}/{key} "
                    f"(expected {expected_version}, found {record.version})"
                )
            self._records.pop(identity)
            self._order.pop(identity, None)
            return True

    def delete_by_id(self, owner_id: str, record_id: str, *, expected_version: int | None = None) -> bool:
        record = self.get_by_id(owner_id, record_id)
        if record is None:
            return False
        return self.delete(
            owner_id,
            record.key,
            layer=record.layer,
            task_id=record.task_id,
            expected_version=expected_version if expected_version is not None else record.version,
        )

    def delete_owner(self, owner_id: str) -> tuple[MemoryRecord, ...]:
        validate_identifier(owner_id, field="owner_id")
        with self._lock:
            identities = [identity for identity in self._order if identity[0] == owner_id]
            removed = tuple(self._records.pop(identity) for identity in identities)
            for identity in identities:
                self._order.pop(identity, None)
            return removed

    def purge_expired(self, now: float, *, owner_id: str | None = None) -> tuple[MemoryRecord, ...]:
        if isinstance(now, bool) or not isinstance(now, (int, float)) or now < 0:
            raise ValidationError("now must be a non-negative timestamp")
        if owner_id is not None:
            validate_identifier(owner_id, field="owner_id")
        with self._lock:
            identities = [
                identity
                for identity, record in self._records.items()
                if (owner_id is None or record.owner_id == owner_id)
                and record.expires_at is not None
                and record.expires_at <= now
            ]
            removed = tuple(self._records.pop(identity) for identity in identities)
            for identity in identities:
                self._order.pop(identity, None)
            return removed

    def touch(self, owner_id: str, record_ids: Sequence[str]) -> None:
        validate_identifier(owner_id, field="owner_id")
        wanted = set(record_ids)
        with self._lock:
            for identity in tuple(self._order):
                record = self._records[identity]
                if record.owner_id == owner_id and record.id in wanted:
                    self._order.move_to_end(identity)

    def count(self, owner_id: str | None = None) -> int:
        if owner_id is not None:
            validate_identifier(owner_id, field="owner_id")
        with self._lock:
            if owner_id is None:
                return len(self._records)
            return sum(record.owner_id == owner_id for record in self._records.values())

    def snapshot(self) -> dict:
        with self._lock:
            records = [self._records[identity].to_dict() for identity in self._order]
        return {"version": 2, "records": records}

    def restore(self, data: dict) -> bool:
        records, migrated = migrate_memory_snapshot(data)
        records = records[-self.max_entries :]
        new_records: dict[_Identity, MemoryRecord] = {}
        new_order: OrderedDict[_Identity, None] = OrderedDict()
        for record in records:
            task_scope = record.task_id if record.layer in _TASK_SCOPED_LAYERS else None
            identity = (record.owner_id, record.layer, task_scope, record.key)
            new_records[identity] = record
            new_order[identity] = None
        with self._lock:
            self._records = new_records
            self._order = new_order
        return migrated


class FileMemoryStorage:
    """Durable single-process adapter using atomic, mode-0600 JSON snapshots.

    It wraps an in-memory repository to keep the storage contract identical.
    Writes are serialized and rolled back in memory if the atomic file publish
    fails. The adapter is not a multi-process database; use a transactional
    backend when multiple processes share memory.
    """

    def __init__(self, path: str | Path, *, max_entries: int = 10_000):
        self._file = FileStore(str(path))
        self._delegate = InMemoryMemoryStorage(max_entries=max_entries)
        self._lock = threading.RLock()
        if self._file.exists():
            old_data = self._file.load()
            records, migrated = migrate_memory_snapshot(old_data)
            if len(records) > self._delegate.max_entries:
                raise ValidationError(
                    f"memory snapshot has {len(records)} records but capacity is "
                    f"{self._delegate.max_entries}; increase max_entries before opening it"
                )
            self._delegate.restore(old_data)
            if migrated:
                self._file.save(self._delegate.snapshot())

    @property
    def path(self) -> str:
        return self._file.path

    def _mutate(self, method: str, *args, **kwargs):
        with self._lock:
            before = self._delegate.snapshot()
            result = getattr(self._delegate, method)(*args, **kwargs)
            if (
                (method in ("purge_expired", "delete_owner") and not result)
                or (method in ("delete", "delete_by_id") and result is False)
                or (method == "touch" and len(args) > 1 and not args[1])
            ):
                return result
            try:
                self._file.save(self._delegate.snapshot())
            except Exception:
                self._delegate.restore(before)
                raise
            return result

    def get(
        self,
        owner_id: str,
        key: str,
        *,
        layer: MemoryLayer = MemoryLayer.LONG_TERM,
        task_id: str | None = None,
        touch: bool = False,
    ) -> MemoryRecord | None:
        if not touch:
            return self._delegate.get(owner_id, key, layer=layer, task_id=task_id, touch=False)
        with self._lock:
            before = self._delegate.snapshot()
            result = self._delegate.get(owner_id, key, layer=layer, task_id=task_id, touch=True)
            if result is not None:
                try:
                    self._file.save(self._delegate.snapshot())
                except Exception:
                    self._delegate.restore(before)
                    raise
            return result

    def get_by_id(self, owner_id: str, record_id: str, *, touch: bool = False) -> MemoryRecord | None:
        if not touch:
            return self._delegate.get_by_id(owner_id, record_id, touch=False)
        with self._lock:
            before = self._delegate.snapshot()
            result = self._delegate.get_by_id(owner_id, record_id, touch=True)
            if result is not None:
                try:
                    self._file.save(self._delegate.snapshot())
                except Exception:
                    self._delegate.restore(before)
                    raise
            return result

    def list_records(self, owner_id: str, *, layer: MemoryLayer | None = None) -> tuple[MemoryRecord, ...]:
        return self._delegate.list_records(owner_id, layer=layer)

    def put(self, record: MemoryRecord, *, conflict_policy: ConflictPolicy = ConflictPolicy.REJECT, expected_version: int | None = None) -> MemoryWriteResult:
        return self._mutate("put", record, conflict_policy=conflict_policy, expected_version=expected_version)

    def delete(
        self,
        owner_id: str,
        key: str,
        *,
        layer: MemoryLayer = MemoryLayer.LONG_TERM,
        task_id: str | None = None,
        expected_version: int | None = None,
    ) -> bool:
        return self._mutate(
            "delete", owner_id, key, layer=layer, task_id=task_id, expected_version=expected_version
        )

    def delete_by_id(self, owner_id: str, record_id: str, *, expected_version: int | None = None) -> bool:
        return self._mutate("delete_by_id", owner_id, record_id, expected_version=expected_version)

    def delete_owner(self, owner_id: str) -> tuple[MemoryRecord, ...]:
        return self._mutate("delete_owner", owner_id)

    def purge_expired(self, now: float, *, owner_id: str | None = None) -> tuple[MemoryRecord, ...]:
        return self._mutate("purge_expired", now, owner_id=owner_id)

    def touch(self, owner_id: str, record_ids: Sequence[str]) -> None:
        self._mutate("touch", owner_id, record_ids)

    def count(self, owner_id: str | None = None) -> int:
        return self._delegate.count(owner_id)

    def snapshot(self) -> dict:
        return self._delegate.snapshot()

    def restore(self, data: dict) -> bool:
        records, _ = migrate_memory_snapshot(data)
        if len(records) > self._delegate.max_entries:
            raise ValidationError(
                f"memory snapshot has {len(records)} records but capacity is "
                f"{self._delegate.max_entries}; increase max_entries before restoring it"
            )
        return self._mutate("restore", data)


__all__ = [
    "FileMemoryStorage",
    "InMemoryMemoryStorage",
    "MemoryStorage",
    "MemoryWriteResult",
    "migrate_memory_snapshot",
]
