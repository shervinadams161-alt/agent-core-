"""Backward-compatible memory facade over layered storage and retrieval."""

from __future__ import annotations

import hashlib
import math
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Callable

from agent_core.errors import MemoryConflictError, NotFoundError, ValidationError
from agent_core.memory_audit import MemoryAuditEvent, MemoryAuditLog, MemoryAuditSink
from agent_core.memory_consolidation import MemoryConsolidator, MemorySummarizer
from agent_core.memory_retrieval import EmbeddingProvider, HybridMemoryRetriever
from agent_core.memory_storage import InMemoryMemoryStorage, MemoryStorage, migrate_memory_snapshot
from agent_core.memory_types import (
    ConflictPolicy,
    MemoryContext,
    MemoryEvent,
    MemoryLayer,
    MemoryQuery,
    MemoryRecord,
    MemoryRelation,
    MemorySearchResult,
)
from agent_core.security import SecretRedactor, validate_identifier, validate_input


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    """Default TTLs by layer; ``None`` means retain until explicitly deleted."""

    working_ttl_seconds: float | None = 60 * 60
    episodic_ttl_seconds: float | None = 30 * 24 * 60 * 60
    semantic_ttl_seconds: float | None = None
    procedural_ttl_seconds: float | None = None
    long_term_ttl_seconds: float | None = None

    def __post_init__(self) -> None:
        for name in (
            "working_ttl_seconds",
            "episodic_ttl_seconds",
            "semantic_ttl_seconds",
            "procedural_ttl_seconds",
            "long_term_ttl_seconds",
        ):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or value <= 0
            ):
                raise ValidationError(f"{name} must be finite and positive, or None")

    def ttl_for(self, layer: MemoryLayer) -> float | None:
        return {
            MemoryLayer.WORKING: self.working_ttl_seconds,
            MemoryLayer.EPISODIC: self.episodic_ttl_seconds,
            MemoryLayer.SEMANTIC: self.semantic_ttl_seconds,
            MemoryLayer.PROCEDURAL: self.procedural_ttl_seconds,
            MemoryLayer.LONG_TERM: self.long_term_ttl_seconds,
        }[layer]


class MemoryManager:
    """Per-agent layered memory with legacy key/value API compatibility.

    Existing ``store/recall/recall_all/delete/clear/count/snapshot/restore``
    calls continue to work. Those key/value calls address the non-expiring
    ``long_term`` layer; new code should use typed ``remember_*`` methods and
    explicit retrieval queries.
    """

    def __init__(
        self,
        max_entries: int = 10_000,
        *,
        storage: MemoryStorage | None = None,
        retention_policy: RetentionPolicy | None = None,
        embedding_provider: EmbeddingProvider | None = None,
        audit: MemoryAuditSink | None = None,
        clock: Callable[[], float] | None = None,
    ):
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ValidationError("max_entries must be a positive integer")
        self._max = max_entries
        self.storage: MemoryStorage = storage or InMemoryMemoryStorage(max_entries=max_entries)
        self.retention_policy = retention_policy or RetentionPolicy()
        self._clock = clock or time.time
        self.audit = audit or MemoryAuditLog()
        self.retriever = HybridMemoryRetriever(
            self.storage,
            embedding_provider=embedding_provider,
            clock=self._clock,
            audit=self.audit,
        )
        self.consolidator = MemoryConsolidator(self)

    @staticmethod
    def _validate_agent_id(agent_id: str) -> str:
        return validate_identifier(agent_id, field="agent_id")

    @staticmethod
    def _layer(layer: MemoryLayer | str) -> MemoryLayer:
        try:
            return layer if isinstance(layer, MemoryLayer) else MemoryLayer(layer)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"unknown memory layer: {layer!r}") from exc

    def _now(self) -> float:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or value < 0:
            raise ValidationError("memory clock must return a finite non-negative timestamp")
        return float(value)

    def _audit(
        self,
        operation: str,
        owner_id: str | None,
        *,
        record_ids: Sequence[str] = (),
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.audit.record(
            MemoryAuditEvent(
                operation=operation,
                owner_id=owner_id,
                occurred_at=self._now(),
                record_ids=tuple(record_ids),
                details=dict(details or {}),
            )
        )

    @staticmethod
    def _key_hash(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]

    def _expiry(
        self,
        layer: MemoryLayer,
        now: float,
        *,
        ttl_seconds: float | None,
        expires_at: float | None,
    ) -> float | None:
        if ttl_seconds is not None and expires_at is not None:
            raise ValidationError("provide ttl_seconds or expires_at, not both")
        if expires_at is not None:
            if (
                isinstance(expires_at, bool)
                or not isinstance(expires_at, (int, float))
                or not math.isfinite(float(expires_at))
                or expires_at < now
            ):
                raise ValidationError("expires_at must be a finite timestamp at or after now")
            return float(expires_at)
        ttl = self.retention_policy.ttl_for(layer) if ttl_seconds is None else ttl_seconds
        if ttl is None:
            return None
        if (
            isinstance(ttl, bool)
            or not isinstance(ttl, (int, float))
            or not math.isfinite(float(ttl))
            or ttl < 0
        ):
            raise ValidationError("ttl_seconds must be finite and non-negative")
        if ttl == 0:
            return None
        return now + float(ttl)

    def _new_record(
        self,
        owner_id: str,
        key: str,
        content: str,
        *,
        layer: MemoryLayer,
        ttl_seconds: float | None = None,
        expires_at: float | None = None,
        tags: Sequence[str] = (),
        relationships: Sequence[MemoryRelation] = (),
        events: Sequence[MemoryEvent] = (),
        provenance: Mapping[str, Any] | None = None,
        task_id: str | None = None,
        outcome: str | None = None,
        procedure_version: int | None = None,
        importance: float = 0.5,
        confidence: float = 1.0,
        now: float | None = None,
    ) -> MemoryRecord:
        owner_id = self._validate_agent_id(owner_id)
        if not isinstance(key, str):
            raise ValidationError("key must be a string")
        key = SecretRedactor.redact(validate_input(key, field="key", max_len=1024))
        if not key:
            raise ValidationError("key must not be empty")
        if not isinstance(content, str):
            raise ValidationError("value must be a string")
        content = SecretRedactor.redact(validate_input(content, field="value", max_len=100_000))
        if isinstance(tags, (str, bytes)) or not isinstance(tags, Sequence):
            raise ValidationError("tags must be a sequence of strings")
        timestamp = self._now() if now is None else now
        expiry = self._expiry(layer, timestamp, ttl_seconds=ttl_seconds, expires_at=expires_at)
        return MemoryRecord(
            id=uuid.uuid4().hex,
            owner_id=owner_id,
            key=key,
            content=content,
            layer=layer,
            created_at=timestamp,
            updated_at=timestamp,
            expires_at=expiry,
            tags=tuple(tags),
            relationships=tuple(relationships),
            events=tuple(events),
            provenance=dict(provenance or {}),
            task_id=task_id,
            outcome=outcome,
            procedure_version=procedure_version,
            importance=importance,
            confidence=confidence,
        )

    @staticmethod
    def _relations(values: Sequence[MemoryRelation | Mapping[str, Any]]) -> tuple[MemoryRelation, ...]:
        relations: list[MemoryRelation] = []
        for value in values:
            if isinstance(value, MemoryRelation):
                relations.append(value)
            elif isinstance(value, Mapping):
                relations.append(MemoryRelation.from_dict(value))
            else:
                raise ValidationError("relationships must contain MemoryRelation values or mappings")
        return tuple(relations)

    @staticmethod
    def _events(values: Sequence[MemoryEvent | Mapping[str, Any] | str], now: float) -> tuple[MemoryEvent, ...]:
        if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
            raise ValidationError("event_sequence must be a sequence")
        events: list[MemoryEvent] = []
        for value in values:
            if isinstance(value, MemoryEvent):
                events.append(value)
            elif isinstance(value, Mapping):
                events.append(MemoryEvent.from_dict(value))
            elif isinstance(value, str):
                events.append(MemoryEvent(name=value, occurred_at=now))
            else:
                raise ValidationError("event_sequence must contain MemoryEvent values, mappings, or names")
        return tuple(events)

    def _write(
        self,
        record: MemoryRecord,
        *,
        conflict_policy: ConflictPolicy | str,
        expected_version: int | None,
    ) -> MemoryRecord:
        try:
            policy = conflict_policy if isinstance(conflict_policy, ConflictPolicy) else ConflictPolicy(conflict_policy)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"unknown memory conflict policy: {conflict_policy!r}") from exc
        try:
            result = self.storage.put(record, conflict_policy=policy, expected_version=expected_version)
        except MemoryConflictError:
            self._audit(
                "write_conflict",
                record.owner_id,
                details={"layer": record.layer.value, "key_hash": self._key_hash(record.key)},
            )
            raise
        except Exception as exc:
            self._audit(
                "write_failed",
                record.owner_id,
                details={"layer": record.layer.value, "error_type": type(exc).__name__},
            )
            raise
        operation = "deduplicated" if result.deduplicated else "created" if result.created else "updated" if result.updated else "kept_existing"
        self._audit(
            operation,
            record.owner_id,
            record_ids=(result.record.id,),
            details={"layer": result.record.layer.value, "version": result.record.version},
        )
        for evicted in result.evicted:
            self._audit(
                "capacity_eviction",
                evicted.owner_id,
                record_ids=(evicted.id,),
                details={"layer": evicted.layer.value},
            )
        return result.record

    def store(self, agent_id: str, key: str, value: str) -> None:
        """Compatibility key/value write to non-expiring long-term memory."""
        record = self._new_record(
            agent_id,
            key,
            value,
            layer=MemoryLayer.LONG_TERM,
            ttl_seconds=0,
        )
        self._write(record, conflict_policy=ConflictPolicy.REPLACE, expected_version=None)

    def remember(
        self,
        owner_id: str,
        key: str,
        content: str,
        *,
        layer: MemoryLayer | str = MemoryLayer.LONG_TERM,
        ttl_seconds: float | None = None,
        expires_at: float | None = None,
        tags: Sequence[str] = (),
        relationships: Sequence[MemoryRelation | Mapping[str, Any]] = (),
        events: Sequence[MemoryEvent | Mapping[str, Any] | str] = (),
        provenance: Mapping[str, Any] | None = None,
        task_id: str | None = None,
        outcome: str | None = None,
        procedure_version: int | None = None,
        importance: float = 0.5,
        confidence: float = 1.0,
        conflict_policy: ConflictPolicy | str = ConflictPolicy.REJECT,
        expected_version: int | None = None,
    ) -> MemoryRecord:
        """Create or explicitly update a typed memory record.

        By default, a conflicting key is rejected; callers must choose a
        conflict policy or provide the current version for compare-and-set.
        ``ttl_seconds=0`` explicitly disables expiration for that record.
        """
        owner_id = self._validate_agent_id(owner_id)
        selected_layer = self._layer(layer)
        if procedure_version is not None and (
            isinstance(procedure_version, bool)
            or not isinstance(procedure_version, int)
            or procedure_version < 1
        ):
            raise ValidationError("procedure_version must be a positive integer")
        now = self._now()
        record_key = SecretRedactor.redact(validate_input(key, field="key", max_len=1024))
        if not record_key:
            raise ValidationError("key must not be empty")
        record = self._new_record(
            owner_id,
            record_key,
            content,
            layer=selected_layer,
            ttl_seconds=ttl_seconds,
            expires_at=expires_at,
            tags=tags,
            relationships=self._relations(relationships),
            events=self._events(events, now),
            provenance=provenance,
            task_id=task_id,
            outcome=outcome,
            procedure_version=(procedure_version or 1)
            if selected_layer is MemoryLayer.PROCEDURAL
            else procedure_version,
            importance=importance,
            confidence=confidence,
            now=now,
        )
        # Expiration is enforced at the key boundary without scanning every
        # record on each insert. Bulk retention sweeps remain explicit.
        current = self.storage.get(
            owner_id, record.key, layer=selected_layer, task_id=record.task_id
        )
        if current is not None and current.expires_at is not None and current.expires_at <= now:
            self.delete(
                owner_id,
                current.key,
                layer=selected_layer,
                task_id=record.task_id,
                expected_version=current.version,
            )
            current = None
        if selected_layer is MemoryLayer.PROCEDURAL:
            if current is None:
                procedure_version = procedure_version or 1
            elif procedure_version is None:
                procedure_version = (current.procedure_version or 0) + 1
            elif procedure_version <= (current.procedure_version or 0):
                self._audit(
                    "write_conflict",
                    owner_id,
                    details={
                        "layer": selected_layer.value,
                        "key_hash": self._key_hash(record.key),
                    },
                )
                raise MemoryConflictError("procedure_version must increase when a procedure is updated")
            if record.procedure_version != procedure_version:
                record = replace(record, procedure_version=procedure_version)
        return self._write(record, conflict_policy=conflict_policy, expected_version=expected_version)

    def remember_working(
        self,
        owner_id: str,
        task_id: str,
        key: str,
        content: str,
        *,
        ttl_seconds: float | None = None,
        conflict_policy: ConflictPolicy | str = ConflictPolicy.REPLACE,
        expected_version: int | None = None,
        **kwargs,
    ) -> MemoryRecord:
        validate_identifier(task_id, field="task_id")
        return self.remember(
            owner_id,
            key,
            content,
            layer=MemoryLayer.WORKING,
            task_id=task_id,
            ttl_seconds=ttl_seconds,
            conflict_policy=conflict_policy,
            expected_version=expected_version,
            **kwargs,
        )

    def record_episode(
        self,
        owner_id: str,
        task_id: str,
        key: str,
        content: str,
        *,
        event_sequence: Sequence[MemoryEvent | Mapping[str, Any] | str] = (),
        outcome: str | None = None,
        ttl_seconds: float | None = None,
        conflict_policy: ConflictPolicy | str = ConflictPolicy.REJECT,
        **kwargs,
    ) -> MemoryRecord:
        validate_identifier(task_id, field="task_id")
        return self.remember(
            owner_id,
            key,
            content,
            layer=MemoryLayer.EPISODIC,
            task_id=task_id,
            events=event_sequence,
            outcome=outcome,
            ttl_seconds=ttl_seconds,
            conflict_policy=conflict_policy,
            **kwargs,
        )

    def remember_fact(
        self,
        owner_id: str,
        key: str,
        content: str,
        *,
        relationships: Sequence[MemoryRelation | Mapping[str, Any]] = (),
        conflict_policy: ConflictPolicy | str = ConflictPolicy.REJECT,
        **kwargs,
    ) -> MemoryRecord:
        return self.remember(
            owner_id,
            key,
            content,
            layer=MemoryLayer.SEMANTIC,
            relationships=relationships,
            conflict_policy=conflict_policy,
            **kwargs,
        )

    def remember_procedure(
        self,
        owner_id: str,
        key: str,
        instructions: str,
        *,
        procedure_version: int | None = None,
        conflict_policy: ConflictPolicy | str = ConflictPolicy.REJECT,
        **kwargs,
    ) -> MemoryRecord:
        owner_id = self._validate_agent_id(owner_id)
        return self.remember(
            owner_id,
            key,
            instructions,
            layer=MemoryLayer.PROCEDURAL,
            procedure_version=procedure_version,
            conflict_policy=conflict_policy,
            **kwargs,
        )

    def recall(self, agent_id: str, key: str) -> str | None:
        self._validate_agent_id(agent_id)
        validate_input(key, field="key", max_len=1024)
        now = self._now()
        record = self.storage.get(agent_id, key, layer=MemoryLayer.LONG_TERM, touch=False)
        if record is None:
            return None
        if record.expires_at is not None and record.expires_at <= now:
            self._audit("read_expired", agent_id, record_ids=(record.id,), details={"layer": record.layer.value})
            return None
        record = self.storage.get(agent_id, key, layer=MemoryLayer.LONG_TERM, touch=True)
        if record is None:
            return None
        self._audit("read", agent_id, record_ids=(record.id,), details={"layer": record.layer.value})
        return record.content

    def recall_all(self, agent_id: str) -> dict[str, str]:
        self._validate_agent_id(agent_id)
        now = self._now()
        result = {
            record.key: record.content
            for record in self.storage.list_records(agent_id, layer=MemoryLayer.LONG_TERM)
            if record.expires_at is None or record.expires_at > now
        }
        self._audit("read_all", agent_id, details={"result_count": len(result), "layer": MemoryLayer.LONG_TERM.value})
        return result

    def get_record(self, owner_id: str, record_id: str) -> MemoryRecord | None:
        owner_id = self._validate_agent_id(owner_id)
        validate_identifier(record_id, field="memory_id")
        record = self.storage.get_by_id(owner_id, record_id)
        if record is None:
            return None
        if record.expires_at is not None and record.expires_at <= self._now():
            return None
        self._audit("read_record", owner_id, record_ids=(record.id,), details={"layer": record.layer.value})
        return record

    def records(self, owner_id: str, *, layer: MemoryLayer | str | None = None) -> tuple[MemoryRecord, ...]:
        owner_id = self._validate_agent_id(owner_id)
        selected_layer = None if layer is None else self._layer(layer)
        now = self._now()
        return tuple(
            record
            for record in self.storage.list_records(owner_id, layer=selected_layer)
            if record.expires_at is None or record.expires_at > now
        )

    def retrieve(self, query: MemoryQuery) -> list[MemorySearchResult]:
        return self.retriever.retrieve(query)

    def search(self, owner_id: str, text: str, **filters) -> list[MemorySearchResult]:
        query = MemoryQuery(owner_id=owner_id, text=text, **filters)
        return self.retrieve(query)

    def build_context(self, query: MemoryQuery, *, max_chars: int = 8000) -> MemoryContext:
        return self.retriever.build_context(query, max_chars=max_chars)

    def promote(
        self,
        owner_id: str,
        record_id: str,
        to_layer: MemoryLayer | str,
        *,
        key: str | None = None,
        task_id: str | None = None,
        conflict_policy: ConflictPolicy | str = ConflictPolicy.REJECT,
        expected_version: int | None = None,
        move: bool = False,
    ) -> MemoryRecord:
        owner_id = self._validate_agent_id(owner_id)
        destination = self._layer(to_layer)
        source = self.get_record(owner_id, record_id)
        if source is None:
            raise NotFoundError(f"memory record not found for owner: {record_id}")
        if source.layer is destination:
            raise ValidationError("promotion target must differ from source layer")
        now = self._now()
        provenance = dict(source.provenance)
        raw_chain = provenance.get("promotion_chain", ())
        chain = list(raw_chain) if isinstance(raw_chain, (list, tuple)) else []
        chain.append(source.layer.value)
        provenance.update(
            {
                "source": "memory_promotion",
                "promoted_from": source.id,
                "promotion_chain": chain[-50:],
                "promoted_at": now,
            }
        )
        promoted = self.remember(
            owner_id,
            source.key if key is None else key,
            source.content,
            layer=destination,
            tags=source.tags,
            relationships=source.relationships,
            events=source.events,
            provenance=provenance,
            task_id=source.task_id if task_id is None else task_id,
            outcome=source.outcome,
            procedure_version=None,
            importance=source.importance,
            confidence=source.confidence,
            conflict_policy=conflict_policy,
            expected_version=expected_version,
        )
        if move:
            self.delete_by_id(owner_id, source.id, expected_version=source.version)
        self._audit(
            "promote",
            owner_id,
            record_ids=(source.id, promoted.id),
            details={"from_layer": source.layer.value, "to_layer": destination.value, "moved": move},
        )
        return promoted

    def summarize(
        self,
        owner_id: str,
        record_ids: Sequence[str],
        *,
        key: str,
        summarizer: MemorySummarizer,
        target_layer: MemoryLayer | str = MemoryLayer.LONG_TERM,
        task_id: str | None = None,
        max_chars: int = 2000,
        conflict_policy: ConflictPolicy | str = ConflictPolicy.REJECT,
    ) -> MemoryRecord:
        record = self.consolidator.summarize(
            owner_id,
            record_ids,
            key=key,
            summarizer=summarizer,
            target_layer=self._layer(target_layer),
            task_id=task_id,
            max_chars=max_chars,
            conflict_policy=conflict_policy,
        )
        self._audit(
            "summarize",
            owner_id,
            record_ids=(*record_ids, record.id),
            details={"source_count": len(record_ids), "target_layer": record.layer.value},
        )
        return record

    def delete(
        self,
        agent_id: str,
        key: str,
        *,
        layer: MemoryLayer | str = MemoryLayer.LONG_TERM,
        task_id: str | None = None,
        expected_version: int | None = None,
    ) -> bool:
        agent_id = self._validate_agent_id(agent_id)
        validate_input(key, field="key", max_len=1024)
        selected_layer = self._layer(layer)
        current = self.storage.get(agent_id, key, layer=selected_layer, task_id=task_id)
        deleted = self.storage.delete(
            agent_id,
            key,
            layer=selected_layer,
            task_id=task_id,
            expected_version=expected_version if expected_version is not None else (current.version if current else None),
        )
        if deleted:
            self._audit(
                "delete",
                agent_id,
                record_ids=(current.id,) if current else (),
                details={"layer": selected_layer.value, "key_hash": self._key_hash(key)},
            )
        return deleted

    def delete_by_id(self, owner_id: str, record_id: str, *, expected_version: int | None = None) -> bool:
        owner_id = self._validate_agent_id(owner_id)
        validate_identifier(record_id, field="memory_id")
        record = self.storage.get_by_id(owner_id, record_id)
        deleted = self.storage.delete_by_id(owner_id, record_id, expected_version=expected_version)
        if deleted:
            self._audit(
                "delete",
                owner_id,
                record_ids=(record_id,),
                details={"layer": record.layer.value if record else "unknown"},
            )
        return deleted

    def clear(self, agent_id: str) -> int:
        agent_id = self._validate_agent_id(agent_id)
        removed = self.storage.delete_owner(agent_id)
        if removed:
            self._audit(
                "clear",
                agent_id,
                record_ids=tuple(record.id for record in removed),
                details={"count": len(removed)},
            )
        return len(removed)

    def purge_expired(self, owner_id: str | None = None) -> int:
        if owner_id is not None:
            owner_id = self._validate_agent_id(owner_id)
        expired = self.storage.purge_expired(self._now(), owner_id=owner_id)
        if expired:
            grouped: dict[str, list[str]] = {}
            for record in expired:
                grouped.setdefault(record.owner_id, []).append(record.id)
            for owner, ids in grouped.items():
                self._audit("expire", owner, record_ids=ids, details={"count": len(ids)})
        return len(expired)

    def count(self, agent_id: str | None = None) -> int:
        if agent_id is not None:
            self._validate_agent_id(agent_id)
        return self.storage.count(agent_id)

    def snapshot(self) -> dict:
        return self.storage.snapshot()

    def restore(self, data: dict) -> None:
        incoming, _ = migrate_memory_snapshot(data)
        migrated = self.storage.restore(data)
        retained = self.storage.count()
        self._audit(
            "restore",
            None,
            details={
                "record_count": retained,
                "records_dropped_by_capacity": max(0, len(incoming) - retained),
                "migrated": migrated,
                "snapshot_version": 2,
            },
        )

    def audit_events(self, owner_id: str | None = None) -> tuple[MemoryAuditEvent, ...]:
        if owner_id is not None:
            self._validate_agent_id(owner_id)
        events = getattr(self.audit, "events", None)
        if not callable(events):
            raise ValidationError("configured audit sink does not expose event history")
        return events(owner_id)


__all__ = ["MemoryManager", "RetentionPolicy"]
