"""SQLite checkpoints and explicit local coordinator locking."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Protocol

from agent_tools import json_bytes, validate
from .spec import Workflow, asdict_workflow, validate_workflow, workflow_from_dict

_RUN_TRANSITIONS = {
    'created': {'running', 'cancelled'}, 'running': {'waiting', 'blocked', 'succeeded', 'partial', 'failed', 'cancelled'},
    'waiting': {'running', 'cancelled'}, 'blocked': {'running', 'cancelled'},
    'succeeded': set(), 'partial': set(), 'failed': set(), 'cancelled': set(),
}
_STEP_TRANSITIONS = {
    'pending': {'running', 'waiting', 'skipped', 'cancelled', 'failed'},
    'running': {'pending', 'succeeded', 'failed', 'interrupted', 'cancelled', 'waiting'},
    'waiting': {'succeeded', 'failed', 'cancelled'},
    'interrupted': {'pending', 'failed', 'cancelled'},
    'succeeded': set(), 'failed': set(), 'skipped': set(), 'cancelled': set(),
}


class CancellationRequested(Exception):
    pass


def _now() -> str: return datetime.now(timezone.utc).isoformat(timespec='microseconds')
def _dump(value: Any) -> str: return json_bytes(value).decode('ascii')
def _owner(owner: str) -> str:
    if not isinstance(owner, str) or not owner.strip(): raise ValueError('owner required')
    return owner


class WorkflowStore(Protocol):
    """Coordinator-facing persistence interface; implementations must make transitions atomic."""
    def coordinator(self) -> Any: ...
    def create(self, owner: str, workflow: Workflow, inputs: Any, *, idempotency_key: str | None = None) -> str: ...
    def get_run(self, owner: str, run_id: str) -> dict[str, Any] | None: ...
    def steps(self, owner: str, run_id: str) -> list[dict[str, Any]]: ...
    def history(self, owner: str, run_id: str) -> list[dict[str, Any]]: ...
    def transition_run(self, owner: str, run_id: str, new: str, **kwargs: Any) -> None: ...
    def transition_step(self, owner: str, run_id: str, name: str, new: str, **kwargs: Any) -> None: ...
    def request_cancel(self, owner: str, run_id: str) -> None: ...
    def approve(self, owner: str, run_id: str, name: str, actor: str, approved: bool) -> None: ...
    def create_child(self, owner: str, run_id: str, name: str, workflow: Workflow, inputs: Any) -> str: ...
    def expand_fanout(self, owner: str, run_id: str, name: str, items: list[Any]) -> None: ...
    def compensation_transition(self, owner: str, run_id: str, name: str, old: str | None, new: str, *, actor: str | None = None) -> None: ...


class SQLiteWorkflowStore:
    def __init__(self, path: str):
        if path == ':memory:': raise ValueError('file-backed SQLite required')
        self.path = os.path.realpath(path)
        with self._connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
              CREATE TABLE IF NOT EXISTS wf_schema(version INTEGER NOT NULL);
              INSERT INTO wf_schema SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM wf_schema);
              CREATE TABLE IF NOT EXISTS wf_runs(
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, definition TEXT NOT NULL, inputs TEXT NOT NULL,
                output TEXT, state TEXT NOT NULL, cancel_requested INTEGER NOT NULL DEFAULT 0,
                idem_key TEXT, digest TEXT NOT NULL, parent_id TEXT, created_at TEXT NOT NULL,
                UNIQUE(owner, idem_key));
              CREATE TABLE IF NOT EXISTS wf_steps(
                run_id TEXT NOT NULL, name TEXT NOT NULL, state TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
                input TEXT, output TEXT, error TEXT, child_id TEXT, parent_step TEXT, ordinal INTEGER,
                compensation_state TEXT, PRIMARY KEY(run_id, name));
              CREATE TABLE IF NOT EXISTS wf_history(
                seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, owner TEXT NOT NULL,
                step TEXT, action TEXT NOT NULL, state TEXT, at TEXT NOT NULL, actor TEXT);
              CREATE INDEX IF NOT EXISTS wf_history_run ON wf_history(owner,run_id,seq);
            ''')
            if db.execute('SELECT version FROM wf_schema').fetchone()[0] != 1: raise RuntimeError('unsupported workflow schema')

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30); db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA busy_timeout=30000')
            with db: yield db
        finally: db.close()

    @contextmanager
    def coordinator(self) -> Iterator[None]:
        # Single coordinator per database on one host. The OS releases this on process death.
        with open(self.path + '.workflow.lock', 'a+b') as lock:
            try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc: raise RuntimeError('workflow coordinator busy') from exc
            try: yield
            finally: fcntl.flock(lock, fcntl.LOCK_UN)

    @staticmethod
    def _log(db, owner, run_id, step, action, state, actor=None):
        db.execute('INSERT INTO wf_history(run_id,owner,step,action,state,at,actor) VALUES (?,?,?,?,?,?,?)',
                   (run_id, owner, step, action, state, _now(), actor))

    @staticmethod
    def _run(db, owner, run_id):
        row = db.execute('SELECT * FROM wf_runs WHERE owner=? AND id=?', (_owner(owner), run_id)).fetchone()
        if row is None: raise LookupError('workflow run not found')
        return row

    def _insert_run(self, db, owner, workflow, inputs, run_id, idem_key, digest, parent_id=None):
        db.execute('INSERT INTO wf_runs(id,owner,definition,inputs,state,idem_key,digest,parent_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                   (run_id, owner, _dump(asdict_workflow(workflow)), _dump(inputs), 'created', idem_key, digest, parent_id, _now()))
        db.executemany('INSERT INTO wf_steps(run_id,name,state) VALUES(?,?,?)', [(run_id, s.name, 'pending') for s in workflow.steps])
        self._log(db, owner, run_id, None, 'create', 'created')

    def create(self, owner: str, workflow: Workflow, inputs: Any, *, idempotency_key: str | None = None) -> str:
        owner = _owner(owner); validate_workflow(workflow); validate(inputs, workflow.input_schema)
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128): raise ValueError('invalid idempotency key')
        digest = hashlib.sha256(_dump({'workflow': asdict_workflow(workflow), 'inputs': inputs}).encode()).hexdigest()
        key = hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if key:
                existing = db.execute('SELECT id,digest FROM wf_runs WHERE owner=? AND idem_key=?', (owner, key)).fetchone()
                if existing:
                    if existing['digest'] != digest: raise ValueError('idempotency conflict')
                    return existing['id']
            run_id = str(uuid.uuid4()); self._insert_run(db, owner, workflow, inputs, run_id, key, digest)
            return run_id

    def get_run(self, owner: str, run_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute('SELECT * FROM wf_runs WHERE owner=? AND id=?', (_owner(owner), run_id)).fetchone()
            if not row: return None
            result = dict(row)
            for key in ('definition', 'inputs', 'output'):
                result[key] = json.loads(result[key]) if result[key] is not None else None
            result.pop('idem_key'); result.pop('digest')
            return result

    def steps(self, owner: str, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            self._run(db, owner, run_id)
            rows = db.execute('SELECT * FROM wf_steps WHERE run_id=? ORDER BY rowid', (run_id,)).fetchall()
            result = [dict(row) for row in rows]
            for item in result:
                for key in ('input', 'output'):
                    item[key] = json.loads(item[key]) if item[key] is not None else None
            return result

    def history(self, owner: str, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            self._run(db, owner, run_id)
            return [dict(row) for row in db.execute('SELECT seq,step,action,state,at,actor FROM wf_history WHERE run_id=? AND owner=? ORDER BY seq', (run_id, owner))]

    def transition_run(self, owner: str, run_id: str, new: str, *, output: Any = None) -> None:
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE'); row = self._run(db, owner, run_id)
            if new not in _RUN_TRANSITIONS[row['state']]: raise ValueError('invalid workflow transition')
            if row['cancel_requested'] and new in {'succeeded', 'partial', 'failed'}: raise CancellationRequested()
            db.execute('UPDATE wf_runs SET state=?,output=? WHERE owner=? AND id=?', (new, _dump(output) if output is not None else None, owner, run_id))
            self._log(db, owner, run_id, None, 'transition', new)

    def transition_step(self, owner: str, run_id: str, name: str, new: str, *, input: Any = None,
                        output: Any = None, error: str | None = None, increment_attempt: bool = False,
                        actor: str | None = None) -> None:
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE'); run = self._run(db, owner, run_id)
            row = db.execute('SELECT * FROM wf_steps WHERE run_id=? AND name=?', (run_id, name)).fetchone()
            if row is None or new not in _STEP_TRANSITIONS[row['state']]: raise ValueError('invalid step transition')
            if row['state'] == 'pending' and new in {'running', 'waiting'} and run['cancel_requested']:
                raise CancellationRequested()
            db.execute('UPDATE wf_steps SET state=?, input=COALESCE(?,input),output=?,error=?,attempt=attempt+? WHERE run_id=? AND name=?',
                       (new, _dump(input) if input is not None else None, _dump(output) if output is not None else None, error, int(increment_attempt), run_id, name))
            self._log(db, owner, run_id, name, 'transition', new, actor)

    def request_cancel(self, owner: str, run_id: str) -> None:
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE'); row = self._run(db, owner, run_id)
            if row['state'] in {'succeeded','partial','failed','cancelled'}: raise ValueError('run is terminal')
            db.execute('UPDATE wf_runs SET cancel_requested=1 WHERE owner=? AND id=?', (owner, run_id))
            self._log(db, owner, run_id, None, 'cancel_requested', row['state'])

    def approve(self, owner: str, run_id: str, name: str, actor: str, approved: bool) -> None:
        if not isinstance(actor, str) or not actor.strip() or not isinstance(approved, bool): raise ValueError('authenticated actor and decision required')
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE'); row = self._run(db, owner, run_id)
            if row['cancel_requested']: raise ValueError('run is cancelling')
            workflow = workflow_from_dict(json.loads(row['definition']))
            spec = next((s for s in workflow.steps if s.name == name and s.kind == 'approval'), None)
            current = db.execute('SELECT state FROM wf_steps WHERE run_id=? AND name=?', (run_id, name)).fetchone()
            if spec is None or current is None or current['state'] != 'waiting': raise ValueError('approval gate not waiting')
            result = {'approved': True} if approved else None
            if approved: validate(result, spec.output_schema)
            state = 'succeeded' if approved else 'failed'
            db.execute('UPDATE wf_steps SET state=?,output=?,error=? WHERE run_id=? AND name=?',
                       (state, _dump(result) if approved else None, None if approved else 'rejected', run_id, name))
            self._log(db, owner, run_id, name, 'approved' if approved else 'rejected', state, actor)

    def create_child(self, owner: str, run_id: str, name: str, workflow: Workflow, inputs: Any) -> str:
        validate_workflow(workflow); validate(inputs, workflow.input_schema)
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE'); run = self._run(db, owner, run_id)
            row = db.execute('SELECT * FROM wf_steps WHERE run_id=? AND name=?', (run_id,name)).fetchone()
            if not row or row['state'] != 'pending': raise ValueError('invalid nested transition')
            if run['cancel_requested']: raise CancellationRequested()
            child = str(uuid.uuid4()); digest = hashlib.sha256(_dump(inputs).encode()).hexdigest()
            self._insert_run(db, owner, workflow, inputs, child, None, digest, run_id)
            db.execute('UPDATE wf_steps SET state=?,input=?,child_id=? WHERE run_id=? AND name=?', ('waiting', _dump(inputs), child, run_id, name))
            self._log(db, owner, run_id, name, 'nested_started', 'waiting')
            return child

    def expand_fanout(self, owner: str, run_id: str, name: str, items: list[Any]) -> None:
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE'); run = self._run(db, owner, run_id)
            row = db.execute('SELECT state FROM wf_steps WHERE run_id=? AND name=?', (run_id,name)).fetchone()
            if not row or row['state'] != 'pending': raise ValueError('invalid fanout transition')
            if run['cancel_requested']: raise CancellationRequested()
            db.execute('UPDATE wf_steps SET state=?,input=? WHERE run_id=? AND name=?', ('waiting', _dump(items), run_id, name))
            for i, item in enumerate(items):
                db.execute('INSERT INTO wf_steps(run_id,name,state,input,parent_step,ordinal) VALUES(?,?,?,?,?,?)',
                           (run_id, f'{name}#{i:06}', 'pending', _dump({'item': item}), name, i))
            self._log(db, owner, run_id, name, 'fanout_expanded', 'waiting')

    def compensation_transition(self, owner: str, run_id: str, name: str, old: str | None, new: str, *, actor: str | None = None) -> None:
        allowed = {None: {'running'}, 'running': {'succeeded', 'failed', 'interrupted'}, 'interrupted': {'running'}, 'failed': {'running'}, 'succeeded': set()}
        if new not in allowed.get(old, set()): raise ValueError('invalid compensation transition')
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE'); self._run(db, owner, run_id)
            row = db.execute('SELECT state,compensation_state FROM wf_steps WHERE run_id=? AND name=?', (run_id,name)).fetchone()
            if not row or row['state'] != 'succeeded' or row['compensation_state'] != old: raise ValueError('invalid compensation state')
            db.execute('UPDATE wf_steps SET compensation_state=? WHERE run_id=? AND name=?', (new, run_id, name))
            self._log(db, owner, run_id, name, 'compensation', new, actor)
