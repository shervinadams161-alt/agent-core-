"""Memory management: records, conflict policies, retention and retrieval.

The service owns every rule that is not storage or scoring:

* validation and bounded sizes;
* the explicit conflict policy for keyed records (``supersede``,
  ``keep_existing``, ``merge``) and optimistic concurrency by ``version``;
* per-kind default lifetimes, lazy expiry and the per-agent retention cap;
* permission decisions (delegated to :mod:`agent_core.memory.permissions`) and
  an event for every write and every denial.

Events carry metadata only (ids, scope, kind, key, version) — never record
content or structured data.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from ..clock import Clock, SystemClock
from ..errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from ..ids import memory_id as new_memory_id
from ..models import MemoryRecord, MemoryScope, MemoryStatus, memory_key_namespace
from .permissions import MemoryAction, MemoryActor, can_read, check_memory_access
from .retrieval import ScoredMemory, ScoringWeights, rank_memories, retention_value
from .store import MemoryStore

MAX_CONTENT_LENGTH = 8_000
MAX_DATA_BYTES = 16_384
MAX_TAGS = 20
MAX_SOURCE_LENGTH = 64
MAX_RECORDS_PER_AGENT = 500
MAX_SEARCH_LIMIT = 100

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

CONFLICT_POLICIES: tuple[str, ...] = ("supersede", "keep_existing", "merge")

#: Default lifetime per kind (``None`` = keep until deleted).  Unknown kinds
#: have no default expiry.
KIND_DEFAULT_TTL_SECONDS: dict[str, int | None] = {
    "fact": None,
    "preference": None,
    "note": 90 * 86400,
    "summary": 30 * 86400,
    "episodic": 30 * 86400,
    "working": 86400,
}


@dataclass(frozen=True, slots=True)
class MemoryWriteResult:
    """Outcome of :meth:`MemoryService.remember`."""

    record: MemoryRecord
    created: bool
    superseded_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory": self.record.to_dict(),
            "created": self.created,
            "superseded_id": self.superseded_id,
        }


class MemoryService:
    def __init__(
        self,
        store: MemoryStore,
        *,
        events: EventBus,
        clock: Clock | None = None,
        max_records_per_agent: int = MAX_RECORDS_PER_AGENT,
        weights: ScoringWeights | None = None,
        shared_read_gate: Callable[[str, str], bool] | None = None,
    ) -> None:
        self._store = store
        # ``(memory_id, agent_id) -> allowed`` for SHARED records that belong to a
        # restricted group (e.g. a multi-agent namespace). Enforced here, at the
        # service boundary, on every read path, so callers cannot bypass it.
        self._shared_read_gate = shared_read_gate
        self._events = events
        self._clock = clock or SystemClock()
        self._max_records = max(1, int(max_records_per_agent))
        self._weights = weights or ScoringWeights()

    # -- validation ---------------------------------------------------------
    @staticmethod
    def _parse_scope(raw: Any) -> MemoryScope:
        if isinstance(raw, MemoryScope):
            return raw
        try:
            return MemoryScope(str(raw))
        except ValueError as exc:
            raise ValidationError(
                f"unknown memory scope: {raw!r}",
                details={"field": "scope", "allowed": [s.value for s in MemoryScope]},
            ) from exc

    @staticmethod
    def _validate_kind(raw: Any) -> str:
        if not isinstance(raw, str) or not _NAME_RE.match(raw):
            raise ValidationError(
                "kind must match ^[a-z0-9][a-z0-9_.-]{0,63}$", details={"field": "kind"}
            )
        return raw

    @staticmethod
    def _validate_key(raw: Any) -> str | None:
        if raw is None:
            return None
        if not isinstance(raw, str) or not _KEY_RE.match(raw):
            raise ValidationError(
                "key must match ^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", details={"field": "key"}
            )
        return raw

    @staticmethod
    def _validate_content(raw: Any) -> str:
        if not isinstance(raw, str) or not raw.strip():
            raise ValidationError("content is required", details={"field": "content"})
        if len(raw) > MAX_CONTENT_LENGTH:
            raise ValidationError(
                f"content too long (max {MAX_CONTENT_LENGTH} chars)", details={"field": "content"}
            )
        return raw

    @staticmethod
    def _validate_data(raw: Any) -> dict[str, Any]:
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            raise ValidationError("data must be an object", details={"field": "data"})
        try:
            encoded = json.dumps(raw)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "data must be JSON-serialisable", details={"field": "data"}
            ) from exc
        if len(encoded.encode()) > MAX_DATA_BYTES:
            raise ValidationError(
                f"data too large (max {MAX_DATA_BYTES} bytes)", details={"field": "data"}
            )
        return dict(raw)

    @staticmethod
    def _validate_tags(raw: Any) -> tuple[str, ...]:
        if raw is None:
            return ()
        if isinstance(raw, str) or not isinstance(raw, Sequence):
            raise ValidationError("tags must be an array of strings", details={"field": "tags"})
        tags: list[str] = []
        for tag in raw:
            if not isinstance(tag, str) or not _NAME_RE.match(tag):
                raise ValidationError(
                    "each tag must match ^[a-z0-9][a-z0-9_.-]{0,63}$", details={"field": "tags"}
                )
            if tag not in tags:
                tags.append(tag)
        if len(tags) > MAX_TAGS:
            raise ValidationError(f"at most {MAX_TAGS} tags", details={"field": "tags"})
        return tuple(tags)

    @staticmethod
    def _validate_unit(raw: Any, field: str) -> float:
        if isinstance(raw, bool) or not isinstance(raw, int | float):
            raise ValidationError(f"{field} must be a number", details={"field": field})
        value = float(raw)
        if not 0.0 <= value <= 1.0:
            raise ValidationError(f"{field} must be in [0, 1]", details={"field": field})
        return value

    @staticmethod
    def _validate_source(raw: Any) -> str:
        if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_SOURCE_LENGTH:
            raise ValidationError(
                f"source must be a non-empty string of at most {MAX_SOURCE_LENGTH} chars",
                details={"field": "source"},
            )
        return raw

    @staticmethod
    def _validate_ttl(raw: Any) -> int | None:
        if raw is None:
            return None
        if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= 365 * 86400:
            raise ValidationError(
                "ttl_seconds must be an integer between 1 and 31536000",
                details={"field": "ttl_seconds"},
            )
        return raw

    def _expiry(
        self,
        *,
        now: datetime,
        kind: str,
        expires_at: datetime | None,
        ttl_seconds: int | None,
        fallback: datetime | None = None,
    ) -> datetime | None:
        if expires_at is not None and ttl_seconds is not None:
            raise ValidationError(
                "expires_at and ttl_seconds are mutually exclusive",
                details={"fields": ["expires_at", "ttl_seconds"]},
            )
        if expires_at is not None:
            if not isinstance(expires_at, datetime):
                raise ValidationError(
                    "expires_at must be a timestamp", details={"field": "expires_at"}
                )
            moment = expires_at.replace(tzinfo=UTC) if expires_at.tzinfo is None else expires_at
            return moment.astimezone(UTC)
        if ttl_seconds is not None:
            return now + timedelta(seconds=ttl_seconds)
        if fallback is not None:
            return fallback
        default = KIND_DEFAULT_TTL_SECONDS.get(kind)
        return None if default is None else now + timedelta(seconds=default)

    # -- events -------------------------------------------------------------
    def _emit(
        self, event_type: str, record: MemoryRecord, payload: dict[str, Any], trace_id: str | None
    ) -> None:
        self._events.emit(
            Event(
                event_type=event_type,
                aggregate_type="memory",
                aggregate_id=record.id,
                payload={
                    "agent_id": record.agent_id,
                    "scope": record.scope.value,
                    "kind": record.kind,
                    "key": record.key,
                    "version": record.version,
                    **payload,
                },
                trace_id=trace_id,
                occurred_at=self._clock.now(),
            )
        )

    def _deny(
        self,
        record: MemoryRecord,
        actor: MemoryActor,
        action: MemoryAction,
        reason: str,
        trace_id: str | None,
    ) -> PermissionDeniedError:
        self._events.emit(
            Event(
                event_type=EventType.MEMORY_ACCESS_DENIED,
                aggregate_type="memory",
                aggregate_id=record.id,
                payload={
                    "action": action.value,
                    "reason": reason,
                    "actor_agent_id": actor.agent_id,
                    "owner_agent_id": record.agent_id,
                    "scope": record.scope.value,
                },
                trace_id=trace_id,
                occurred_at=self._clock.now(),
            )
        )
        return PermissionDeniedError(
            f"memory {action.value} denied: {reason}",
            details={
                "memory_id": record.id,
                "action": action.value,
                "reason": reason,
                "actor_agent_id": actor.agent_id,
                "scope": record.scope.value,
            },
        )

    def _authorize(
        self,
        record: MemoryRecord,
        actor: MemoryActor,
        action: MemoryAction,
        trace_id: str | None = None,
    ) -> None:
        try:
            check_memory_access(record, actor, action)
        except PermissionDeniedError as exc:
            reason = str(exc.details.get("reason", "denied"))
            raise self._deny(record, actor, action, reason, trace_id) from exc
        if action is MemoryAction.READ and not self._shared_group_allows(record, actor):
            raise self._deny(record, actor, action, "not_namespace_member", trace_id)

    def _shared_group_allows(self, record: MemoryRecord, actor: MemoryActor) -> bool:
        if self._shared_read_gate is None or record.scope is not MemoryScope.SHARED:
            return True
        if actor.is_operator:
            return True
        if not actor.agent_id:
            return False
        return self._shared_read_gate(record.id, actor.agent_id)

    # -- reads --------------------------------------------------------------
    def _load(self, memory_id: str, *, now: datetime) -> MemoryRecord:
        record = self._store.get(memory_id)
        if record is None:
            raise NotFoundError(f"memory not found: {memory_id}", details={"memory_id": memory_id})
        if (
            record.status is MemoryStatus.ACTIVE
            and record.expires_at is not None
            and record.expires_at <= now
        ):
            expired = replace(record, status=MemoryStatus.EXPIRED, updated_at=now)
            if self._store.update(
                expired, expected_version=record.version, expected_status=MemoryStatus.ACTIVE
            ):
                self._emit(EventType.MEMORY_EXPIRED, expired, {}, None)
            record = expired
        return record

    def get(
        self, memory_id: str, *, actor: MemoryActor, trace_id: str | None = None
    ) -> MemoryRecord:
        """Read one record (expired/superseded records stay readable as history)."""
        record = self._load(memory_id, now=self._clock.now())
        self._authorize(record, actor, MemoryAction.READ, trace_id)
        return record

    def search(
        self,
        *,
        actor: MemoryActor,
        query: str = "",
        owner_agent_id: str | None = None,
        session_id: str | None = None,
        scopes: Sequence[MemoryScope | str] | None = None,
        kinds: Sequence[str] | None = None,
        tags: Sequence[str] | None = None,
        limit: int = 10,
        offset: int = 0,
        include_superseded: bool = False,
    ) -> list[ScoredMemory]:
        """Rank the records ``actor`` may read; only permitted records are scored.

        A query with searchable terms returns only records matching at least
        one of them.  An empty query (or one made only of function words)
        lists the readable records by importance, confidence and recency.
        ``offset`` skips that many ranked records (paging).
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValidationError("limit must be a positive integer", details={"field": "limit"})
        self._validate_offset(offset)
        return self._search(
            actor=actor,
            query=query,
            owner_agent_id=owner_agent_id,
            session_id=session_id,
            scopes=scopes,
            kinds=kinds,
            tags=tags,
            limit=min(limit, MAX_SEARCH_LIMIT),
            offset=offset,
            include_superseded=include_superseded,
        )

    @staticmethod
    def _validate_offset(offset: int) -> None:
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValidationError(
                "offset must be a non-negative integer", details={"field": "offset"}
            )

    def search_page(
        self,
        *,
        actor: MemoryActor,
        query: str = "",
        owner_agent_id: str | None = None,
        session_id: str | None = None,
        scopes: Sequence[MemoryScope | str] | None = None,
        kinds: Sequence[str] | None = None,
        tags: Sequence[str] | None = None,
        limit: int = 10,
        offset: int = 0,
        include_superseded: bool = False,
    ) -> tuple[list[ScoredMemory], bool]:
        """One page of :meth:`search`; returns ``(records, has_more)``.

        The ranking is deterministic, so consecutive pages of unchanged data
        neither overlap nor skip.  One extra record is ranked to learn whether
        another page exists without a second pass over the store.
        """
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not (1 <= limit <= MAX_SEARCH_LIMIT)
        ):
            raise ValidationError(
                f"limit must be an integer between 1 and {MAX_SEARCH_LIMIT}",
                details={"field": "limit"},
            )
        self._validate_offset(offset)
        results = self._search(
            actor=actor,
            query=query,
            owner_agent_id=owner_agent_id,
            session_id=session_id,
            scopes=scopes,
            kinds=kinds,
            tags=tags,
            limit=limit + 1,
            offset=offset,
            include_superseded=include_superseded,
        )
        return results[:limit], len(results) > limit

    def _search(
        self,
        *,
        actor: MemoryActor,
        query: str,
        owner_agent_id: str | None,
        session_id: str | None,
        scopes: Sequence[MemoryScope | str] | None,
        kinds: Sequence[str] | None,
        tags: Sequence[str] | None,
        limit: int,
        offset: int,
        include_superseded: bool,
    ) -> list[ScoredMemory]:
        now = self._clock.now()
        self.expire_due(now=now)
        statuses: tuple[MemoryStatus, ...] = (
            (MemoryStatus.ACTIVE, MemoryStatus.SUPERSEDED)
            if include_superseded
            else (MemoryStatus.ACTIVE,)
        )
        wanted_scopes = {self._parse_scope(s) for s in scopes} if scopes else None
        wanted_kinds = set(kinds) if kinds else None
        wanted_tags = set(tags) if tags else None
        # An agent can only read its own records and shared ones, so the store
        # query is narrowed to those instead of scanning every agent's memory.
        # ``can_read`` below still decides each record.
        narrow_to = (
            owner_agent_id or actor.agent_id if not actor.is_operator and actor.agent_id else None
        )
        candidates: list[MemoryRecord] = []
        for record in self._store.list(
            agent_id=narrow_to, statuses=statuses, include_shared=narrow_to is not None
        ):
            if owner_agent_id is not None and (
                record.agent_id != owner_agent_id and record.scope is not MemoryScope.SHARED
            ):
                continue
            if not can_read(record, actor) or not self._shared_group_allows(record, actor):
                continue
            if session_id is not None and record.session_id != session_id:
                continue
            if wanted_scopes is not None and record.scope not in wanted_scopes:
                continue
            if wanted_kinds is not None and record.kind not in wanted_kinds:
                continue
            if wanted_tags is not None and not wanted_tags.issubset(record.tags):
                continue
            candidates.append(record)
        return rank_memories(
            candidates,
            query or "",
            now=now,
            limit=limit,
            offset=offset,
            weights=self._weights,
            require_match=True,
        )

    def count(self, agent_id: str) -> int:
        return self._store.count(agent_id=agent_id)

    # -- writes -------------------------------------------------------------
    def remember(
        self,
        *,
        agent_id: str,
        content: str,
        actor: MemoryActor,
        kind: str = "fact",
        scope: MemoryScope | str = MemoryScope.AGENT,
        session_id: str | None = None,
        key: str | None = None,
        data: dict[str, Any] | None = None,
        tags: Sequence[str] = (),
        importance: float = 0.5,
        confidence: float = 1.0,
        source: str = "api",
        expires_at: datetime | None = None,
        ttl_seconds: int | None = None,
        on_conflict: str = "supersede",
        trace_id: str | None = None,
    ) -> MemoryWriteResult:
        """Create a record, resolving a key collision with ``on_conflict``."""
        if not isinstance(agent_id, str) or not agent_id:
            raise ValidationError("agent_id is required", details={"field": "agent_id"})
        parsed_scope = self._parse_scope(scope)
        parsed_kind = self._validate_kind(kind)
        parsed_key = self._validate_key(key)
        parsed_content = self._validate_content(content)
        parsed_data = self._validate_data(data)
        parsed_tags = self._validate_tags(tags)
        parsed_importance = self._validate_unit(importance, "importance")
        parsed_confidence = self._validate_unit(confidence, "confidence")
        parsed_source = self._validate_source(source)
        parsed_ttl = self._validate_ttl(ttl_seconds)
        if on_conflict not in CONFLICT_POLICIES:
            raise ValidationError(
                f"on_conflict must be one of {list(CONFLICT_POLICIES)}",
                details={"field": "on_conflict", "allowed": list(CONFLICT_POLICIES)},
            )
        if parsed_scope is MemoryScope.SESSION and not session_id:
            raise ValidationError(
                "session-scoped memories require session_id", details={"field": "session_id"}
            )
        now = self._clock.now()
        expiry = self._expiry(
            now=now, kind=parsed_kind, expires_at=expires_at, ttl_seconds=parsed_ttl
        )
        if expiry is not None and expiry <= now:
            raise ValidationError(
                "expires_at must be in the future", details={"field": "expires_at"}
            )

        self._authorize_create(actor, agent_id, parsed_scope, session_id)

        with self._store.transaction():
            existing = (
                self._store.find_active_by_key(
                    agent_id=agent_id,
                    key_namespace=memory_key_namespace(parsed_scope, session_id),
                    key=parsed_key,
                )
                if parsed_key is not None
                else None
            )
            result = self._write(
                existing=existing,
                now=now,
                agent_id=agent_id,
                scope=parsed_scope,
                session_id=session_id,
                kind=parsed_kind,
                key=parsed_key,
                content=parsed_content,
                data=parsed_data,
                tags=parsed_tags,
                importance=parsed_importance,
                confidence=parsed_confidence,
                source=parsed_source,
                expires_at=expiry,
                on_conflict=on_conflict,
                trace_id=trace_id,
            )
        self._enforce_retention(agent_id, keep_id=result.record.id, now=now, trace_id=trace_id)
        return result

    def _authorize_create(
        self, actor: MemoryActor, agent_id: str, scope: MemoryScope, session_id: str | None
    ) -> None:
        if actor.is_operator:
            return
        reason: str | None = None
        if not actor.agent_id or actor.agent_id != agent_id:
            reason = "not_owner"
        elif scope is MemoryScope.SHARED:
            reason = "shared_requires_operator"
        elif (scope is MemoryScope.SESSION and actor.session_id != session_id) or (
            session_id is not None
            and actor.session_id is not None
            and session_id != actor.session_id
        ):
            reason = "session_mismatch"
        if reason is None:
            return
        self._events.emit(
            Event(
                event_type=EventType.MEMORY_ACCESS_DENIED,
                aggregate_type="agent",
                aggregate_id=agent_id,
                payload={
                    "action": MemoryAction.CREATE.value,
                    "reason": reason,
                    "actor_agent_id": actor.agent_id,
                    "scope": scope.value,
                },
                occurred_at=self._clock.now(),
            )
        )
        raise PermissionDeniedError(
            f"memory create denied: {reason}",
            details={
                "action": MemoryAction.CREATE.value,
                "reason": reason,
                "actor_agent_id": actor.agent_id,
                "scope": scope.value,
            },
        )

    def _write(
        self,
        *,
        existing: MemoryRecord | None,
        now: datetime,
        agent_id: str,
        scope: MemoryScope,
        session_id: str | None,
        kind: str,
        key: str | None,
        content: str,
        data: dict[str, Any],
        tags: tuple[str, ...],
        importance: float,
        confidence: float,
        source: str,
        expires_at: datetime | None,
        on_conflict: str,
        trace_id: str | None,
    ) -> MemoryWriteResult:
        if existing is not None and on_conflict == "keep_existing":
            return MemoryWriteResult(record=existing, created=False)
        if existing is not None and on_conflict == "merge":
            merged = replace(
                existing,
                content=content or existing.content,
                data={**existing.data, **data},
                tags=tuple(sorted(set(existing.tags) | set(tags))),
                importance=max(existing.importance, importance),
                confidence=max(existing.confidence, confidence),
                source=source,
                version=existing.version + 1,
                updated_at=now,
                expires_at=(
                    None
                    if existing.expires_at is None or expires_at is None
                    else max(existing.expires_at, expires_at)
                ),
            )
            if not self._store.update(
                merged, expected_version=existing.version, expected_status=MemoryStatus.ACTIVE
            ):
                raise ConflictError(
                    "memory changed concurrently", details={"memory_id": existing.id}
                )
            self._emit(
                EventType.MEMORY_UPDATED,
                merged,
                {"fields": ["content", "data", "tags", "importance", "confidence", "expires_at"]},
                trace_id,
            )
            return MemoryWriteResult(record=merged, created=False)

        superseded_id: str | None = None
        retired: MemoryRecord | None = None
        version = 1
        if existing is not None:  # supersede: retire the old row first so the
            # partial unique index lets the successor take the key.
            retired = replace(existing, status=MemoryStatus.SUPERSEDED, updated_at=now)
            if not self._store.update(
                retired, expected_version=existing.version, expected_status=MemoryStatus.ACTIVE
            ):
                raise ConflictError(
                    "memory changed concurrently", details={"memory_id": existing.id}
                )
            superseded_id = existing.id
            version = existing.version + 1

        record = MemoryRecord(
            id=new_memory_id(),
            agent_id=agent_id,
            session_id=session_id,
            scope=scope,
            kind=kind,
            key=key,
            content=content,
            data=data,
            tags=tags,
            importance=importance,
            confidence=confidence,
            source=source,
            status=MemoryStatus.ACTIVE,
            version=version,
            supersedes_id=superseded_id,
            created_at=now,
            updated_at=now,
            expires_at=expires_at,
        )
        self._store.add(record)
        if retired is not None:
            self._emit(EventType.MEMORY_SUPERSEDED, retired, {"superseded_by": record.id}, trace_id)
        self._emit(EventType.MEMORY_CREATED, record, {"source": source}, trace_id)
        return MemoryWriteResult(record=record, created=True, superseded_id=superseded_id)

    def update(
        self,
        memory_id: str,
        *,
        expected_version: int,
        actor: MemoryActor,
        content: str | None = None,
        data: dict[str, Any] | None = None,
        tags: Sequence[str] | None = None,
        importance: float | None = None,
        confidence: float | None = None,
        source: str | None = None,
        expires_at: datetime | None = None,
        ttl_seconds: int | None = None,
        trace_id: str | None = None,
    ) -> MemoryRecord:
        """Edit an active record; fails when its version is not ``expected_version``."""
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise ValidationError(
                "expected_version must be an integer", details={"field": "expected_version"}
            )
        now = self._clock.now()
        record = self._load(memory_id, now=now)
        self._authorize(record, actor, MemoryAction.WRITE, trace_id)
        if record.status is not MemoryStatus.ACTIVE:
            raise ConflictError(
                f"memory {memory_id} is {record.status.value} and cannot be edited",
                details={"memory_id": memory_id, "status": record.status.value},
            )
        changes: dict[str, Any] = {}
        if content is not None:
            changes["content"] = self._validate_content(content)
        if data is not None:
            changes["data"] = self._validate_data(data)
        if tags is not None:
            changes["tags"] = self._validate_tags(tags)
        if importance is not None:
            changes["importance"] = self._validate_unit(importance, "importance")
        if confidence is not None:
            changes["confidence"] = self._validate_unit(confidence, "confidence")
        if source is not None:
            changes["source"] = self._validate_source(source)
        if expires_at is not None or ttl_seconds is not None:
            expiry = self._expiry(
                now=now,
                kind=record.kind,
                expires_at=expires_at,
                ttl_seconds=self._validate_ttl(ttl_seconds),
                fallback=record.expires_at,
            )
            if expiry is not None and expiry <= now:
                raise ValidationError(
                    "expires_at must be in the future", details={"field": "expires_at"}
                )
            changes["expires_at"] = expiry
        if not changes:
            raise ValidationError(
                "no fields to update",
                details={
                    "fields": ["content", "data", "tags", "importance", "confidence", "source"]
                },
            )
        updated = replace(record, version=record.version + 1, updated_at=now, **changes)
        if not self._store.update(
            updated, expected_version=expected_version, expected_status=MemoryStatus.ACTIVE
        ):
            current = self._store.get(memory_id)
            raise ConflictError(
                f"memory {memory_id} was modified concurrently",
                details={
                    "memory_id": memory_id,
                    "expected_version": expected_version,
                    "current_version": current.version if current else None,
                },
            )
        self._emit(EventType.MEMORY_UPDATED, updated, {"fields": sorted(changes)}, trace_id)
        return updated

    def delete(self, memory_id: str, *, actor: MemoryActor, trace_id: str | None = None) -> None:
        record = self._load(memory_id, now=self._clock.now())
        self._authorize(record, actor, MemoryAction.DELETE, trace_id)
        if not self._store.delete(memory_id):
            raise NotFoundError(f"memory not found: {memory_id}", details={"memory_id": memory_id})
        self._emit(
            EventType.MEMORY_DELETED,
            record,
            {"actor_agent_id": actor.agent_id, "operator": actor.is_operator},
            trace_id,
        )

    # -- retention ----------------------------------------------------------
    def expire_due(self, *, now: datetime | None = None) -> int:
        """Expire overdue records; returns how many were expired."""
        moment = now or self._clock.now()
        expired = self._store.expire_due(now=moment)
        for record in expired:
            self._emit(EventType.MEMORY_EXPIRED, record, {}, None)
        return len(expired)

    def _enforce_retention(
        self, agent_id: str, *, keep_id: str, now: datetime, trace_id: str | None
    ) -> None:
        # The cap applies to the agent's own, non-shared records; shared
        # records are operator-managed and never evicted automatically.
        owned = [
            record
            for record in self._store.list(agent_id=agent_id)
            if record.scope is not MemoryScope.SHARED
        ]
        overflow = len(owned) - self._max_records
        if overflow <= 0:
            return
        evictable = [record for record in owned if record.id != keep_id]
        evictable.sort(
            key=lambda record: (
                retention_value(record, now=now, half_life_days=self._weights.half_life_days),
                record.updated_at,
                record.id,
            )
        )
        for record in evictable[:overflow]:
            if self._store.delete(record.id):
                self._emit(EventType.MEMORY_EVICTED, record, {"reason": "retention_cap"}, trace_id)


__all__ = [
    "CONFLICT_POLICIES",
    "KIND_DEFAULT_TTL_SECONDS",
    "MAX_CONTENT_LENGTH",
    "MAX_RECORDS_PER_AGENT",
    "MemoryService",
    "MemoryWriteResult",
]
