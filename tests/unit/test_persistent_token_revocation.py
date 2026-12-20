from __future__ import annotations

import hashlib

import pytest

from agent_core.errors import PermissionDeniedError
from agent_core.permissions.identity import TokenAuthority
from agent_core.permissions.revocation import SqliteRevocationStore
from agent_core.persistence.database import SqliteDatabase
from agent_core.persistence.migrations import apply_migrations


def _database(path: str) -> SqliteDatabase:
    db = SqliteDatabase(path)
    apply_migrations(db)
    return db


def test_revocation_is_persistent_across_authority_instances(tmp_path) -> None:
    path = str(tmp_path / "tokens.db")
    first_db = _database(path)
    second_db = _database(path)
    try:
        first = TokenAuthority(
            "persistent-test-signing-key", revocation_store=SqliteRevocationStore(first_db)
        )
        second = TokenAuthority(
            "persistent-test-signing-key", revocation_store=SqliteRevocationStore(second_db)
        )
        token = first.issue("agent-1", ttl_seconds=3600)
        identity = first.verify(token)

        first.revoke(identity.token_id)

        with pytest.raises(PermissionDeniedError, match="revoked"):
            second.verify(token)

        row = first_db.query_one("SELECT token_hash FROM revoked_tokens")
        assert row is not None
        assert row["token_hash"] == hashlib.sha256(identity.token_id.encode()).hexdigest()
        assert token not in str(row["token_hash"])
    finally:
        first_db.close()
        second_db.close()


def test_revocation_store_fails_closed_when_database_is_unavailable(tmp_path) -> None:
    db = _database(str(tmp_path / "tokens.db"))
    authority = TokenAuthority(
        "persistent-test-signing-key", revocation_store=SqliteRevocationStore(db)
    )
    token = authority.issue("agent-1")
    db.close()

    with pytest.raises(PermissionDeniedError, match="failing closed"):
        authority.verify(token)
