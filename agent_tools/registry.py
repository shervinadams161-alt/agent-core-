"""Versioned declarative registry; no module imports or executable registration."""
from __future__ import annotations

import copy
import hashlib
import re
import threading
from dataclasses import dataclass, field, asdict
from typing import Any, Mapping

from .contracts import ContractError, compatible, json_bytes, validate_schema, version

_NAME = re.compile(r'^[a-z][a-z0-9_.-]{0,63}$')


@dataclass(frozen=True)
class ToolSpec:
    name: str
    version: str
    description: str
    category: str
    capabilities: tuple[str, ...]
    input_schema: Mapping[str, Any]
    output_schema: Mapping[str, Any]
    adapter: str
    dependencies: Mapping[str, str] = field(default_factory=dict)
    core_compatibility: str = '>=1.0.0,<2.0.0'

    def fingerprint(self) -> str:
        data = asdict(self)
        data['capabilities'] = list(self.capabilities)
        return hashlib.sha256(json_bytes(data)).hexdigest()


def _validate_spec(spec: ToolSpec) -> None:
    if not isinstance(spec, ToolSpec): raise ContractError('invalid spec')
    for item in (spec.name, spec.category, spec.adapter):
        if not isinstance(item, str) or not _NAME.fullmatch(item): raise ContractError('invalid identifier')
    version(spec.version); compatible('1.0.0', spec.core_compatibility)
    if not isinstance(spec.description, str) or len(spec.description) > 2000: raise ContractError('invalid description')
    if not isinstance(spec.capabilities, tuple) or len(set(spec.capabilities)) != len(spec.capabilities) or not all(isinstance(c, str) and _NAME.fullmatch(c) for c in spec.capabilities): raise ContractError('invalid capabilities')
    validate_schema(spec.input_schema); validate_schema(spec.output_schema)
    if not isinstance(spec.dependencies, dict): raise ContractError('invalid dependencies')
    for name, constraint in spec.dependencies.items():
        if not isinstance(name, str) or not _NAME.fullmatch(name): raise ContractError('invalid dependency')
        compatible('1.0.0', constraint)
    data = asdict(spec); data['capabilities'] = list(spec.capabilities)
    json_bytes(data)


class ToolRegistry:
    def __init__(self, core_version: str = '1.0.0'):
        version(core_version)
        self.core_version = core_version
        self._specs: dict[tuple[str, str], ToolSpec] = {}
        self._enabled: set[tuple[str, str]] = set()
        self._lock = threading.RLock()

    def register(self, spec: ToolSpec) -> None:
        _validate_spec(spec)
        spec = copy.deepcopy(spec); key = (spec.name, spec.version)
        with self._lock:
            if key in self._specs: raise ValueError('tool version already registered')
            self._specs[key] = spec
            self._enabled.add(key)

    def set_enabled(self, name: str, tool_version: str, enabled: bool) -> None:
        if not isinstance(enabled, bool): raise ValueError('enabled must be boolean')
        key = (name, tool_version)
        with self._lock:
            if key not in self._specs: raise KeyError(key)
            if enabled: self._enabled.add(key)
            else: self._enabled.discard(key)

    def unregister(self, name: str, tool_version: str) -> None:
        key = (name, tool_version)
        with self._lock:
            if key not in self._specs: raise KeyError(key)
            del self._specs[key]; self._enabled.discard(key)

    def get(self, name: str, tool_version: str) -> ToolSpec | None:
        with self._lock:
            spec = self._specs.get((name, tool_version))
            return copy.deepcopy(spec) if spec else None

    def _available(self, key: tuple[str, str], path: frozenset[tuple[str, str]]) -> bool:
        spec = self._specs.get(key)
        if spec is None or key not in self._enabled or key in path or not compatible(self.core_version, spec.core_compatibility): return False
        for dep, constraint in spec.dependencies.items():
            matches = [k for k in self._specs if k[0] == dep and compatible(k[1], constraint)]
            if not any(self._available(k, path | {key}) for k in matches): return False
        return True

    def resolve(self, name: str, tool_version: str) -> ToolSpec | None:
        """Atomically check lifecycle/dependencies and return a detached snapshot."""
        key = (name, tool_version)
        with self._lock:
            return copy.deepcopy(self._specs[key]) if self._available(key, frozenset()) else None

    def available(self, name: str, tool_version: str) -> bool:
        with self._lock: return self._available((name, tool_version), frozenset())

    def discover(self, *, capability: str | None = None, category: str | None = None,
                 version_constraint: str | None = None, available_only: bool = True) -> list[ToolSpec]:
        if version_constraint is not None: compatible('1.0.0', version_constraint)
        with self._lock:
            result = [copy.deepcopy(s) for k, s in self._specs.items()
                      if (capability is None or capability in s.capabilities)
                      and (category is None or category == s.category)
                      and (version_constraint is None or compatible(s.version, version_constraint))
                      and (not available_only or self._available(k, frozenset()))]
        return sorted(result, key=lambda s: (s.name, version(s.version)))
