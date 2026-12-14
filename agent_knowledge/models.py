"""Shared scoped knowledge types and pluggable interfaces."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence

from agent_memory import EmbeddingProvider


@dataclass(frozen=True)
class Scope:
    owner: str
    project: str

    def __post_init__(self):
        if not isinstance(self.owner, str) or not self.owner.strip() or not isinstance(self.project, str) or not self.project.strip():
            raise ValueError('owner and project are required')
        if len(self.owner) > 200 or len(self.project) > 200: raise ValueError('scope too long')


@dataclass(frozen=True)
class ParsedDocument:
    text: str
    metadata: Mapping[str, Any] = field(default_factory=dict)


class Parser(Protocol):
    def parse(self, data: bytes) -> ParsedDocument: ...


class Chunker(Protocol):
    def split(self, text: str) -> Sequence[tuple[int, int]]:
        """Return ordered offsets into parsed text; coverage and limits are validated."""
        ...


@dataclass(frozen=True)
class Document:
    document_id: str
    version: int
    source_id: str
    source_uri: str
    format: str
    raw_sha256: str
    content_sha256: str
    metadata: Mapping[str, Any]
    extracted_metadata: Mapping[str, Any]
    created_at: str


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    document: Document
    ordinal: int
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class SearchQuery:
    text: str
    mode: str = 'hybrid'  # lexical, semantic, hybrid
    metadata: Mapping[str, Any] = field(default_factory=dict)
    source_id: str | None = None
    document_ids: tuple[str, ...] = ()
    versions: str = 'latest'  # latest or all
    version: int | None = None
    limit: int = 10


@dataclass(frozen=True)
class SearchHit:
    chunk: Chunk
    score: float
    lexical_score: float
    semantic_score: float
    method: str


class KnowledgeIndex(Protocol):
    def ingest(self, scope: Scope, source_id: str, data: bytes, format: str, **kwargs: Any) -> Document: ...
    def get_document(self, scope: Scope, document_id: str, version: int | None = None) -> Document | None: ...
    def get_chunk(self, scope: Scope, chunk_id: str) -> Chunk | None: ...
    def candidates(self, scope: Scope, query: SearchQuery) -> list[Chunk]: ...


class KnowledgeRetriever(Protocol):
    def search(self, scope: Scope, query: SearchQuery) -> list[SearchHit]: ...
