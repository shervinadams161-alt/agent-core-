"""Host-owned authorization policy and input-bound, one-use approvals."""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Mapping, Protocol

from .registry import ToolSpec


@dataclass(frozen=True)
class ToolRule:
    fingerprint: str
    required_capabilities: frozenset[str]
    sensitive: bool = False
    max_timeout: float = 10.0
    max_attempts: int = 1
    safe_to_retry: bool = False
    max_input_bytes: int = 65536
    max_output_bytes: int = 65536
    require_isolation: bool = True
    max_memory_bytes: int | None = None
    max_cpu_seconds: int | None = None

    def __post_init__(self):
        import math
        if (not isinstance(self.fingerprint, str) or len(self.fingerprint) != 64 or
            not isinstance(self.required_capabilities, frozenset) or
            not all(isinstance(x, str) and x for x in self.required_capabilities) or
            not isinstance(self.sensitive, bool) or not isinstance(self.safe_to_retry, bool) or not isinstance(self.require_isolation, bool) or
            any(x is not None and (not isinstance(x, int) or isinstance(x, bool) or x < 1) for x in (self.max_memory_bytes, self.max_cpu_seconds)) or
            not isinstance(self.max_timeout, (int, float)) or isinstance(self.max_timeout, bool) or
            not math.isfinite(self.max_timeout) or self.max_timeout <= 0 or
            not isinstance(self.max_attempts, int) or isinstance(self.max_attempts, bool) or not 1 <= self.max_attempts <= 10 or
            any(not isinstance(x, int) or isinstance(x, bool) or x < 1 for x in (self.max_input_bytes, self.max_output_bytes))):
            raise ValueError('invalid tool rule')


@dataclass(frozen=True)
class AuthorizationRequest:
    principal: str
    spec: ToolSpec
    input_digest: str
    approval: str | None = None


class Governance(Protocol):
    def authorize(self, request: AuthorizationRequest) -> ToolRule | None:
        """Return a trusted execution policy or deny. Must validate approvals itself."""
        ...


class ApprovalStore:
    """Reference one-use approval authority; mint only from a trusted host workflow."""
    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._tokens: dict[str, tuple[str, str, str, float]] = {}

    def issue(self, principal: str, fingerprint: str, input_digest: str, *, ttl: float = 60) -> str:
        import math
        if not principal or not fingerprint or not input_digest or not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or not math.isfinite(ttl) or ttl <= 0: raise ValueError('invalid approval')
        token = secrets.token_urlsafe(32)
        key = hashlib.sha256(token.encode()).hexdigest()
        with self._lock: self._tokens[key] = (principal, fingerprint, input_digest, self._clock() + ttl)
        return token

    def consume(self, token: str | None, principal: str, fingerprint: str, input_digest: str) -> bool:
        if not isinstance(token, str): return False
        key = hashlib.sha256(token.encode()).hexdigest()
        with self._lock:
            item = self._tokens.get(key)
            if item is None or item[0:3] != (principal, fingerprint, input_digest) or item[3] <= self._clock(): return False
            del self._tokens[key]
            return True


class PolicyGovernance:
    """Deny by default. Profiles and rules are supplied only by the trusted host."""
    def __init__(self, profiles: Mapping[str, frozenset[str]], rules: Mapping[tuple[str, str], ToolRule],
                 approvals: ApprovalStore | None = None):
        if not all(isinstance(p, str) and p and isinstance(caps, frozenset) and
                   all(isinstance(c, str) and c for c in caps) for p, caps in profiles.items()):
            raise ValueError('invalid profiles')
        if not all(isinstance(k, tuple) and len(k) == 2 and isinstance(r, ToolRule) for k, r in rules.items()): raise ValueError('invalid rules')
        self._profiles = dict(profiles); self._rules = dict(rules); self._approvals = approvals

    def authorize(self, request: AuthorizationRequest) -> ToolRule | None:
        spec = request.spec
        rule = self._rules.get((spec.name, spec.version))
        caps = self._profiles.get(request.principal)
        if rule is None or caps is None or rule.fingerprint != spec.fingerprint(): return None
        # Trusted rule and manifest must agree exactly; a description cannot grant permissions.
        if rule.required_capabilities != frozenset(spec.capabilities) or not rule.required_capabilities.issubset(caps): return None
        if rule.sensitive and (self._approvals is None or not self._approvals.consume(request.approval, request.principal, rule.fingerprint, request.input_digest)): return None
        return rule
