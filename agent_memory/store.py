"""SQLite storage: scoped access, atomic updates, lifecycle and audit events."""
from __future__ import annotations

import hashlib
from contextlib import contextmanager
import json
import re
import sqlite3
import uuid
from datetime import datetime
from typing import Any, Callable, Mapping

from .models import Layer, Memory, timestamp, utcnow


class ConflictError(ValueError):
    """A fact or optimistic revision conflicts with existing state."""


class DuplicateError(ValueError):
    pass


class NotFoundError(LookupError):
    pass


# A guardrail, not a replacement for a data classification / secret scanning system.
_SECRET = re.compile(r"(?i)(?:\b(?:password|passwd|secret|api[_-]?key|access[_-]?token)\b\s*[:=]\s*\S+|\bBearer\s+[A-Za-z0-9._~+/-]{8,}|\bsk-[A-Za-z0-9_-]{16,}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)")


def _check_safe(*values: Any) -> None:
    def unsafe(value: Any) -> bool:
        if isinstance(value, Mapping):
            return any(re.fullmatch(r"(?i)(?:password|passwd|secret|api[_-]?key|access[_-]?token)", str(k)) and bool(v) or unsafe(v)
                       for k, v in value.items())
        if isinstance(value, (list, tuple)):
            return any(unsafe(v) for v in value)
        return isinstance(value, str) and bool(_SECRET.search(value))
    if any(unsafe(value) for value in values):
        raise ValueError("possible secret detected; memory was not stored")


def _json(value: Mapping[str, Any] | None) -> str:
    if value is None:
        value = {}
    if not isinstance(value, Mapping):
        raise ValueError("metadata and provenance must be mappings")
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def _owner(owner: str) -> str:
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("a nonempty owner is required")
    return owner


def _normal(content: str) -> str:
    return " ".join(content.casefold().split())


def _digest(content: str) -> str:
    return hashlib.sha256(_normal(content).encode()).hexdigest()


def _memory(row: sqlite3.Row) -> Memory:
    return Memory(id=row['id'], owner=row['owner'], layer=Layer(row['layer']),
                  content=row['content'], metadata=json.loads(row['metadata']),
                  provenance=json.loads(row['provenance']),
                  created_at=datetime.fromisoformat(row['created_at']),
                  updated_at=datetime.fromisoformat(row['updated_at']),
                  expires_at=datetime.fromisoformat(row['expires_at']) if row['expires_at'] else None,
                  revision=row['revision'], logical_key=row['logical_key'],
                  procedure_version=row['procedure_version'])


class SQLiteMemoryStore:
    """File-backed store. Each call uses a connection; writes serialize via SQLite.

    The owner must be supplied by a trusted authentication layer, not by an
    untrusted client. SQLite file access itself bypasses this logical boundary.
    """
    def __init__(self, path: str, *, clock: Callable[[], datetime] = utcnow,
                 working_context_limit: int = 16000):
        if path == ':memory:':
            raise ValueError("use a file-backed SQLite database")
        if working_context_limit < 1:
            raise ValueError("working_context_limit must be positive")
        self.path, self.clock, self.working_context_limit = path, clock, working_context_limit
        with self._connect() as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS schema_info (version INTEGER NOT NULL);
                INSERT INTO schema_info(version) SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM schema_info);
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, layer TEXT NOT NULL,
                    content TEXT NOT NULL, digest TEXT NOT NULL, metadata TEXT NOT NULL,
                    provenance TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    expires_at TEXT, revision INTEGER NOT NULL, logical_key TEXT,
                    procedure_version INTEGER
                );
                CREATE INDEX IF NOT EXISTS memories_owner_layer ON memories(owner, layer);
                CREATE INDEX IF NOT EXISTS memories_expiry ON memories(owner, expires_at);
                CREATE TABLE IF NOT EXISTS procedure_counters (
                    owner TEXT NOT NULL, logical_key TEXT NOT NULL, last_version INTEGER NOT NULL,
                    PRIMARY KEY(owner, logical_key)
                );
                CREATE TABLE IF NOT EXISTS audit (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL,
                    action TEXT NOT NULL, memory_id TEXT, at TEXT NOT NULL, details TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS audit_owner ON audit(owner, seq);
            ''')
            version = conn.execute('SELECT version FROM schema_info').fetchone()[0]
            if version != 1:
                raise RuntimeError(f'unsupported memory schema version: {version}')

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA busy_timeout=30000')
            with conn:
                yield conn
        finally:
            conn.close()

    def _now(self) -> str:
        return timestamp(self.clock())

    @staticmethod
    def _audit(conn: sqlite3.Connection, owner: str, action: str, memory_id: str | None,
               now: str, details: Mapping[str, Any] | None = None) -> None:
        conn.execute('INSERT INTO audit(owner, action, memory_id, at, details) VALUES (?, ?, ?, ?, ?)',
                     (owner, action, memory_id, now, _json(details)))

    @staticmethod
    def _live_clause() -> str:
        return '(expires_at IS NULL OR expires_at > ?)'

    def _validate(self, content: str, metadata: Mapping[str, Any] | None,
                  provenance: Mapping[str, Any] | None, logical_key: str | None = None) -> None:
        if not isinstance(content, str) or not content.strip():
            raise ValueError('content must be nonempty text')
        if logical_key is not None and (not isinstance(logical_key, str) or not logical_key.strip()):
            raise ValueError('logical_key must be nonempty text')
        _json(metadata); _json(provenance)
        _check_safe(content, metadata, provenance, logical_key)

    def _constraints(self, conn: sqlite3.Connection, owner: str, layer: Layer, content: str,
                     metadata: Mapping[str, Any], now: str, exclude: str | None,
                     allow_conflicts: bool, allow_duplicates: bool) -> None:
        rows = conn.execute('SELECT * FROM memories WHERE owner=? AND layer=? AND ' + self._live_clause() +
                            ' AND id != ?', (owner, layer.value, now, exclude or '')).fetchall()
        if layer == Layer.WORKING and sum(len(r['content']) for r in rows) + len(content) > self.working_context_limit:
            raise ValueError('working memory context limit exceeded')
        if not allow_duplicates and any(r['digest'] == _digest(content) for r in rows):
            raise DuplicateError('duplicate content in this layer')
        # A semantic fact is identified by its subject and predicate; its value is
        # the content. Different values for the same key are explicit conflicts.
        if layer == Layer.SEMANTIC and not allow_conflicts and metadata.get('subject') and metadata.get('predicate'):
            for row in rows:
                other = json.loads(row['metadata'])
                if (other.get('subject'), other.get('predicate')) == (metadata['subject'], metadata['predicate']) and _normal(row['content']) != _normal(content):
                    raise ConflictError('conflicting semantic fact')

    def _insert(self, conn: sqlite3.Connection, owner: str, layer: Layer, content: str,
                metadata: Mapping[str, Any], provenance: Mapping[str, Any], expires_at: datetime | None,
                logical_key: str | None, allow_conflicts: bool, allow_duplicates: bool, now: str) -> Memory:
        self._constraints(conn, owner, layer, content, metadata, now, None, allow_conflicts, allow_duplicates)
        expiry = timestamp(expires_at) if expires_at else None
        if expiry and expiry <= now:
            raise ValueError('expiration must be in the future')
        version = None
        if layer == Layer.PROCEDURAL:
            if not logical_key:
                raise ValueError('procedural memories require a logical_key')
            conn.execute('INSERT INTO procedure_counters(owner,logical_key,last_version) VALUES (?,?,1) '
                         'ON CONFLICT(owner,logical_key) DO UPDATE SET last_version=last_version+1', (owner, logical_key))
            version = conn.execute('SELECT last_version FROM procedure_counters WHERE owner=? AND logical_key=?',
                                   (owner, logical_key)).fetchone()[0]
        elif logical_key is not None:
            raise ValueError('logical_key is only supported for procedures')
        memory_id = str(uuid.uuid4())
        conn.execute('INSERT INTO memories VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (memory_id, owner, layer.value, content, _digest(content), _json(metadata), _json(provenance),
                      now, now, expiry, 1, logical_key, version))
        self._audit(conn, owner, 'create', memory_id, now, {'layer': layer.value})
        return _memory(conn.execute('SELECT * FROM memories WHERE owner=? AND id=?', (owner, memory_id)).fetchone())

    def create(self, owner: str, layer: Layer, content: str, *, metadata: Mapping[str, Any] | None = None,
               provenance: Mapping[str, Any] | None = None, expires_at: datetime | None = None,
               logical_key: str | None = None, allow_conflicts: bool = False,
               allow_duplicates: bool = False) -> Memory:
        owner = _owner(owner); layer = Layer(layer)
        self._validate(content, metadata, provenance, logical_key)
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            return self._insert(conn, owner, layer, content, metadata or {}, provenance or {}, expires_at,
                                logical_key, allow_conflicts, allow_duplicates, self._now())

    def get(self, owner: str, memory_id: str, *, as_of: datetime | None = None) -> Memory | None:
        owner = _owner(owner); now = timestamp(as_of) if as_of else self._now()
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM memories WHERE owner=? AND id=? AND created_at <= ? AND ' + self._live_clause(),
                               (owner, memory_id, now, now)).fetchone()
            self._audit(conn, owner, 'get', memory_id, self._now(), {'found': row is not None})
            return _memory(row) if row else None

    def list(self, owner: str, *, layers: tuple[Layer, ...] = (), as_of: datetime | None = None) -> list[Memory]:
        owner = _owner(owner); now = timestamp(as_of) if as_of else self._now()
        layers = tuple(Layer(layer).value for layer in layers)
        sql = 'SELECT * FROM memories WHERE owner=? AND created_at <= ? AND ' + self._live_clause()
        args: list[Any] = [owner, now, now]
        if layers:
            sql += ' AND layer IN (' + ','.join('?' for _ in layers) + ')'; args.extend(layers)
        sql += ' ORDER BY created_at, id'
        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
            self._audit(conn, owner, 'list', None, self._now(), {'count': len(rows)})
            return [_memory(row) for row in rows]

    def update(self, owner: str, memory_id: str, expected_revision: int, *, content: str,
               metadata: Mapping[str, Any] | None = None, provenance: Mapping[str, Any] | None = None,
               expires_at: datetime | None = None, allow_conflicts: bool = False,
               allow_duplicates: bool = False) -> Memory:
        owner = _owner(owner)
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE'); now = self._now()
            row = conn.execute('SELECT * FROM memories WHERE owner=? AND id=? AND ' + self._live_clause(), (owner, memory_id, now)).fetchone()
            if row is None:
                raise NotFoundError('memory not found')
            if row['revision'] != expected_revision:
                raise ConflictError('stale revision')
            if row['layer'] == Layer.PROCEDURAL.value:
                raise ValueError('create a new procedure version instead of updating')
            # Omitted metadata/provenance/expiry preserve existing values.
            meta = json.loads(row['metadata']) if metadata is None else metadata
            prov = json.loads(row['provenance']) if provenance is None else provenance
            self._validate(content, meta, prov)
            expiry = timestamp(expires_at) if expires_at is not None else row['expires_at']
            if expiry and expiry <= now:
                raise ValueError('expiration must be in the future')
            self._constraints(conn, owner, Layer(row['layer']), content, meta, now, memory_id, allow_conflicts, allow_duplicates)
            conn.execute('UPDATE memories SET content=?,digest=?,metadata=?,provenance=?,expires_at=?,updated_at=?,revision=revision+1 WHERE owner=? AND id=?',
                         (content, _digest(content), _json(meta), _json(prov), expiry, now, owner, memory_id))
            self._audit(conn, owner, 'update', memory_id, now, {'from_revision': expected_revision})
            return _memory(conn.execute('SELECT * FROM memories WHERE owner=? AND id=?', (owner, memory_id)).fetchone())

    def delete(self, owner: str, memory_id: str) -> bool:
        owner = _owner(owner)
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE'); now = self._now()
            result = conn.execute('DELETE FROM memories WHERE owner=? AND id=?', (owner, memory_id)).rowcount > 0
            self._audit(conn, owner, 'delete', memory_id, now, {'deleted': result})
            return result

    def purge_expired(self, owner: str) -> int:
        owner = _owner(owner)
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE'); now = self._now()
            rows = conn.execute('SELECT id FROM memories WHERE owner=? AND expires_at IS NOT NULL AND expires_at <= ?', (owner, now)).fetchall()
            conn.execute('DELETE FROM memories WHERE owner=? AND expires_at IS NOT NULL AND expires_at <= ?', (owner, now))
            for row in rows:
                self._audit(conn, owner, 'expire', row['id'], now)
            return len(rows)

    def promote(self, owner: str, memory_id: str, target: Layer, *, expected_revision: int,
                expires_at: datetime | None = None, logical_key: str | None = None) -> Memory:
        owner = _owner(owner); target = Layer(target)
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE'); now = self._now()
            row = conn.execute('SELECT * FROM memories WHERE owner=? AND id=? AND ' + self._live_clause(), (owner, memory_id, now)).fetchone()
            if not row:
                raise NotFoundError('memory not found')
            if row['revision'] != expected_revision:
                raise ConflictError('stale revision')
            if row['layer'] == target.value:
                raise ValueError('promotion requires a different layer')
            provenance = json.loads(row['provenance'])
            provenance['promoted_from'] = {'id': memory_id, 'revision': expected_revision, 'layer': row['layer']}
            self._validate(row['content'], json.loads(row['metadata']), provenance, logical_key)
            result = self._insert(conn, owner, target, row['content'], json.loads(row['metadata']), provenance,
                                  expires_at if expires_at is not None else (datetime.fromisoformat(row['expires_at']) if row['expires_at'] else None),
                                  logical_key, False, False, now)
            self._audit(conn, owner, 'promote', result.id, now, {'source_id': memory_id})
            return result

    def audit_log(self, owner: str) -> list[dict[str, Any]]:
        owner = _owner(owner)
        with self._connect() as conn:
            rows = conn.execute('SELECT seq, action, memory_id, at, details FROM audit WHERE owner=? ORDER BY seq', (owner,)).fetchall()
            return [dict(row) | {'details': json.loads(row['details'])} for row in rows]
