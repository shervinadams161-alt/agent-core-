"""SQLite database handle with connection-scoped transactions.

The interface (:class:`Database`) hides sqlite3 so an alternative backend
(Postgres, an in-memory store for tests) can be swapped in without touching
services.  WAL mode is enabled for durability plus concurrent reads.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol


class Database(Protocol):
    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor: ...

    def executemany(self, sql: str, seq: list[tuple[Any, ...]]) -> sqlite3.Cursor: ...

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None: ...

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]: ...

    def close(self) -> None: ...


class SqliteDatabase:
    """A single shared SQLite connection, guarded by a re-entrant lock.

    A single connection is deliberate for Phase 1: SQLite in WAL mode plus one
    writer avoids ``database is locked`` races entirely, and every service call
    is short.  Horizontal scaling is out of scope (see docs/LIMITATIONS.md).
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._depth = 0
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def executemany(self, sql: str, seq: list[tuple[Any, ...]]) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.executemany(sql, seq)

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a block inside BEGIN IMMEDIATE ... COMMIT, rolling back on error.

        Re-entrant: a nested ``with`` joins the outer transaction (it does not
        open a savepoint), so a failure anywhere inside rolls the whole unit of
        work back.  The connection lock is held for the duration, which keeps
        other threads from writing in the middle of the unit of work.
        """
        with self._lock:
            if self._depth > 0:
                self._depth += 1
                try:
                    yield self._conn
                finally:
                    self._depth -= 1
                return
            self._conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")
            finally:
                self._depth = 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()
