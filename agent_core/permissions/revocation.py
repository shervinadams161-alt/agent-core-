"""Persistent token revocation storage backed by SQLite (schema v25).

Security invariants:
- Plaintext bearer tokens are NEVER stored. Only a SHA-256 hex digest of the
  token ID (``jti``) or token identifier is persisted in ``revoked_tokens``.
- Revocation lookups are authoritative across process restarts and across
  multiple instances sharing the same SQLite database.
- Database errors during revocation checks fail closed (raise
  :class:`PermissionDeniedError`) rather than silently accepting a potentially
  revoked token.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from typing import Any, Protocol

from ..errors import PermissionDeniedError


def hash_token_ref(token_or_jti: str) -> str:
    """Return a deterministic SHA-256 hex digest for a token identifier or JTI."""
    return hashlib.sha256(token_or_jti.encode("utf-8")).hexdigest()


class RevocationStore(Protocol):
    """Protocol for persistent token revocation backends."""

    def revoke(
        self,
        jti_or_ref: str,
        *,
        expires_at: int | None = None,
        token_family: str | None = None,
        reason: str = "",
        actor: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> bool: ...

    def is_revoked(self, jti_or_ref: str) -> bool: ...

    def cleanup_expired(self, *, now: int | None = None) -> int: ...

    def list_revocations(self, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]: ...


class SqliteRevocationStore:
    """SQLite-backed authoritative token revocation store (table ``revoked_tokens``)."""

    def __init__(self, db: Any, *, clock: Callable[[], float] = time.time) -> None:
        self._db = db
        self._clock = clock

    def revoke(
        self,
        jti_or_ref: str,
        *,
        expires_at: int | None = None,
        token_family: str | None = None,
        reason: str = "",
        actor: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Persist a token revocation idempotently.

        Returns ``True`` if a new revocation record was inserted, ``False`` if it
        was already revoked (idempotent).
        """
        if not jti_or_ref or not isinstance(jti_or_ref, str):
            raise ValueError("jti_or_ref must be a non-empty string")
        token_hash = hash_token_ref(jti_or_ref)
        now = int(self._clock())
        clean_meta: dict[str, Any] = {}
        if metadata:
            # Never store raw token/secret fields in metadata.
            for k, v in metadata.items():
                if k.lower() in {"token", "bearer", "secret", "password", "authorization"}:
                    continue
                clean_meta[str(k)] = v
        meta_json = json.dumps(clean_meta, sort_keys=True, separators=(",", ":"))
        with self._db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO revoked_tokens
                    (token_hash, token_family, revoked_at, expires_at, reason, actor, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    token_hash,
                    token_family or None,
                    now,
                    expires_at,
                    reason[:500],
                    actor[:200],
                    meta_json,
                ),
            )
            return bool(cur.rowcount == 1)

    def is_revoked(self, jti_or_ref: str) -> bool:
        """Return ``True`` if revoked. Fails closed on database errors."""
        if not jti_or_ref:
            return False
        token_hash = hash_token_ref(jti_or_ref)
        try:
            row = self._db.query_one(
                "SELECT 1 FROM revoked_tokens WHERE token_hash = ?",
                (token_hash,),
            )
        except Exception as exc:
            raise PermissionDeniedError(
                "Token revocation store unavailable; failing closed"
            ) from exc
        return row is not None

    def cleanup_expired(self, *, now: int | None = None) -> int:
        """Delete revocation rows whose ``expires_at`` is strictly in the past."""
        cutoff = int(self._clock()) if now is None else int(now)
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM revoked_tokens WHERE expires_at IS NOT NULL AND expires_at < ?",
                (cutoff,),
            )
            return int(cur.rowcount or 0)

    def list_revocations(self, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        """Return audit records for revoked tokens without exposing token hashes."""
        lim = max(1, min(int(limit), 500))
        off = max(0, int(offset))
        rows = self._db.query_all(
            """
            SELECT token_family, revoked_at, expires_at, reason, actor, metadata_json
            FROM revoked_tokens
            ORDER BY revoked_at DESC, token_hash ASC
            LIMIT ? OFFSET ?
            """,
            (lim, off),
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            meta_raw = row["metadata_json"] or "{}"
            try:
                meta = json.loads(meta_raw)
            except Exception:
                meta = {}
            out.append(
                {
                    "token_family": row["token_family"],
                    "revoked_at": int(row["revoked_at"]),
                    "expires_at": int(row["expires_at"]) if row["expires_at"] is not None else None,
                    "reason": str(row["reason"] or ""),
                    "actor": str(row["actor"] or ""),
                    "metadata": meta,
                }
            )
        return out


__all__ = [
    "RevocationStore",
    "SqliteRevocationStore",
    "hash_token_ref",
]
