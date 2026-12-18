"""Typed contracts for scoped document ingestion, retrieval and research."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from ._json import dump_json, json_bytes

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$")


def _name(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not _NAME_RE.fullmatch(value):
        raise ValueError(f"{field_name} must be a bounded identifier")
    return value


@dataclass(frozen=True, slots=True)
class KnowledgeScope:
    """An owner/project namespace.  The API derives ``owner`` from the agent path."""

    owner: str
    project: str = "default"

    def __post_init__(self) -> None:
        _name(self.owner, "owner")
        _name(self.project, "project")


# A short alias is useful to embedders migrating the prototype API.
Scope = KnowledgeScope


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    text: str
    metadata: Mapping[str, Any] = field(default_factory=dict)


class Parser(Protocol):
    def parse(self, data: bytes) -> ParsedDocument: ...


class Chunker(Protocol):
    def split(self, text: str) -> Sequence[tuple[int, int]]:
        """Return ordered offsets into parsed text with complete coverage."""
        ...


@dataclass(frozen=True, slots=True)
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "version": self.version,
            "source_id": self.source_id,
            "source_uri": self.source_uri,
            "format": self.format,
            "raw_sha256": self.raw_sha256,
            "content_sha256": self.content_sha256,
            "metadata": dict(self.metadata),
            "extracted_metadata": dict(self.extracted_metadata),
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class Chunk:
    chunk_id: str
    document: Document
    ordinal: int
    start: int
    end: int
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "document": self.document.to_dict(),
            "ordinal": self.ordinal,
            "start": self.start,
            "end": self.end,
            "text": self.text,
        }


@dataclass(frozen=True, slots=True)
class SearchQuery:
    text: str
    mode: str = "hybrid"  # lexical | semantic | hybrid
    metadata: Mapping[str, Any] = field(default_factory=dict)
    source_id: str | None = None
    document_ids: tuple[str, ...] = ()
    versions: str = "latest"  # latest | all
    version: int | None = None
    limit: int = 10
    candidate_limit: int = 1000

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip() or len(self.text) > 10_000:
            raise ValueError("query text must be non-empty and at most 10000 characters")
        if self.mode not in {"lexical", "semantic", "hybrid"}:
            raise ValueError("mode must be lexical, semantic or hybrid")
        if self.versions not in {"latest", "all"}:
            raise ValueError("versions must be latest or all")
        if self.version is not None and (
            isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1
        ):
            raise ValueError("version must be a positive integer")
        for value, name, maximum in (
            (self.limit, "limit", 1000),
            (self.candidate_limit, "candidate_limit", 10_000),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
                raise ValueError(f"{name} must be an integer in 1..{maximum}")
        if not isinstance(self.metadata, Mapping):
            raise ValueError("metadata filters must be an object")
        if len(self.metadata) > 50 or not all(isinstance(k, str) for k in self.metadata):
            raise ValueError("metadata filters must contain at most 50 string keys")
        # Validate values now, before any database query or embedding call.
        json_bytes(dict(self.metadata))
        if self.source_id is not None and not isinstance(self.source_id, str):
            raise ValueError("source_id filter must be a string")
        if (
            not isinstance(self.document_ids, tuple)
            or len(self.document_ids) > 100
            or not all(isinstance(item, str) and item for item in self.document_ids)
        ):
            raise ValueError("document_ids must be a tuple of at most 100 identifiers")


@dataclass(frozen=True, slots=True)
class SearchHit:
    chunk: Chunk
    score: float
    lexical_score: float
    semantic_score: float
    method: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk": self.chunk.to_dict(),
            "score": self.score,
            "lexical_score": self.lexical_score,
            "semantic_score": self.semantic_score,
            "method": self.method,
        }


class KnowledgeIndex(Protocol):
    def ingest(
        self,
        scope: KnowledgeScope,
        source_id: str,
        data: bytes,
        format: str,
        *,
        source_uri: str = "",
        metadata: Mapping[str, Any] | None = None,
        chunker: Chunker | None = None,
    ) -> Document: ...

    def get_document(
        self, scope: KnowledgeScope, document_id: str, version: int | None = None
    ) -> Document | None: ...

    def get_chunk(self, scope: KnowledgeScope, chunk_id: str) -> Chunk | None: ...

    def candidates(self, scope: KnowledgeScope, query: SearchQuery) -> list[Chunk]: ...


class KnowledgeRetriever(Protocol):
    def search(self, scope: KnowledgeScope, query: SearchQuery) -> list[SearchHit]: ...


def metadata_json(value: Mapping[str, Any]) -> str:
    """Canonical metadata representation used by exact-match SQL filters."""
    return dump_json(dict(value))
