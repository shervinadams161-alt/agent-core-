"""Scoped SQLite telemetry storage; strict allowlists exclude free-form payloads."""
from __future__ import annotations

import json
import hashlib
import math
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Mapping

from .core import EVENTS, FAILURES, KINDS, LEVELS, METRICS, OPERATIONS, STATUSES, Scope, safe_attributes

_ID = re.compile(r'^[0-9a-f]{32}$')


def _scope(scope: Scope) -> Scope:
    if not isinstance(scope,Scope): raise ValueError('scope required')
    # Pseudonymize scope identifiers at rest; unsalted hashes are not anonymization.
    owner = hashlib.sha256(('owner:' + scope.owner).encode()).hexdigest()
    project = hashlib.sha256(('project:' + scope.project).encode()).hexdigest()
    return Scope(owner,project)


def _id(value: str | None, *, optional: bool = False) -> str | None:
    if optional and value is None: return None
    if not isinstance(value,str) or not _ID.fullmatch(value): raise ValueError('invalid correlation id')
    return value


def _time(value: Any) -> str:
    if isinstance(value,str): value = datetime.fromisoformat(value)
    if not isinstance(value,datetime) or value.tzinfo is None or value.utcoffset() is None: raise ValueError('timezone required')
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds')


def _metric(data: Mapping[str,Any]) -> tuple[Any,...]:
    name,value = data.get('name'),data.get('value')
    if name not in METRICS or not isinstance(value,(int,float)) or isinstance(value,bool) or not math.isfinite(value) or value < 0: raise ValueError('invalid metric')
    return (name,float(value),json.dumps(safe_attributes(data.get('attributes')),sort_keys=True),
            _id(data.get('trace_id'),optional=True),_id(data.get('span_id'),optional=True),_time(data.get('at')))


class SQLiteTelemetryStore:
    def __init__(self, path: str, *, retention_days: int = 30):
        if path == ':memory:': raise ValueError('file-backed SQLite required')
        if not isinstance(retention_days,int) or isinstance(retention_days,bool) or retention_days < 1: raise ValueError('invalid retention')
        self.path,self.retention_days = path,retention_days
        with self._connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
              CREATE TABLE IF NOT EXISTS ob_schema(version INTEGER NOT NULL);
              INSERT INTO ob_schema SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM ob_schema);
              CREATE TABLE IF NOT EXISTS ob_spans(
                owner TEXT NOT NULL,project TEXT NOT NULL,trace_id TEXT NOT NULL,span_id TEXT NOT NULL,parent_id TEXT,
                kind TEXT NOT NULL,operation TEXT NOT NULL,started_at TEXT NOT NULL,ended_at TEXT,duration_ms REAL,
                status TEXT,failure_class TEXT,PRIMARY KEY(owner,project,span_id));
              CREATE INDEX IF NOT EXISTS ob_trace ON ob_spans(owner,project,trace_id,started_at);
              CREATE TABLE IF NOT EXISTS ob_events(
                id INTEGER PRIMARY KEY AUTOINCREMENT,owner TEXT NOT NULL,project TEXT NOT NULL,level TEXT NOT NULL,event TEXT NOT NULL,
                attributes TEXT NOT NULL,trace_id TEXT,span_id TEXT,at TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS ob_events_scope ON ob_events(owner,project,at);
              CREATE TABLE IF NOT EXISTS ob_metrics(
                id INTEGER PRIMARY KEY AUTOINCREMENT,owner TEXT NOT NULL,project TEXT NOT NULL,name TEXT NOT NULL,value REAL NOT NULL,
                attributes TEXT NOT NULL,trace_id TEXT,span_id TEXT,at TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS ob_metrics_scope ON ob_metrics(owner,project,at);
            ''')
            if db.execute('SELECT version FROM ob_schema').fetchone()[0] != 1: raise RuntimeError('unsupported telemetry schema')

    @contextmanager
    def _connect(self):
        db=sqlite3.connect(self.path,timeout=30); db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA busy_timeout=30000')
            with db: yield db
        finally: db.close()

    def begin_span(self, scope: Scope, span: Mapping[str,Any]) -> None:
        scope=_scope(scope); kind,operation=span.get('kind'),span.get('operation')
        if kind not in KINDS or operation not in OPERATIONS: raise ValueError('invalid span')
        with self._connect() as db:
            db.execute('INSERT INTO ob_spans(owner,project,trace_id,span_id,parent_id,kind,operation,started_at) VALUES (?,?,?,?,?,?,?,?)',
                       (scope.owner,scope.project,_id(span.get('trace_id')),_id(span.get('span_id')),_id(span.get('parent_id'),optional=True),kind,operation,_time(span.get('started_at'))))

    def finish_span(self, scope: Scope, span_id: str, data: Mapping[str,Any], metrics: list[Mapping[str,Any]]) -> None:
        scope=_scope(scope); _id(span_id)
        status,failure,duration=data.get('status'),data.get('failure_class'),data.get('duration_ms')
        if status not in STATUSES or failure not in FAILURES or not isinstance(duration,(int,float)) or isinstance(duration,bool) or not math.isfinite(duration) or duration<0: raise ValueError('invalid span result')
        entries=[_metric(m) for m in metrics]
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            changed=db.execute('UPDATE ob_spans SET ended_at=?,duration_ms=?,status=?,failure_class=? WHERE owner=? AND project=? AND span_id=? AND ended_at IS NULL',
                               (_time(data.get('ended_at')),duration,status,failure,scope.owner,scope.project,span_id)).rowcount
            if changed != 1: raise LookupError('span not found or already finished')
            db.executemany('INSERT INTO ob_metrics(owner,project,name,value,attributes,trace_id,span_id,at) VALUES (?,?,?,?,?,?,?,?)',
                           [(scope.owner,scope.project,*entry) for entry in entries])

    def write_event(self, scope: Scope, event: Mapping[str,Any]) -> None:
        scope=_scope(scope); level,name=event.get('level'),event.get('event')
        if level not in LEVELS or name not in EVENTS: raise ValueError('invalid event')
        with self._connect() as db:
            db.execute('INSERT INTO ob_events(owner,project,level,event,attributes,trace_id,span_id,at) VALUES (?,?,?,?,?,?,?,?)',
                       (scope.owner,scope.project,level,name,json.dumps(safe_attributes(event.get('attributes')),sort_keys=True),
                        _id(event.get('trace_id'),optional=True),_id(event.get('span_id'),optional=True),_time(event.get('at'))))

    def write_metric(self, scope: Scope, metric: Mapping[str,Any]) -> None:
        scope=_scope(scope); entry=_metric(metric)
        with self._connect() as db:
            db.execute('INSERT INTO ob_metrics(owner,project,name,value,attributes,trace_id,span_id,at) VALUES (?,?,?,?,?,?,?,?)', (scope.owner,scope.project,*entry))

    def spans(self, scope: Scope, trace_id: str | None = None) -> list[dict[str,Any]]:
        scope=_scope(scope); sql='SELECT trace_id,span_id,parent_id,kind,operation,started_at,ended_at,duration_ms,status,failure_class FROM ob_spans WHERE owner=? AND project=?'; args=[scope.owner,scope.project]
        if trace_id is not None: sql+=' AND trace_id=?'; args.append(_id(trace_id))
        sql+=' ORDER BY rowid'
        with self._connect() as db: return [dict(row) for row in db.execute(sql,args)]

    def _records(self, scope: Scope, table: str) -> list[dict[str,Any]]:
        scope=_scope(scope)
        if table not in {'ob_events','ob_metrics'}: raise ValueError('invalid table')
        with self._connect() as db:
            rows=db.execute(f'SELECT * FROM {table} WHERE owner=? AND project=? ORDER BY id',(scope.owner,scope.project)).fetchall()
            result=[]
            for row in rows:
                item=dict(row); item.pop('owner'); item.pop('project'); item['attributes']=json.loads(item['attributes']); result.append(item)
            return result

    def events(self, scope: Scope) -> list[dict[str,Any]]: return self._records(scope,'ob_events')
    def metrics(self, scope: Scope) -> list[dict[str,Any]]: return self._records(scope,'ob_metrics')

    def purge_before(self, scope: Scope, cutoff: datetime) -> dict[str,int]:
        scope=_scope(scope); timestamp=_time(cutoff)
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE'); result={}
            for name,column in (('spans','started_at'),('events','at'),('metrics','at')):
                result[name]=db.execute(f'DELETE FROM ob_{name} WHERE owner=? AND project=? AND {column} < ?', (scope.owner,scope.project,timestamp)).rowcount
            return result

    def purge_expired(self, scope: Scope, *, now: datetime | None = None) -> dict[str,int]:
        from datetime import timedelta
        return self.purge_before(scope,(now or datetime.now(timezone.utc))-timedelta(days=self.retention_days))
