"""Explicit consolidation helpers; these never mutate memories implicitly."""
from __future__ import annotations

from collections import defaultdict
from .models import Layer, Memory, MemoryStore, Summarizer
from .store import _normal, _check_safe


def find_duplicates(store: MemoryStore, owner: str) -> list[list[Memory]]:
    groups: dict[str, list[Memory]] = defaultdict(list)
    for memory in store.list(owner):
        groups[_normal(memory.content)].append(memory)
    return [group for group in groups.values() if len(group) > 1]


def find_conflicts(store: MemoryStore, owner: str) -> list[list[Memory]]:
    groups: dict[tuple[str, str], list[Memory]] = defaultdict(list)
    for memory in store.list(owner, layers=(Layer.SEMANTIC,)):
        subject, predicate = memory.metadata.get('subject'), memory.metadata.get('predicate')
        # Serialize keys so structured metadata remains usable.
        if subject and predicate:
            import json
            groups[(json.dumps(subject, sort_keys=True), json.dumps(predicate, sort_keys=True))].append(memory)
    return [group for group in groups.values() if len({_normal(m.content) for m in group}) > 1]


def summarize(store: MemoryStore, owner: str, ids: list[str], summarizer: Summarizer) -> str:
    if not ids:
        raise ValueError('at least one memory is required')
    memories = [store.get(owner, memory_id) for memory_id in ids]
    if any(m is None for m in memories):
        raise LookupError('memory not found')
    result = summarizer.summarize(memories)  # type: ignore[arg-type]
    if not isinstance(result, str) or not result.strip():
        raise ValueError('summarizer returned an empty result')
    _check_safe(result)
    return result
