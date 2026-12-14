"""Policy-gated execution orchestration with bounded retries and idempotency."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from .contracts import ContractError, json_bytes, validate
from .governance import AuthorizationRequest, Governance, ToolRule
from .registry import ToolRegistry
from .runtime import RuntimeAdapter, RuntimeResult


@dataclass(frozen=True)
class ExecutionResult:
    status: str
    output: Any = None
    attempts: int = 0


@dataclass(frozen=True)
class AuditEvent:
    request_id: str
    principal: str
    tool: str
    version: str
    stage: str
    status: str
    attempts: int


class AuditSink(Protocol):
    def record(self, event: AuditEvent) -> None: ...


class InMemoryAuditSink:
    def __init__(self): self._lock = threading.Lock(); self._events: list[AuditEvent] = []
    def record(self, event: AuditEvent) -> None:
        with self._lock: self._events.append(event)
    def events(self) -> list[AuditEvent]:
        with self._lock: return list(self._events)


class _Entry:
    def __init__(self, digest: str):
        self.digest = digest; self.event = threading.Event(); self.result: ExecutionResult | None = None


class IdempotencyStore(Protocol):
    def begin(self, scope: tuple[str, str, str, str], digest: str) -> tuple[bool, Any]: ...
    def wait(self, handle: Any, timeout: float, cancel: threading.Event) -> ExecutionResult: ...
    def finish(self, handle: Any, result: ExecutionResult) -> None: ...


class InMemoryIdempotencyStore:
    """Atomic per-process deduplication, not durable exactly-once execution."""
    def __init__(self): self._lock = threading.Lock(); self._entries: dict[tuple[str, str, str, str], _Entry] = {}
    def begin(self, scope: tuple[str, str, str, str], digest: str) -> tuple[bool, _Entry]:
        with self._lock:
            entry = self._entries.get(scope)
            if entry:
                if entry.digest != digest: raise ValueError('idempotency conflict')
                return False, entry
            entry = _Entry(digest); self._entries[scope] = entry
            return True, entry
    def wait(self, handle: _Entry, timeout: float, cancel: threading.Event) -> ExecutionResult:
        deadline = time.monotonic() + timeout
        while not handle.event.is_set():
            if cancel.is_set(): return ExecutionResult('cancelled')
            remaining = deadline - time.monotonic()
            if remaining <= 0: return ExecutionResult('timeout')
            handle.event.wait(min(0.01, remaining))
        return copy.deepcopy(handle.result)
    def finish(self, handle: _Entry, result: ExecutionResult) -> None:
        with self._lock:
            handle.result = copy.deepcopy(result); handle.event.set()


_SENSITIVE_KEY = re.compile(r'(?i)^(?:password|passwd|secret|api[_-]?key|access[_-]?token|authorization|credential|private[_-]?key)$')
_SECRET_VALUE = re.compile(r'(?i)(?:\b(?:password|passwd|secret|api[_-]?key|access[_-]?token)\s*[:=]\s*\S+|\bBearer\s+[A-Za-z0-9._~+/-]{8,}|\bsk-[A-Za-z0-9_-]{16,}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)')


def contains_secret(value: Any) -> bool:
    if isinstance(value, dict): return any((_SENSITIVE_KEY.fullmatch(k) and bool(v)) or contains_secret(v) for k, v in value.items())
    if isinstance(value, list): return any(contains_secret(v) for v in value)
    return isinstance(value, str) and bool(_SECRET_VALUE.search(value))


class ToolEngine:
    def __init__(self, registry: ToolRegistry, governance: Governance, adapters: Mapping[str, RuntimeAdapter],
                 audit: AuditSink, *, idempotency: IdempotencyStore | None = None):
        self.registry, self.governance, self.adapters, self.audit = registry, governance, dict(adapters), audit
        self.idempotency = idempotency or InMemoryIdempotencyStore()

    def health(self) -> dict[str, bool]:
        result = {}
        for name, adapter in self.adapters.items():
            try: result[name] = bool(adapter.healthy())
            except Exception: result[name] = False
        return result

    def execute(self, principal: str, name: str, tool_version: str, payload: Any, *,
                timeout: float = 10.0, max_attempts: int = 1, cancel: threading.Event | None = None,
                idempotency_key: str | None = None, approval: str | None = None) -> ExecutionResult:
        started = time.monotonic(); cancel = cancel or threading.Event(); request_id = str(uuid.uuid4())
        # The principal must be bound to an authenticated identity by the host.
        safe_principal = principal if isinstance(principal, str) and len(principal) <= 200 else ''
        safe_name = name if isinstance(name, str) and len(name) <= 64 else ''
        safe_version = tool_version if isinstance(tool_version, str) and len(tool_version) <= 32 else ''
        def record(stage: str, result: ExecutionResult) -> bool:
            try:
                self.audit.record(AuditEvent(request_id, safe_principal, safe_name, safe_version, stage, result.status, result.attempts))
                return True
            except Exception:
                return False
        def done(result: ExecutionResult) -> ExecutionResult:
            return result if record('finish', result) else ExecutionResult('audit_failure', attempts=result.attempts)
        if not record('start', ExecutionResult('started')): return ExecutionResult('audit_failure')
        if not safe_principal or not safe_name or not safe_version: return done(ExecutionResult('invalid_request'))
        if (not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0 or
            not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or not 1 <= max_attempts <= 10 or
            (idempotency_key is not None and (not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128))):
            return done(ExecutionResult('invalid_request'))
        try:
            spec = self.registry.resolve(name, tool_version)
            if spec is None: return done(ExecutionResult('unavailable'))
            encoded = json_bytes(payload)
            # Global bound prevents untrusted payloads from consuming unlimited policy/adapter work.
            if len(encoded) > 1048576: return done(ExecutionResult('invalid_input'))
            # Validate exactly the immutable bytes that will be sent to the adapter.
            snapshot = json.loads(encoded)
            if contains_secret(snapshot): return done(ExecutionResult('invalid_input'))
            validate(snapshot, spec.input_schema)
            digest = hashlib.sha256(encoded).hexdigest()
            rule = self.governance.authorize(AuthorizationRequest(principal, spec, digest, approval))
            if not isinstance(rule, ToolRule): return done(ExecutionResult('denied'))
            if len(encoded) > rule.max_input_bytes: return done(ExecutionResult('resource_limit'))
            if max_attempts > rule.max_attempts or (max_attempts > 1 and not rule.safe_to_retry): return done(ExecutionResult('denied'))
            adapter = self.adapters.get(spec.adapter)
            if adapter is None or not adapter.healthy(): return done(ExecutionResult('unavailable'))
            if rule.require_isolation and getattr(adapter, 'isolated', False) is not True: return done(ExecutionResult('unavailable'))
            required_resources = {'wall_time', 'input_bytes', 'output_bytes'}
            if rule.max_memory_bytes is not None: required_resources.add('memory')
            if rule.max_cpu_seconds is not None: required_resources.add('cpu')
            if not required_resources.issubset(getattr(adapter, 'supported_resources', frozenset())): return done(ExecutionResult('unavailable'))
        except ContractError:
            return done(ExecutionResult('invalid_input'))
        except Exception:
            return done(ExecutionResult('governance_failure'))
        deadline = started + min(timeout, rule.max_timeout)
        if cancel.is_set(): return done(ExecutionResult('cancelled'))
        if time.monotonic() >= deadline: return done(ExecutionResult('timeout'))
        entry = None
        if idempotency_key is not None:
            key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest()
            scope = (principal, name, tool_version, key_hash)
            request_hash = hashlib.sha256((spec.fingerprint() + ':' + digest).encode()).hexdigest()
            try:
                leader, entry = self.idempotency.begin(scope, request_hash)
                if not leader:
                    return done(self.idempotency.wait(entry, max(0, deadline - time.monotonic()), cancel))
            except ValueError: return done(ExecutionResult('idempotency_conflict'))
            except Exception: return done(ExecutionResult('idempotency_failure'))
        result = ExecutionResult('runtime_failure')
        try:
            for attempt in range(1, max_attempts + 1):
                if cancel.is_set(): result = ExecutionResult('cancelled', attempts=attempt - 1); break
                remaining = deadline - time.monotonic()
                if remaining <= 0: result = ExecutionResult('timeout', attempts=attempt - 1); break
                if not record('attempt', ExecutionResult('started', attempts=attempt)):
                    result = ExecutionResult('audit_failure', attempts=attempt - 1); break
                try:
                    outcome = adapter.run(spec, encoded, timeout=remaining, cancel=cancel, max_output_bytes=rule.max_output_bytes,
                                          max_memory_bytes=rule.max_memory_bytes, max_cpu_seconds=rule.max_cpu_seconds)
                    if not isinstance(outcome, RuntimeResult): outcome = RuntimeResult('runtime_failure')
                except Exception:
                    outcome = RuntimeResult('runtime_failure')
                if cancel.is_set(): outcome = RuntimeResult('cancelled')
                elif time.monotonic() >= deadline: outcome = RuntimeResult('timeout')
                status = outcome.status if outcome.status in {'ok', 'timeout', 'cancelled', 'tool_failure', 'runtime_failure', 'invalid_output', 'resource_limit', 'unavailable'} else 'runtime_failure'
                if status == 'ok':
                    try:
                        if len(json_bytes(outcome.output)) > rule.max_output_bytes: status = 'resource_limit'
                        else: validate(outcome.output, spec.output_schema)
                    except (ContractError, RecursionError): status = 'invalid_output'
                result = ExecutionResult(status, copy.deepcopy(outcome.output) if status == 'ok' else None, attempt)
                if status not in {'tool_failure', 'runtime_failure'}: break
                # Retries have no implicit delay and require explicit trusted idempotence.
        except Exception:
            result = ExecutionResult('runtime_failure', attempts=result.attempts)
        if entry is not None:
            try: self.idempotency.finish(entry, result)
            except Exception: return done(ExecutionResult('idempotency_failure', attempts=result.attempts))
        return done(result)
