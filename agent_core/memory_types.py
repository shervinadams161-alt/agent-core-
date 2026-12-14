"""Typed records and query contracts for layered Agent Core memory.

The memory model is intentionally provider- and storage-neutral. Records are
owned by exactly one agent, immutable once returned, and serialized through an
explicit versioned representation rather than exposing internal objects.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from agent_core.errors import ValidationError
from agent_core.security import SecretRedactor, validate_identifier, validate_input


class MemoryLayer(StrEnum):
    """The lifecycle and retrieval role of a memory record."""

    WORKING = "working"
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PROCEDURAL = "procedural"
    LONG_TERM = "long_term"


class ConflictPolicy(StrEnum):
    """Explicit policy for writing a value to an occupied owner/layer/key."""

    REJECT = "reject"
    REPLACE = "replace"
    KEEP_EXISTING = "keep_existing"
    MERGE = "merge"


_SENSITIVE_METADATA_KEY = re.compile(
    r"(?i)(?:api[_-]?key|secret|password|passwd|token|authorization|credential|private[_-]?key)"
)
_MAX_METADATA_DEPTH = 16
_MAX_METADATA_ITEMS = 512
_MAX_METADATA_STRING = 16_384


def _finite_timestamp(value: object, field_name: str) -> float:
    try:
        result = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValidationError(f"{field_name} must be a finite timestamp") from exc
    if isinstance(value, bool) or not math.isfinite(result) or result < 0:
        raise ValidationError(f"{field_name} must be a finite non-negative timestamp")
    return result


def _sanitize_json(value: Any, *, depth: int = 0) -> Any:
    """Copy JSON-like metadata, redacting credential fields and values."""
    if depth > _MAX_METADATA_DEPTH:
        raise ValidationError("memory metadata exceeds maximum nesting depth")
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValidationError("memory metadata numbers must be finite")
        return value
    if isinstance(value, str):
        validate_input(value, field="memory metadata", max_len=_MAX_METADATA_STRING)
        return SecretRedactor.redact(value)
    if isinstance(value, Mapping):
        if len(value) > _MAX_METADATA_ITEMS:
            raise ValidationError("memory metadata object exceeds item limit")
        copied: dict[str, Any] = {}
        for raw_key, item in value.items():
            if not isinstance(raw_key, str):
                raise ValidationError("memory metadata keys must be strings")
            key = validate_input(raw_key, field="memory metadata key", max_len=256)
            if _SENSITIVE_METADATA_KEY.search(key):
                copied[key] = SecretRedactor.REPLACEMENT
            else:
                copied[key] = _sanitize_json(item, depth=depth + 1)
        return copied
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        if len(value) > _MAX_METADATA_ITEMS:
            raise ValidationError("memory metadata list exceeds item limit")
        return [_sanitize_json(item, depth=depth + 1) for item in value]
    raise ValidationError(f"unsupported memory metadata type: {type(value).__name__}")


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _string_tuple(values: Sequence[str], *, field_name: str, max_items: int = 100) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValidationError(f"{field_name} must be a sequence of strings")
    if len(values) > max_items:
        raise ValidationError(f"{field_name} exceeds maximum item count {max_items}")
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise ValidationError(f"{field_name} entries must be strings")
        item = SecretRedactor.redact(validate_input(value, field=field_name, max_len=1024))
        if not item:
            raise ValidationError(f"{field_name} entries must not be empty")
        if item not in seen:
            seen.add(item)
            cleaned.append(item)
    return tuple(cleaned)


@dataclass(frozen=True, slots=True)
class MemoryRelation:
    """A directed semantic relation, such as ``(Warsaw, located_in, Poland)``."""

    subject: str
    predicate: str
    object: str

    def __post_init__(self) -> None:
        for name in ("subject", "predicate", "object"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise ValidationError(f"relationship {name} must be a string")
            cleaned = SecretRedactor.redact(validate_input(value, field=f"relationship {name}", max_len=2048))
            if not cleaned.strip():
                raise ValidationError(f"relationship {name} must not be empty")
            object.__setattr__(self, name, cleaned)

    def to_dict(self) -> dict[str, str]:
        return {"subject": self.subject, "predicate": self.predicate, "object": self.object}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> MemoryRelation:
        if set(value) != {"subject", "predicate", "object"}:
            raise ValidationError("relationship must contain subject, predicate, and object")
        return cls(value["subject"], value["predicate"], value["object"])


@dataclass(frozen=True, slots=True)
class MemoryEvent:
    """Timestamped event within an episodic memory sequence."""

    name: str
    occurred_at: float
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str):
            raise ValidationError("memory event name must be a string")
        name = SecretRedactor.redact(validate_input(self.name, field="memory event name", max_len=256))
        if not name.strip():
            raise ValidationError("memory event name must not be empty")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "occurred_at", _finite_timestamp(self.occurred_at, "memory event timestamp"))
        if not isinstance(self.details, Mapping):
            raise ValidationError("memory event details must be a mapping")
        object.__setattr__(self, "details", _freeze(_sanitize_json(self.details)))

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "occurred_at": self.occurred_at, "details": _thaw(self.details)}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> MemoryEvent:
        return cls(
            name=value.get("name", ""),
            occurred_at=value.get("occurred_at", time.time()),
            details=value.get("details", {}),
        )


@dataclass(frozen=True, slots=True)
class MemoryRecord:
    """Immutable, versioned record with explicit owner, layer, and provenance."""

    id: str
    owner_id: str
    key: str
    content: str
    layer: MemoryLayer = MemoryLayer.LONG_TERM
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    expires_at: float | None = None
    tags: tuple[str, ...] = ()
    relationships: tuple[MemoryRelation, ...] = ()
    events: tuple[MemoryEvent, ...] = ()
    provenance: Mapping[str, Any] = field(default_factory=dict)
    task_id: str | None = None
    outcome: str | None = None
    procedure_version: int | None = None
    importance: float = 0.5
    confidence: float = 1.0
    version: int = 1

    def __post_init__(self) -> None:
        validate_identifier(self.id, field="memory_id")
        validate_identifier(self.owner_id, field="owner_id")
        if not isinstance(self.key, str):
            raise ValidationError("memory key must be a string")
        key = SecretRedactor.redact(validate_input(self.key, field="memory key", max_len=1024))
        if not key:
            raise ValidationError("memory key must not be empty")
        object.__setattr__(self, "key", key)
        if not isinstance(self.content, str):
            raise ValidationError("memory content must be a string")
        content = SecretRedactor.redact(validate_input(self.content, field="memory content", max_len=100_000))
        object.__setattr__(self, "content", content)
        try:
            layer = self.layer if isinstance(self.layer, MemoryLayer) else MemoryLayer(self.layer)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"unknown memory layer: {self.layer!r}") from exc
        object.__setattr__(self, "layer", layer)
        created_at = _finite_timestamp(self.created_at, "created_at")
        updated_at = _finite_timestamp(self.updated_at, "updated_at")
        if updated_at < created_at:
            raise ValidationError("updated_at must not precede created_at")
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "updated_at", updated_at)
        if self.expires_at is not None:
            object.__setattr__(self, "expires_at", _finite_timestamp(self.expires_at, "expires_at"))
        object.__setattr__(self, "tags", _string_tuple(self.tags, field_name="memory tags"))
        if len(self.relationships) > 1000 or any(not isinstance(item, MemoryRelation) for item in self.relationships):
            raise ValidationError("relationships must contain at most 1000 MemoryRelation values")
        if len(self.events) > 10_000 or any(not isinstance(item, MemoryEvent) for item in self.events):
            raise ValidationError("events must contain at most 10000 MemoryEvent values")
        object.__setattr__(self, "relationships", tuple(self.relationships))
        object.__setattr__(self, "events", tuple(self.events))
        if not isinstance(self.provenance, Mapping):
            raise ValidationError("memory provenance must be a mapping")
        object.__setattr__(self, "provenance", _freeze(_sanitize_json(self.provenance)))
        if self.task_id is not None:
            validate_identifier(self.task_id, field="task_id")
        if layer in (MemoryLayer.WORKING, MemoryLayer.EPISODIC) and self.task_id is None:
            raise ValidationError(f"{layer.value} memory requires a task_id")
        if self.outcome is not None:
            if not isinstance(self.outcome, str):
                raise ValidationError("memory outcome must be a string")
            object.__setattr__(
                self,
                "outcome",
                SecretRedactor.redact(validate_input(self.outcome, field="memory outcome", max_len=16_384)),
            )
        if self.procedure_version is not None and (
            isinstance(self.procedure_version, bool)
            or not isinstance(self.procedure_version, int)
            or self.procedure_version < 1
        ):
            raise ValidationError("procedure_version must be a positive integer")
        if layer is MemoryLayer.PROCEDURAL and self.procedure_version is None:
            raise ValidationError("procedural memory requires a procedure_version")
        for name in ("importance", "confidence"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or not 0 <= float(value) <= 1
            ):
                raise ValidationError(f"{name} must be a finite number in [0, 1]")
            object.__setattr__(self, name, float(value))
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValidationError("memory version must be a positive integer")

    def to_dict(self) -> dict[str, Any]:
        """Return a detached, JSON-compatible representation."""
        return {
            "id": self.id,
            "owner_id": self.owner_id,
            "key": self.key,
            "content": self.content,
            "layer": self.layer.value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
            "tags": list(self.tags),
            "relationships": [item.to_dict() for item in self.relationships],
            "events": [item.to_dict() for item in self.events],
            "provenance": _thaw(self.provenance),
            "task_id": self.task_id,
            "outcome": self.outcome,
            "procedure_version": self.procedure_version,
            "importance": self.importance,
            "confidence": self.confidence,
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> MemoryRecord:
        if not isinstance(value, Mapping):
            raise ValidationError("memory record snapshot must be a mapping")
        allowed = {
            "id", "owner_id", "key", "content", "layer", "created_at", "updated_at", "expires_at",
            "tags", "relationships", "events", "provenance", "task_id", "outcome",
            "procedure_version", "importance", "confidence", "version",
        }
        unknown = set(value) - allowed
        if unknown:
            raise ValidationError(f"memory record contains unknown fields: {sorted(unknown)}")
        relationships = value.get("relationships", ())
        events = value.get("events", ())
        tags = value.get("tags", ())
        if not isinstance(tags, Sequence) or isinstance(tags, (str, bytes)):
            raise ValidationError("memory tags snapshot must be a list")
        if not isinstance(relationships, Sequence) or isinstance(relationships, (str, bytes)):
            raise ValidationError("memory relationships snapshot must be a list")
        if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
            raise ValidationError("memory events snapshot must be a list")
        return cls(
            id=value["id"],
            owner_id=value["owner_id"],
            key=value["key"],
            content=value["content"],
            layer=value.get("layer", MemoryLayer.LONG_TERM),
            created_at=value.get("created_at", time.time()),
            updated_at=value.get("updated_at", value.get("created_at", time.time())),
            expires_at=value.get("expires_at"),
            tags=tuple(tags),
            relationships=tuple(
                item if isinstance(item, MemoryRelation) else MemoryRelation.from_dict(item)
                for item in relationships
            ),
            events=tuple(
                item if isinstance(item, MemoryEvent) else MemoryEvent.from_dict(item)
                for item in events
            ),
            provenance=value.get("provenance", {}),
            task_id=value.get("task_id"),
            outcome=value.get("outcome"),
            procedure_version=value.get("procedure_version"),
            importance=value.get("importance", 0.5),
            confidence=value.get("confidence", 1.0),
            version=value.get("version", 1),
        )


@dataclass(frozen=True, slots=True)
class MemoryQuery:
    """Owner-scoped, filterable query for the hybrid retrieval engine."""

    owner_id: str
    text: str
    context: str = ""
    layers: tuple[MemoryLayer, ...] = ()
    tags: tuple[str, ...] = ()
    tags_mode: str = "all"
    task_id: str | None = None
    source: str | None = None
    key_prefix: str | None = None
    created_after: float | None = None
    created_before: float | None = None
    now: float | None = None
    half_life_seconds: float | None = 30 * 24 * 60 * 60
    limit: int = 10
    max_context_chars: int | None = None
    lexical_weight: float = 0.55
    semantic_weight: float = 0.25
    context_weight: float = 0.10
    recency_weight: float = 0.10
    deduplicate: bool = True

    def __post_init__(self) -> None:
        validate_identifier(self.owner_id, field="owner_id")
        for name in ("text", "context"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise ValidationError(f"memory query {name} must be a string")
            object.__setattr__(
                self,
                name,
                SecretRedactor.redact(validate_input(value, field=f"memory query {name}", max_len=16_384)),
            )
        if not self.text.strip() and not self.context.strip():
            raise ValidationError("memory query requires non-empty text or context")
        try:
            layers = tuple(layer if isinstance(layer, MemoryLayer) else MemoryLayer(layer) for layer in self.layers)
        except (TypeError, ValueError) as exc:
            raise ValidationError("memory query contains an unknown layer") from exc
        if len(set(layers)) != len(layers):
            raise ValidationError("memory query layers must be unique")
        object.__setattr__(self, "layers", layers)
        object.__setattr__(self, "tags", _string_tuple(self.tags, field_name="query tags"))
        if self.tags_mode not in ("all", "any"):
            raise ValidationError("tags_mode must be 'all' or 'any'")
        if self.task_id is not None:
            validate_identifier(self.task_id, field="task_id")
        for name in ("source", "key_prefix"):
            value = getattr(self, name)
            if value is not None:
                if not isinstance(value, str):
                    raise ValidationError(f"memory query {name} must be a string")
                object.__setattr__(self, name, SecretRedactor.redact(validate_input(value, field=name, max_len=1024)))
        for name in ("created_after", "created_before", "now"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _finite_timestamp(value, name))
        if self.created_after is not None and self.created_before is not None:
            if self.created_after > self.created_before:
                raise ValidationError("created_after must not be later than created_before")
        if self.half_life_seconds is not None:
            value = self.half_life_seconds
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or value <= 0
            ):
                raise ValidationError("half_life_seconds must be finite and positive, or None")
            object.__setattr__(self, "half_life_seconds", float(value))
        if isinstance(self.limit, bool) or not isinstance(self.limit, int) or not 1 <= self.limit <= 1000:
            raise ValidationError("memory query limit must be an integer in [1, 1000]")
        if self.max_context_chars is not None and (
            isinstance(self.max_context_chars, bool)
            or not isinstance(self.max_context_chars, int)
            or self.max_context_chars < 1
        ):
            raise ValidationError("max_context_chars must be a positive integer")
        total_weight = 0.0
        for name in ("lexical_weight", "semantic_weight", "context_weight", "recency_weight"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or value < 0
            ):
                raise ValidationError(f"{name} must be a finite non-negative number")
            object.__setattr__(self, name, float(value))
            total_weight += float(value)
        if total_weight <= 0:
            raise ValidationError("at least one memory query relevance weight must be positive")
        if not isinstance(self.deduplicate, bool):
            raise ValidationError("deduplicate must be a boolean")


@dataclass(frozen=True, slots=True)
class MemorySearchResult:
    """Ranked retrieval result with auditable score components."""

    record: MemoryRecord
    score: float
    lexical_score: float
    semantic_score: float | None
    context_score: float
    recency_score: float
    duplicate_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "record": self.record.to_dict(),
            "score": self.score,
            "lexical_score": self.lexical_score,
            "semantic_score": self.semantic_score,
            "context_score": self.context_score,
            "recency_score": self.recency_score,
            "duplicate_ids": list(self.duplicate_ids),
        }


@dataclass(frozen=True, slots=True)
class MemoryContext:
    """Bounded context assembled from ranked memories without altering records."""

    text: str
    records: tuple[MemoryRecord, ...]
    used_chars: int
    omitted_ids: tuple[str, ...] = ()


__all__ = [
    "ConflictPolicy",
    "MemoryContext",
    "MemoryEvent",
    "MemoryLayer",
    "MemoryQuery",
    "MemoryRecord",
    "MemoryRelation",
    "MemorySearchResult",
]
