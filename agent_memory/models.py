"""Public types and extension interfaces for the memory system."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Protocol, Sequence


class Layer(str, Enum):
    WORKING = "working"
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PROCEDURAL = "procedural"
    LONG_TERM = "long_term"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def timestamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class Memory:
    id: str
    owner: str
    layer: Layer
    content: str
    metadata: Mapping[str, Any]
    provenance: Mapping[str, Any]
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None
    revision: int
    logical_key: str | None = None
    procedure_version: int | None = None


@dataclass(frozen=True)
class SearchResult:
    memory: Memory
    score: float
    lexical_score: float
    semantic_score: float
    retrieval_method: str


@dataclass(frozen=True)
class SearchQuery:
    text: str
    layers: tuple[Layer, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)
    context: str = ""
    as_of: datetime | None = None
    created_after: datetime | None = None
    created_before: datetime | None = None
    half_life_seconds: float | None = None
    limit: int = 10
    deduplicate: bool = True


class EmbeddingProvider(Protocol):
    def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        """Return one finite, equally sized vector per text, in input order."""
        ...


class Summarizer(Protocol):
    def summarize(self, memories: Sequence[Memory]) -> str: ...


class MemoryStore(Protocol):
    """Storage contract. Owner is mandatory on every operation."""
    def create(self, owner: str, layer: Layer, content: str, **kwargs: Any) -> Memory: ...
    def get(self, owner: str, memory_id: str, **kwargs: Any) -> Memory | None: ...
    def list(self, owner: str, **kwargs: Any) -> list[Memory]: ...
    def update(self, owner: str, memory_id: str, expected_revision: int, **kwargs: Any) -> Memory: ...
    def delete(self, owner: str, memory_id: str) -> bool: ...


class MemoryRetriever(Protocol):
    def search(self, owner: str, query: SearchQuery) -> list[SearchResult]: ...
