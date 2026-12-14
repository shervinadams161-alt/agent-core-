"""Bounded, thread-safe, per-agent memory (Scope C).

Data is isolated by agent ID. Capacity is global and eviction is true
LRU across all agents, not per namespace. Snapshots preserve global LRU
order and can be persisted as JSON via FileStore.
"""

from __future__ import annotations

import threading
from collections import OrderedDict

from agent_core.errors import ValidationError
from agent_core.security import validate_identifier, validate_input


class MemoryManager:
    def __init__(self, max_entries: int = 10_000):
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ValidationError("max_entries must be a positive integer")
        self._max = max_entries
        self._lock = threading.Lock()
        self._store: dict[str, OrderedDict[str, str]] = {}
        # Oldest (least recently used) to newest entry, globally.
        self._order: OrderedDict[tuple[str, str], None] = OrderedDict()

    @staticmethod
    def _validate_agent_id(agent_id: str) -> str:
        return validate_identifier(agent_id, field="agent_id")

    def store(self, agent_id: str, key: str, value: str) -> None:
        self._validate_agent_id(agent_id)
        validate_input(key, field="key", max_len=1024)
        validate_input(value, field="value", max_len=100_000)
        if not key:
            raise ValidationError("key must not be empty")
        ident = (agent_id, key)
        with self._lock:
            ns = self._store.setdefault(agent_id, OrderedDict())
            ns[key] = value
            ns.move_to_end(key)
            self._order[ident] = None
            self._order.move_to_end(ident)
            while len(self._order) > self._max:
                oldest_agent, oldest_key = self._order.popitem(last=False)[0]
                oldest_ns = self._store[oldest_agent]
                del oldest_ns[oldest_key]
                if not oldest_ns:
                    del self._store[oldest_agent]

    def recall(self, agent_id: str, key: str) -> str | None:
        self._validate_agent_id(agent_id)
        validate_input(key, field="key", max_len=1024)
        with self._lock:
            ns = self._store.get(agent_id)
            if ns is None or key not in ns:
                return None
            value = ns[key]
            ident = (agent_id, key)
            ns.move_to_end(key)
            self._order.move_to_end(ident)
            return value

    def recall_all(self, agent_id: str) -> dict[str, str]:
        self._validate_agent_id(agent_id)
        with self._lock:
            ns = self._store.get(agent_id)
            return dict(ns) if ns else {}

    def delete(self, agent_id: str, key: str) -> bool:
        self._validate_agent_id(agent_id)
        validate_input(key, field="key", max_len=1024)
        with self._lock:
            ns = self._store.get(agent_id)
            if ns is None or key not in ns:
                return False
            del ns[key]
            self._order.pop((agent_id, key), None)
            if not ns:
                del self._store[agent_id]
            return True

    def clear(self, agent_id: str) -> int:
        self._validate_agent_id(agent_id)
        with self._lock:
            ns = self._store.pop(agent_id, None)
            if not ns:
                return 0
            for key in ns:
                self._order.pop((agent_id, key), None)
            return len(ns)

    def count(self, agent_id: str | None = None) -> int:
        if agent_id is not None:
            self._validate_agent_id(agent_id)
        with self._lock:
            if agent_id is not None:
                return len(self._store.get(agent_id, {}))
            return len(self._order)

    def snapshot(self) -> dict:
        """Return a versioned JSON-compatible snapshot preserving LRU order."""
        with self._lock:
            entries = [
                {"agent_id": aid, "key": key, "value": self._store[aid][key]}
                for aid, key in self._order
            ]
        return {"version": 1, "entries": entries}

    def restore(self, data: dict) -> None:
        """Atomically replace memory from a versioned or legacy snapshot.

        Invalid snapshots leave the existing store untouched. If a snapshot
        exceeds capacity, the oldest entries are discarded after full
        validation, preserving the newest LRU entries.
        """
        if not isinstance(data, dict):
            raise ValidationError("snapshot must be a dict")

        if type(data.get("version")) is int and data.get("version") == 1 and isinstance(data.get("entries"), list):
            raw_entries = data["entries"]
        elif "version" not in data and "entries" not in data:
            # Compatibility with the earlier nested {agent: {key: value}}
            # representation; insertion order is used as recovered LRU order.
            raw_entries = []
            for aid, values in data.items():
                if not isinstance(values, dict):
                    raise ValidationError(f"snapshot[{aid!r}] must be a dict")
                for key, value in values.items():
                    raw_entries.append({"agent_id": aid, "key": key, "value": value})
        else:
            raise ValidationError("snapshot must have version=1 and an entries list")

        validated: list[tuple[str, str, str]] = []
        seen: set[tuple[str, str]] = set()
        for index, entry in enumerate(raw_entries):
            if not isinstance(entry, dict) or set(entry) != {"agent_id", "key", "value"}:
                raise ValidationError(f"snapshot entry {index} must contain agent_id, key, and value")
            aid = self._validate_agent_id(entry["agent_id"])
            key = entry["key"]
            value = entry["value"]
            validate_input(key, field="key", max_len=1024)
            validate_input(value, field="value", max_len=100_000)
            if not key:
                raise ValidationError("snapshot key must not be empty")
            ident = (aid, key)
            if ident in seen:
                raise ValidationError(f"duplicate memory entry {aid!r}/{key!r}")
            seen.add(ident)
            validated.append((aid, key, value))

        validated = validated[-self._max :]
        new_store: dict[str, OrderedDict[str, str]] = {}
        new_order: OrderedDict[tuple[str, str], None] = OrderedDict()
        for aid, key, value in validated:
            new_store.setdefault(aid, OrderedDict())[key] = value
            new_order[(aid, key)] = None

        with self._lock:
            self._store = new_store
            self._order = new_order
