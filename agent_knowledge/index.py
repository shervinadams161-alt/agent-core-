"""Transactional scoped document and chunk indexing in SQLite."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Mapping

from agent_tools import json_bytes
from .chunking import FixedWindowChunker
from .models import Chunk, Chunker, Document, Scope, SearchQuery
from .parsers import ParserRegistry


def _scope(scope: Scope) -> Scope:
    if not isinstance(scope, Scope): raise ValueError('trusted scope is required')
    return scope


def _dump(value: Any) -> str: return json_bytes(value).decode('ascii')
def _sha(data: bytes) -> str: return hashlib.sha256(data).hexdigest()
def _now() -> str: return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def _doc(row: sqlite3.Row) -> Document:
    return Document(document_id=row['document_id'], version=row['version'], source_id=row['source_id'],
                    source_uri=row['source_uri'], format=row['format'], raw_sha256=row['raw_sha256'],
                    content_sha256=row['content_sha256'], metadata=json.loads(row['metadata']),
                    extracted_metadata=json.loads(row['extracted_metadata']), created_at=row['created_at'])


def _chunk(row: sqlite3.Row) -> Chunk:
    return Chunk(chunk_id=row['chunk_id'], document=_doc(row), ordinal=row['ordinal'], start=row['start_offset'],
                 end=row['end_offset'], text=row['text'])


_COLUMNS = '''d.id AS document_id,d.source_id,v.version,v.source_uri,v.format,v.raw_sha256,v.content_sha256,
              v.metadata,v.extracted_metadata,v.created_at'''


class SQLiteKnowledgeIndex:
    def __init__(self, path: str, *, parsers: ParserRegistry | None = None, chunker: Chunker | None = None,
                 max_document_bytes: int = 2_000_000):
        if path == ':memory:': raise ValueError('file-backed SQLite required')
        if not isinstance(max_document_bytes, int) or isinstance(max_document_bytes, bool) or not 1 <= max_document_bytes <= 20_000_000: raise ValueError('invalid document limit')
        self.path = os.path.abspath(path); self.parsers = parsers or ParserRegistry()
        self.chunker = chunker or FixedWindowChunker(); self.max_document_bytes = max_document_bytes
        with self._connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS ki_schema(version INTEGER NOT NULL);
                INSERT INTO ki_schema SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM ki_schema);
                CREATE TABLE IF NOT EXISTS ki_documents(
                  id TEXT PRIMARY KEY, owner TEXT NOT NULL, project TEXT NOT NULL, source_id TEXT NOT NULL,
                  UNIQUE(owner,project,source_id));
                CREATE INDEX IF NOT EXISTS ki_scope ON ki_documents(owner,project);
                CREATE TABLE IF NOT EXISTS ki_versions(
                  doc_id TEXT NOT NULL, version INTEGER NOT NULL, source_uri TEXT NOT NULL, format TEXT NOT NULL,
                  raw_sha256 TEXT NOT NULL, content_sha256 TEXT NOT NULL, fingerprint TEXT NOT NULL,
                  metadata TEXT NOT NULL, extracted_metadata TEXT NOT NULL, created_at TEXT NOT NULL,
                  PRIMARY KEY(doc_id,version), FOREIGN KEY(doc_id) REFERENCES ki_documents(id));
                CREATE TABLE IF NOT EXISTS ki_chunks(
                  id TEXT PRIMARY KEY, doc_id TEXT NOT NULL, version INTEGER NOT NULL, ordinal INTEGER NOT NULL,
                  start_offset INTEGER NOT NULL, end_offset INTEGER NOT NULL, text TEXT NOT NULL,
                  UNIQUE(doc_id,version,ordinal), FOREIGN KEY(doc_id,version) REFERENCES ki_versions(doc_id,version));
                CREATE INDEX IF NOT EXISTS ki_chunks_version ON ki_chunks(doc_id,version);
                CREATE TABLE IF NOT EXISTS ki_metadata(
                  doc_id TEXT NOT NULL, version INTEGER NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
                  PRIMARY KEY(doc_id,version,key), FOREIGN KEY(doc_id,version) REFERENCES ki_versions(doc_id,version));
                CREATE INDEX IF NOT EXISTS ki_metadata_lookup ON ki_metadata(key,value,doc_id,version);
            ''')
            if db.execute('SELECT version FROM ki_schema').fetchone()[0] != 1: raise RuntimeError('unsupported knowledge schema')

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30); db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON'); db.execute('PRAGMA busy_timeout=30000')
            with db: yield db
        finally: db.close()

    def ingest(self, scope: Scope, source_id: str, data: bytes, format: str, *, source_uri: str = '',
               metadata: Mapping[str, Any] | None = None, chunker: Chunker | None = None) -> Document:
        scope = _scope(scope)
        if not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 500: raise ValueError('invalid source id')
        if not isinstance(source_uri, str) or len(source_uri) > 2000: raise ValueError('invalid source URI')
        if not isinstance(format, str) or len(format) > 32: raise ValueError('invalid format')
        if not isinstance(data, bytes) or len(data) > self.max_document_bytes: raise ValueError('invalid or oversized document')
        if metadata is None: metadata = {}
        if not isinstance(metadata, dict) or len(metadata) > 100 or not all(isinstance(k, str) and 0 < len(k) <= 200 for k in metadata): raise ValueError('invalid metadata')
        metadata_json = _dump(metadata)
        if len(metadata_json) > 100_000: raise ValueError('metadata too large')
        # Detach host/parser data so a caller cannot mutate an in-flight index version.
        metadata = json.loads(metadata_json)
        parsed = self.parsers.parse(format, data)
        try: text_bytes = parsed.text.encode('utf-8')
        except UnicodeEncodeError as exc: raise ValueError('invalid parsed text') from exc
        if len(text_bytes) > self.max_document_bytes: raise ValueError('parsed document too large')
        extracted_json = _dump(parsed.metadata)
        if len(extracted_json) > 100_000: raise ValueError('extracted metadata too large')
        extracted = json.loads(extracted_json)
        spans = list((chunker or self.chunker).split(parsed.text))
        if not spans or len(spans) > 10000: raise ValueError('invalid chunk count')
        previous_end = 0; previous_start = -1
        for span in spans:
            if not isinstance(span, (tuple, list)) or len(span) != 2: raise ValueError('invalid chunk span')
            start, end = span
            if (not isinstance(start, int) or isinstance(start, bool) or not isinstance(end, int) or isinstance(end, bool) or
                start < 0 or start > previous_end or start <= previous_start or end <= previous_end or end > len(parsed.text) or end - start > 20000):
                raise ValueError('chunker must provide ordered, bounded, gap-free coverage')
            previous_start, previous_end = start, end
        if previous_end != len(parsed.text): raise ValueError('chunker did not cover the document')
        raw_hash = _sha(data); content_hash = _sha(text_bytes)
        fingerprint = _sha(_dump({'raw': raw_hash, 'content': content_hash, 'format': format, 'uri': source_uri,
                                 'metadata': metadata, 'extracted': extracted, 'spans': [list(s) for s in spans]}).encode())
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT id FROM ki_documents WHERE owner=? AND project=? AND source_id=?', (scope.owner, scope.project, source_id)).fetchone()
            if row is None:
                document_id = str(uuid.uuid4())
                db.execute('INSERT INTO ki_documents VALUES (?,?,?,?)', (document_id, scope.owner, scope.project, source_id))
                version = 1
            else:
                document_id = row['id']
                latest = db.execute('SELECT version,fingerprint FROM ki_versions WHERE doc_id=? ORDER BY version DESC LIMIT 1', (document_id,)).fetchone()
                if latest and latest['fingerprint'] == fingerprint:
                    version = latest['version']
                    result = db.execute('SELECT ' + _COLUMNS + ' FROM ki_documents d JOIN ki_versions v ON v.doc_id=d.id WHERE d.id=? AND v.version=?', (document_id,version)).fetchone()
                    return _doc(result)
                version = latest['version'] + 1 if latest else 1
            db.execute('INSERT INTO ki_versions VALUES (?,?,?,?,?,?,?,?,?,?)',
                       (document_id, version, source_uri, format, raw_hash, content_hash, fingerprint, metadata_json, extracted_json, _now()))
            db.executemany('INSERT INTO ki_metadata VALUES (?,?,?,?)', [(document_id, version, k, _dump(v)) for k, v in metadata.items()])
            db.executemany('INSERT INTO ki_chunks VALUES (?,?,?,?,?,?,?)',
                           [(str(uuid.uuid4()), document_id, version, i, start, end, parsed.text[start:end]) for i, (start, end) in enumerate(spans)])
            result = db.execute('SELECT ' + _COLUMNS + ' FROM ki_documents d JOIN ki_versions v ON v.doc_id=d.id WHERE d.id=? AND v.version=?', (document_id,version)).fetchone()
            return _doc(result)

    def get_document(self, scope: Scope, document_id: str, version: int | None = None) -> Document | None:
        scope = _scope(scope)
        if version is not None and (not isinstance(version, int) or isinstance(version, bool) or version < 1): raise ValueError('invalid version')
        sql = 'SELECT ' + _COLUMNS + ' FROM ki_documents d JOIN ki_versions v ON v.doc_id=d.id WHERE d.owner=? AND d.project=? AND d.id=?'
        args: list[Any] = [scope.owner, scope.project, document_id]
        if version is not None: sql += ' AND v.version=?'; args.append(version)
        sql += ' ORDER BY v.version DESC LIMIT 1'
        with self._connect() as db:
            row = db.execute(sql,args).fetchone()
            return _doc(row) if row else None

    def get_chunk(self, scope: Scope, chunk_id: str) -> Chunk | None:
        scope = _scope(scope)
        sql = 'SELECT ' + _COLUMNS + ',c.id AS chunk_id,c.ordinal,c.start_offset,c.end_offset,c.text FROM ki_chunks c JOIN ki_documents d ON d.id=c.doc_id JOIN ki_versions v ON v.doc_id=c.doc_id AND v.version=c.version WHERE d.owner=? AND d.project=? AND c.id=?'
        with self._connect() as db:
            row = db.execute(sql, (scope.owner,scope.project,chunk_id)).fetchone()
            return _chunk(row) if row else None

    def candidates(self, scope: Scope, query: SearchQuery) -> list[Chunk]:
        scope = _scope(scope)
        if query.versions not in {'latest','all'}: raise ValueError('invalid version scope')
        if query.version is not None and (not isinstance(query.version, int) or isinstance(query.version, bool) or query.version < 1): raise ValueError('invalid version')
        if not isinstance(query.metadata, Mapping) or len(query.metadata) > 50 or not all(isinstance(k, str) for k in query.metadata): raise ValueError('invalid metadata filter')
        if not isinstance(query.document_ids, tuple) or len(query.document_ids) > 100 or not all(isinstance(x, str) for x in query.document_ids): raise ValueError('invalid document filter')
        if query.source_id is not None and not isinstance(query.source_id, str): raise ValueError('invalid source filter')
        sql = 'SELECT ' + _COLUMNS + ',c.id AS chunk_id,c.ordinal,c.start_offset,c.end_offset,c.text FROM ki_chunks c JOIN ki_documents d ON d.id=c.doc_id JOIN ki_versions v ON v.doc_id=c.doc_id AND v.version=c.version WHERE d.owner=? AND d.project=?'
        args: list[Any] = [scope.owner,scope.project]
        if query.version is not None: sql += ' AND v.version=?'; args.append(query.version)
        elif query.versions == 'latest': sql += ' AND v.version=(SELECT MAX(v2.version) FROM ki_versions v2 WHERE v2.doc_id=d.id)'
        if query.source_id is not None: sql += ' AND d.source_id=?'; args.append(query.source_id)
        if query.document_ids:
            sql += ' AND d.id IN (' + ','.join('?' for _ in query.document_ids) + ')'; args.extend(query.document_ids)
        for key, value in sorted(query.metadata.items()):
            sql += ' AND EXISTS (SELECT 1 FROM ki_metadata m WHERE m.doc_id=d.id AND m.version=v.version AND m.key=? AND m.value=?)'; args.extend((key,_dump(value)))
        sql += ' ORDER BY d.id,v.version,c.ordinal'
        with self._connect() as db: return [_chunk(row) for row in db.execute(sql,args)]
