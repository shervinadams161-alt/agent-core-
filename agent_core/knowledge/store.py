"""Transactional scoped document and chunk indexing on Agent Core's database."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..clock import Clock, SystemClock, format_iso
from ..persistence.database import SqliteDatabase
from ..persistence.migrations import apply_migrations
from ._json import dump_json, json_bytes
from .chunking import FixedWindowChunker
from .models import Chunk, Chunker, Document, KnowledgeScope, SearchQuery
from .parsers import ParserRegistry

_DOCUMENT_COLUMNS = """d.id AS document_id, d.owner AS owner, d.project AS project,
    d.source_id AS source_id, v.version AS version, v.source_uri AS source_uri,
    v.format AS format, v.raw_sha256 AS raw_sha256, v.content_sha256 AS content_sha256,
    v.metadata AS metadata, v.extracted_metadata AS extracted_metadata,
    v.created_at AS created_at"""
_CHUNK_COLUMNS = (
    _DOCUMENT_COLUMNS
    + """, c.id AS chunk_id, c.ordinal AS ordinal,
    c.start_offset AS start_offset, c.end_offset AS end_offset, c.text AS text"""
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _document(row: sqlite3.Row) -> Document:
    return Document(
        document_id=row["document_id"],
        version=int(row["version"]),
        source_id=row["source_id"],
        source_uri=row["source_uri"],
        format=row["format"],
        raw_sha256=row["raw_sha256"],
        content_sha256=row["content_sha256"],
        metadata=json.loads(row["metadata"]),
        extracted_metadata=json.loads(row["extracted_metadata"]),
        created_at=row["created_at"],
    )


def _chunk(row: sqlite3.Row) -> Chunk:
    return Chunk(
        chunk_id=row["chunk_id"],
        document=_document(row),
        ordinal=int(row["ordinal"]),
        start=int(row["start_offset"]),
        end=int(row["end_offset"]),
        text=row["text"],
    )


def _scope(scope: KnowledgeScope) -> KnowledgeScope:
    if not isinstance(scope, KnowledgeScope):
        raise ValueError("a trusted KnowledgeScope is required")
    return scope


class SqliteKnowledgeIndex:
    """SQLite-backed document versions, chunks and exact metadata filters.

    ``db`` is normally the container's shared :class:`SqliteDatabase`.  A path
    is accepted for small embedders; in that case this object owns the database
    and :meth:`close` must be called.  All scope predicates are applied in SQL
    before a document, chunk, or research record is returned.
    """

    def __init__(
        self,
        db: SqliteDatabase | str | Path,
        *,
        parsers: ParserRegistry | None = None,
        chunker: Chunker | None = None,
        max_document_bytes: int = 2_000_000,
        clock: Clock | None = None,
    ) -> None:
        if (
            isinstance(max_document_bytes, bool)
            or not isinstance(max_document_bytes, int)
            or not 1 <= max_document_bytes <= 20_000_000
        ):
            raise ValueError("invalid document byte limit")
        self._owns_db = not isinstance(db, SqliteDatabase)
        self._db: SqliteDatabase = db if isinstance(db, SqliteDatabase) else SqliteDatabase(db)
        self.parsers = parsers or ParserRegistry()
        self.chunker = chunker or FixedWindowChunker()
        self.max_document_bytes = max_document_bytes
        self._clock = clock or SystemClock()
        apply_migrations(self._db)

    @property
    def database(self) -> SqliteDatabase:
        return self._db

    def now(self) -> str:
        return format_iso(self._clock.now())

    def close(self) -> None:
        if self._owns_db:
            self._db.close()

    def _document_by_id(
        self, conn: sqlite3.Connection, scope: KnowledgeScope, document_id: str, version: int | None
    ) -> Document | None:
        sql = (
            "SELECT " + _DOCUMENT_COLUMNS + " FROM knowledge_documents d "
            "JOIN knowledge_versions v ON v.doc_id=d.id "
            "WHERE d.owner=? AND d.project=? AND d.id=?"
        )
        args: list[Any] = [scope.owner, scope.project, document_id]
        if version is not None:
            sql += " AND v.version=?"
            args.append(version)
        sql += " ORDER BY v.version DESC LIMIT 1"
        row = conn.execute(sql, tuple(args)).fetchone()
        return _document(row) if row is not None else None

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
    ) -> Document:
        scope = _scope(scope)
        if not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 500:
            raise ValueError("invalid source id")
        if "\x00" in source_id:
            raise ValueError("source id contains NUL")
        if not isinstance(source_uri, str) or len(source_uri) > 2000 or "\x00" in source_uri:
            raise ValueError("invalid source URI")
        if not isinstance(format, str) or not format or len(format) > 32:
            raise ValueError("invalid format")
        if not isinstance(data, bytes) or not data or len(data) > self.max_document_bytes:
            raise ValueError("invalid or oversized document")
        if metadata is None:
            metadata = {}
        if (
            not isinstance(metadata, dict)
            or len(metadata) > 100
            or not all(isinstance(key, str) and 0 < len(key) <= 200 for key in metadata)
        ):
            raise ValueError("invalid metadata")
        try:
            metadata_json = dump_json(metadata)
        except ValueError as exc:
            raise ValueError("metadata is not strict JSON") from exc
        if len(metadata_json) > 100_000:
            raise ValueError("metadata too large")
        normalized_metadata: dict[str, Any] = json.loads(metadata_json)

        parsed = self.parsers.parse(format, data)
        try:
            text_bytes = parsed.text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("invalid parsed text") from exc
        if len(text_bytes) > self.max_document_bytes:
            raise ValueError("parsed document too large")
        try:
            extracted_json = dump_json(parsed.metadata)
        except ValueError as exc:
            raise ValueError("extracted metadata is not strict JSON") from exc
        if len(extracted_json) > 100_000:
            raise ValueError("extracted metadata too large")
        extracted = json.loads(extracted_json)
        try:
            spans = list((chunker or self.chunker).split(parsed.text))
        except (TypeError, ValueError) as exc:
            raise ValueError("chunker failed") from exc
        if not spans or len(spans) > 10_000:
            raise ValueError("invalid chunk count")
        previous_end = 0
        previous_start = -1
        checked_spans: list[tuple[int, int]] = []
        for span in spans:
            if not isinstance(span, tuple | list) or len(span) != 2:
                raise ValueError("invalid chunk span")
            start, end = span
            if (
                not isinstance(start, int)
                or isinstance(start, bool)
                or not isinstance(end, int)
                or isinstance(end, bool)
                or start < 0
                or start > previous_end
                or start <= previous_start
                or end <= previous_end
                or end > len(parsed.text)
                or end - start > 20_000
            ):
                raise ValueError("chunker must provide ordered, bounded, gap-free coverage")
            checked_spans.append((start, end))
            previous_start, previous_end = start, end
        if previous_end != len(parsed.text):
            raise ValueError("chunker did not cover the document")

        raw_hash = _sha(data)
        content_hash = _sha(text_bytes)
        fingerprint = _sha(
            dump_json(
                {
                    "raw": raw_hash,
                    "content": content_hash,
                    "format": format,
                    "uri": source_uri,
                    "metadata": normalized_metadata,
                    "extracted": extracted,
                    "spans": [list(span) for span in checked_spans],
                }
            ).encode("ascii")
        )
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT id FROM knowledge_documents WHERE owner=? AND project=? AND source_id=?",
                (scope.owner, scope.project, source_id),
            ).fetchone()
            if row is None:
                document_id = str(uuid.uuid4())
                conn.execute(
                    "INSERT INTO knowledge_documents "
                    "(id,owner,project,source_id,created_at) VALUES (?,?,?,?,?)",
                    (document_id, scope.owner, scope.project, source_id, self.now()),
                )
                version = 1
            else:
                document_id = row["id"]
                latest = conn.execute(
                    "SELECT version,fingerprint FROM knowledge_versions "
                    "WHERE doc_id=? ORDER BY version DESC LIMIT 1",
                    (document_id,),
                ).fetchone()
                if latest is not None and latest["fingerprint"] == fingerprint:
                    existing = self._document_by_id(
                        conn, scope, document_id, int(latest["version"])
                    )
                    if existing is None:  # pragma: no cover - transactional invariant
                        raise RuntimeError("existing document could not be read")
                    return existing
                version = int(latest["version"]) + 1 if latest is not None else 1
            conn.execute(
                "INSERT INTO knowledge_versions "
                "(doc_id,version,source_uri,format,raw_sha256,content_sha256,fingerprint,"
                "metadata,extracted_metadata,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    document_id,
                    version,
                    source_uri,
                    format,
                    raw_hash,
                    content_hash,
                    fingerprint,
                    metadata_json,
                    extracted_json,
                    self.now(),
                ),
            )
            conn.executemany(
                "INSERT INTO knowledge_metadata (doc_id,version,key,value) VALUES (?,?,?,?)",
                [
                    (document_id, version, key, dump_json(value))
                    for key, value in normalized_metadata.items()
                ],
            )
            conn.executemany(
                "INSERT INTO knowledge_chunks "
                "(id,doc_id,version,ordinal,start_offset,end_offset,text) VALUES (?,?,?,?,?,?,?)",
                [
                    (
                        str(uuid.uuid4()),
                        document_id,
                        version,
                        ordinal,
                        start,
                        end,
                        parsed.text[start:end],
                    )
                    for ordinal, (start, end) in enumerate(checked_spans)
                ],
            )
            result = self._document_by_id(conn, scope, document_id, version)
            if result is None:  # pragma: no cover - transactional invariant
                raise RuntimeError("ingested document could not be read")
            return result

    def get_document(
        self, scope: KnowledgeScope, document_id: str, version: int | None = None
    ) -> Document | None:
        scope = _scope(scope)
        if not isinstance(document_id, str) or not document_id:
            raise ValueError("invalid document id")
        if version is not None and (
            isinstance(version, bool) or not isinstance(version, int) or version < 1
        ):
            raise ValueError("invalid version")
        with self._db.transaction() as conn:
            return self._document_by_id(conn, scope, document_id, version)

    def get_chunk(self, scope: KnowledgeScope, chunk_id: str) -> Chunk | None:
        scope = _scope(scope)
        if not isinstance(chunk_id, str) or not chunk_id:
            raise ValueError("invalid chunk id")
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT " + _CHUNK_COLUMNS + " FROM knowledge_chunks c "
                "JOIN knowledge_documents d ON d.id=c.doc_id "
                "JOIN knowledge_versions v ON v.doc_id=c.doc_id AND v.version=c.version "
                "WHERE d.owner=? AND d.project=? AND c.id=?",
                (scope.owner, scope.project, chunk_id),
            ).fetchone()
            return _chunk(row) if row is not None else None

    def candidates(self, scope: KnowledgeScope, query: SearchQuery) -> list[Chunk]:
        scope = _scope(scope)
        if not isinstance(query, SearchQuery):
            raise ValueError("a SearchQuery is required")
        # Revalidate mappings supplied by callers that construct compatible objects.
        json_bytes(dict(query.metadata))
        sql = (
            "SELECT " + _CHUNK_COLUMNS + " FROM knowledge_chunks c "
            "JOIN knowledge_documents d ON d.id=c.doc_id "
            "JOIN knowledge_versions v ON v.doc_id=c.doc_id AND v.version=c.version "
            "WHERE d.owner=? AND d.project=?"
        )
        args: list[Any] = [scope.owner, scope.project]
        if query.version is not None:
            sql += " AND v.version=?"
            args.append(query.version)
        elif query.versions == "latest":
            sql += (
                " AND v.version=(SELECT MAX(v2.version) FROM knowledge_versions v2 "
                "WHERE v2.doc_id=d.id)"
            )
        if query.source_id is not None:
            sql += " AND d.source_id=?"
            args.append(query.source_id)
        if query.document_ids:
            sql += " AND d.id IN (" + ",".join("?" for _ in query.document_ids) + ")"
            args.extend(query.document_ids)
        for key, value in sorted(query.metadata.items()):
            sql += (
                " AND EXISTS (SELECT 1 FROM knowledge_metadata m "
                "WHERE m.doc_id=d.id AND m.version=v.version AND m.key=? AND m.value=?)"
            )
            args.extend((key, dump_json(value)))
        sql += " ORDER BY d.id,v.version,c.ordinal,c.id LIMIT ?"
        args.append(query.candidate_limit)
        with self._db.transaction() as conn:
            return [_chunk(row) for row in conn.execute(sql, tuple(args)).fetchall()]


# Compatibility spelling used by the prototype and by early embedders.
SQLiteKnowledgeIndex = SqliteKnowledgeIndex
