"""Per-agent scoped identity and HMAC-SHA256 token authority with revocation."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from ..errors import PermissionDeniedError
from .revocation import RevocationStore


@dataclass(frozen=True, slots=True)
class AgentIdentity:
    agent_id: str
    scopes: frozenset[str]
    issued_at: int
    expires_at: int
    token_id: str = ""

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes


class TokenAuthority:
    """Issues and verifies HMAC-SHA256 scoped per-agent tokens with revocation support."""

    def __init__(
        self,
        signing_key: str,
        *,
        clock: Callable[[], float] = time.time,
        revocation_store: RevocationStore | None = None,
    ) -> None:
        if not signing_key or len(signing_key) < 8:
            raise ValueError("signing_key must be at least 8 characters")
        self._key = signing_key.encode("utf-8")
        self._clock = clock
        self._lock = threading.RLock()
        self._revoked_jtis: set[str] = set()
        self._revocation_store = revocation_store

    def issue(
        self,
        agent_id: str,
        *,
        scopes: tuple[str, ...] | frozenset[str] = ("agent:run",),
        ttl_seconds: int = 3600,
    ) -> str:
        if not agent_id or not isinstance(agent_id, str):
            raise ValueError("agent_id must be a non-empty string")
        now = int(self._clock())
        jti = f"tok_{uuid.uuid4().hex[:16]}"
        clean_scopes = sorted({s for s in scopes if isinstance(s, str) and s.strip() and s != "*"})
        if not clean_scopes:
            raise ValueError("at least one explicit scope is required")
        payload = {
            "jti": jti,
            "sub": agent_id,
            "scopes": clean_scopes,
            "iat": now,
            "exp": now + max(1, ttl_seconds),
        }
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        sig = hmac.new(self._key, body.encode("ascii"), hashlib.sha256).digest()
        sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
        return f"{body}.{sig_b64}"

    @property
    def revocation_store(self) -> RevocationStore | None:
        return self._revocation_store

    def revoke(
        self,
        token_or_jti: str,
        *,
        reason: str = "",
        actor: str = "",
        token_family: str | None = None,
    ) -> bool:
        jti = token_or_jti
        expires_at = None
        if "." in token_or_jti:
            identity = self.verify(token_or_jti)
            jti = identity.token_id
            expires_at = identity.expires_at
        if not jti:
            raise ValueError("token_or_jti must be non-empty")
        if self._revocation_store is not None:
            return self._revocation_store.revoke(
                jti,
                expires_at=expires_at,
                reason=reason,
                actor=actor,
                token_family=token_family,
            )
        with self._lock:
            was_revoked = jti in self._revoked_jtis
            self._revoked_jtis.add(jti)
            return not was_revoked

    def is_revoked(self, jti: str) -> bool:
        if self._revocation_store is not None and self._revocation_store.is_revoked(jti):
            return True
        with self._lock:
            return jti in self._revoked_jtis

    def verify(self, token: str, *, required_scope: str | None = None) -> AgentIdentity:
        if not token or not isinstance(token, str) or "." not in token:
            raise PermissionDeniedError("Invalid agent token format")
        body, sig_b64 = token.split(".", 1)
        if not body or not sig_b64 or "." in sig_b64:
            raise PermissionDeniedError("Invalid agent token format")
        expected_sig = hmac.new(self._key, body.encode("ascii"), hashlib.sha256).digest()
        expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
        if not hmac.compare_digest(sig_b64, expected_b64):
            raise PermissionDeniedError("Invalid agent token signature")
        padded = body + "=" * (-len(body) % 4)
        try:
            payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        except Exception as exc:
            raise PermissionDeniedError("Corrupted agent token payload") from exc
        if not isinstance(payload, dict):
            raise PermissionDeniedError("Malformed agent token payload")
        sub = payload.get("sub")
        iat = payload.get("iat")
        exp = payload.get("exp")
        scopes_raw = payload.get("scopes")
        jti = str(payload.get("jti") or "")
        if (
            not isinstance(sub, str)
            or not sub
            or isinstance(iat, bool)
            or not isinstance(iat, int)
            or isinstance(exp, bool)
            or not isinstance(exp, int)
            or not isinstance(scopes_raw, list)
            or not all(isinstance(s, str) for s in scopes_raw)
        ):
            raise PermissionDeniedError("Malformed agent token claims")
        if jti and self.is_revoked(jti):
            raise PermissionDeniedError("Agent token has been revoked")
        now = int(self._clock())
        if exp < now:
            raise PermissionDeniedError("Agent token has expired")
        identity = AgentIdentity(
            agent_id=sub,
            scopes=frozenset(s for s in scopes_raw if s != "*"),
            issued_at=iat,
            expires_at=exp,
            token_id=jti,
        )
        if required_scope is not None and not identity.has_scope(required_scope):
            raise PermissionDeniedError(
                f"Agent {identity.agent_id!r} lacks required scope {required_scope!r}"
            )
        return identity
