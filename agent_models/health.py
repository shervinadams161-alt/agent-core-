"""Thread-safe local circuit breaker and bounded, sanitized performance history."""
from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Protocol


@dataclass(frozen=True)
class CircuitPermit:
    key: tuple[str, str]
    generation: int
    probe: bool


class CircuitBreaker:
    def __init__(self, threshold: int = 3, cooldown: float = 30.0, *, clock: Callable[[],float] = time.monotonic):
        import math
        if not isinstance(threshold,int) or isinstance(threshold,bool) or threshold < 1 or not isinstance(cooldown,(int,float)) or isinstance(cooldown,bool) or not math.isfinite(cooldown) or cooldown <= 0: raise ValueError('invalid circuit policy')
        self.threshold,self.cooldown,self.clock = threshold,cooldown,clock
        self._lock = threading.Lock(); self._state: dict[tuple[str,str],dict[str,Any]] = {}

    def acquire(self, key: tuple[str,str]) -> CircuitPermit | None:
        with self._lock:
            s = self._state.setdefault(key, {'failures':0,'opened':None,'probe':False,'generation':0})
            if s['opened'] is None: return CircuitPermit(key,s['generation'],False)
            if self.clock() - s['opened'] < self.cooldown or s['probe']: return None
            s['probe'] = True
            return CircuitPermit(key,s['generation'],True)

    def finish(self, key: tuple[str,str], success: bool, permit: CircuitPermit) -> None:
        with self._lock:
            s = self._state.get(key)
            if not s or permit.key != key or permit.generation != s['generation']: return
            if s['opened'] is not None and not permit.probe: return
            if success:
                if s['opened'] is not None: s['generation'] += 1
                s.update(failures=0,opened=None,probe=False)
            else:
                s['failures'] += 1; s['probe'] = False
                if s['opened'] is not None or s['failures'] >= self.threshold:
                    s['opened'] = self.clock(); s['generation'] += 1

    def abandon(self, key: tuple[str,str], permit: CircuitPermit) -> None:
        with self._lock:
            s = self._state.get(key)
            if s and permit.key == key and permit.generation == s['generation'] and permit.probe:
                s['probe'] = False

    def state(self, key: tuple[str,str]) -> str:
        with self._lock:
            s = self._state.get(key)
            if not s or s['opened'] is None: return 'closed'
            if s['probe']: return 'half_open'
            return 'half_open' if self.clock() - s['opened'] >= self.cooldown else 'open'


@dataclass(frozen=True)
class AttemptRecord:
    event_id: str
    account: str
    task_hash: str
    provider_id: str
    provider_version: str | None
    model_id: str
    status: str
    latency_ms: float
    input_tokens: int | None
    output_tokens: int | None
    estimated_cost: Decimal | None
    finish_reason: str | None
    fallback: bool
    created_at: str


class PerformanceStore(Protocol):
    def record(self, event: AttemptRecord) -> None: ...
    def reconcile(self, account: str, event_id: str, input_tokens: int | None, output_tokens: int | None, cost: Decimal | None) -> None: ...
    def history(self, account: str) -> list[AttemptRecord]: ...
    def mean_success_latency(self, account: str, provider_id: str, model_id: str) -> float | None: ...


class SQLitePerformanceStore:
    def __init__(self, path: str):
        if path == ':memory:': raise ValueError('file-backed SQLite required')
        self.path = path
        with self._connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''CREATE TABLE IF NOT EXISTS mi_schema(version INTEGER NOT NULL);
              INSERT INTO mi_schema SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM mi_schema);
              CREATE TABLE IF NOT EXISTS mi_attempts(
                event_id TEXT PRIMARY KEY,account TEXT NOT NULL,task_hash TEXT NOT NULL,provider_id TEXT NOT NULL,
                provider_version TEXT,model_id TEXT NOT NULL,status TEXT NOT NULL,latency_ms REAL NOT NULL,
                input_tokens INTEGER,output_tokens INTEGER,estimated_cost TEXT,finish_reason TEXT,fallback INTEGER NOT NULL,created_at TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS mi_account ON mi_attempts(account,created_at);
            ''')
            if db.execute('SELECT version FROM mi_schema').fetchone()[0] != 1: raise RuntimeError('unsupported metrics schema')

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path,timeout=30); db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA busy_timeout=30000')
            with db: yield db
        finally: db.close()

    def record(self, event: AttemptRecord) -> None:
        with self._connect() as db:
            db.execute('INSERT INTO mi_attempts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (event.event_id,event.account,event.task_hash,event.provider_id,event.provider_version,event.model_id,event.status,event.latency_ms,event.input_tokens,event.output_tokens,
                        str(event.estimated_cost) if event.estimated_cost is not None else None,event.finish_reason,int(event.fallback),event.created_at))

    def reconcile(self, account: str, event_id: str, input_tokens: int | None, output_tokens: int | None, cost: Decimal | None) -> None:
        with self._connect() as db:
            db.execute('UPDATE mi_attempts SET input_tokens=?,output_tokens=?,estimated_cost=? WHERE account=? AND event_id=?',
                       (input_tokens,output_tokens,str(cost) if cost is not None else None,account,event_id))

    def history(self, account: str) -> list[AttemptRecord]:
        if not isinstance(account,str) or not account.strip(): raise ValueError('account required')
        with self._connect() as db:
            rows = db.execute('SELECT * FROM mi_attempts WHERE account=? ORDER BY rowid', (account,)).fetchall()
            result = []
            for r in rows:
                item = dict(r); item['fallback'] = bool(item['fallback']); item['estimated_cost'] = Decimal(item['estimated_cost']) if item['estimated_cost'] is not None else None
                result.append(AttemptRecord(**item))
            return result

    def mean_success_latency(self, account: str, provider_id: str, model_id: str) -> float | None:
        with self._connect() as db:
            row = db.execute("SELECT AVG(latency_ms) FROM mi_attempts WHERE account=? AND provider_id=? AND model_id=? AND status='ok'", (account,provider_id,model_id)).fetchone()
            return row[0]
