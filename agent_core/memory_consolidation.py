"""Explicit consolidation helpers for duplicate, summary, and layer promotion."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from agent_core.errors import ValidationError
from agent_core.memory_types import ConflictPolicy, MemoryLayer, MemoryRecord


class MemorySummarizer(Protocol):
    """Summary interface; implementations may be deterministic or model-backed."""

    def summarize(self, records: Sequence[MemoryRecord], *, max_chars: int) -> str: ...


class DeterministicMemorySummarizer:
    """Offline summary baseline that preserves unique source sentences in order.

    This deliberately simple adapter is useful for tests and local examples;
    it is not a semantic abstractive summarizer.
    """

    def summarize(self, records: Sequence[MemoryRecord], *, max_chars: int) -> str:
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
            raise ValidationError("max_chars must be a positive integer")
        sentences: list[str] = []
        seen: set[str] = set()
        for record in records:
            for raw_sentence in record.content.splitlines():
                sentence = raw_sentence.strip()
                canonical = " ".join(sentence.casefold().split())
                if canonical and canonical not in seen:
                    seen.add(canonical)
                    sentences.append(sentence)
        joined = " ".join(sentences)
        if len(joined) <= max_chars:
            return joined
        if max_chars <= 3:
            return joined[:max_chars]
        return joined[: max_chars - 3].rstrip() + "..."


@dataclass(frozen=True, slots=True)
class DuplicateGroup:
    """Records with exact or thresholded lexical duplicate content."""

    records: tuple[MemoryRecord, ...]
    similarity: float

    @property
    def record_ids(self) -> tuple[str, ...]:
        return tuple(record.id for record in self.records)


@dataclass(frozen=True, slots=True)
class MemoryFactConflict:
    """Semantic records that assert different objects for one relation."""

    subject: str
    predicate: str
    records: tuple[MemoryRecord, ...]
    objects: tuple[str, ...]


class _MemoryAccess(Protocol):
    def records(self, owner_id: str, *, layer: MemoryLayer | None = None) -> tuple[MemoryRecord, ...]: ...

    def delete_by_id(self, owner_id: str, record_id: str, *, expected_version: int | None = None) -> bool: ...

    def remember(self, owner_id: str, key: str, content: str, **kwargs) -> MemoryRecord: ...

    def promote(self, owner_id: str, record_id: str, to_layer: MemoryLayer, **kwargs) -> MemoryRecord: ...


class MemoryConsolidator:
    """Read-first consolidation operations; destructive cleanup is opt-in."""

    def __init__(self, memory: _MemoryAccess):
        self.memory = memory

    def detect_duplicates(
        self,
        owner_id: str,
        *,
        layer: MemoryLayer | None = None,
        similarity_threshold: float = 1.0,
        max_candidate_pairs: int = 100_000,
    ) -> tuple[DuplicateGroup, ...]:
        if (
            isinstance(similarity_threshold, bool)
            or not isinstance(similarity_threshold, (int, float))
            or not 0 < similarity_threshold <= 1
        ):
            raise ValidationError("similarity_threshold must be in (0, 1]")
        if (
            isinstance(max_candidate_pairs, bool)
            or not isinstance(max_candidate_pairs, int)
            or max_candidate_pairs < 1
        ):
            raise ValidationError("max_candidate_pairs must be a positive integer")
        records = self.memory.records(owner_id, layer=layer)
        if len(records) < 2:
            return ()
        tokens = [set(_tokens(record.content)) for record in records]
        adjacency: dict[int, set[int]] = defaultdict(set)
        similarities: dict[tuple[int, int], float] = {}

        if similarity_threshold >= 1.0:
            buckets: dict[str, list[int]] = defaultdict(list)
            for index, record in enumerate(records):
                canonical = " ".join(record.content.casefold().split())
                if canonical:
                    buckets[hashlib.sha256(canonical.encode("utf-8")).hexdigest()].append(index)
            for indexes in buckets.values():
                if len(indexes) > 1:
                    for left_pos, left in enumerate(indexes):
                        for right in indexes[left_pos + 1 :]:
                            adjacency[left].add(right)
                            adjacency[right].add(left)
                            similarities[(left, right)] = 1.0
        else:
            postings: dict[str, list[int]] = defaultdict(list)
            comparisons = 0
            for index, word_set in enumerate(tokens):
                candidates: set[int] = set()
                for token in word_set:
                    candidates.update(postings[token])
                for other in sorted(candidates):
                    comparisons += 1
                    if comparisons > max_candidate_pairs:
                        raise ValidationError(
                            "near-duplicate comparison limit exceeded; increase the explicit limit or use exact matching"
                        )
                    union = word_set | tokens[other]
                    similarity = len(word_set & tokens[other]) / len(union) if union else 0.0
                    if similarity >= similarity_threshold:
                        adjacency[index].add(other)
                        adjacency[other].add(index)
                        similarities[(other, index)] = similarity
                for token in word_set:
                    postings[token].append(index)

        groups: list[DuplicateGroup] = []
        visited: set[int] = set()
        for start in range(len(records)):
            if start in visited or not adjacency.get(start):
                continue
            stack = [start]
            component: list[int] = []
            while stack:
                current = stack.pop()
                if current in visited:
                    continue
                visited.add(current)
                component.append(current)
                stack.extend(sorted(adjacency.get(current, ()), reverse=True))
            if len(component) < 2:
                continue
            component.sort()
            edge_scores = [
                score
                for (left, right), score in similarities.items()
                if left in component and right in component
            ]
            groups.append(
                DuplicateGroup(
                    records=tuple(records[index] for index in component),
                    similarity=min(edge_scores, default=1.0),
                )
            )
        return tuple(groups)

    def detect_conflicts(self, owner_id: str) -> tuple[MemoryFactConflict, ...]:
        grouped: dict[tuple[str, str], dict[str, list[MemoryRecord]]] = defaultdict(lambda: defaultdict(list))
        for record in self.memory.records(owner_id, layer=MemoryLayer.SEMANTIC):
            for relation in record.relationships:
                key = (relation.subject.casefold(), relation.predicate.casefold())
                grouped[key][relation.object.casefold()].append(record)
        conflicts: list[MemoryFactConflict] = []
        for (subject, predicate), object_map in sorted(grouped.items()):
            if len(object_map) < 2:
                continue
            records = tuple(
                {record.id: record for bucket in object_map.values() for record in bucket}.values()
            )
            objects = tuple(sorted({relation.object for record in records for relation in record.relationships
                                    if relation.subject.casefold() == subject
                                    and relation.predicate.casefold() == predicate}))
            conflicts.append(MemoryFactConflict(subject, predicate, records, objects))
        return tuple(conflicts)

    def consolidate_duplicates(
        self,
        owner_id: str,
        *,
        similarity_threshold: float = 1.0,
        delete_duplicates: bool = False,
        keep: str = "newest",
    ) -> tuple[DuplicateGroup, ...]:
        """Report duplicate groups, optionally deleting all but one record.

        Deletion is deliberately opt-in. The storage layer has no implicit
        merge/delete behavior for similar content.
        """
        if keep not in ("newest", "oldest"):
            raise ValidationError("keep must be 'newest' or 'oldest'")
        groups = self.detect_duplicates(owner_id, similarity_threshold=similarity_threshold)
        if delete_duplicates:
            for group in groups:
                source_order = {record.id: index for index, record in enumerate(group.records)}
                ordered = sorted(
                    group.records,
                    key=lambda record: (record.created_at, source_order[record.id]),
                    reverse=(keep == "newest"),
                )
                for duplicate in ordered[1:]:
                    self.memory.delete_by_id(owner_id, duplicate.id, expected_version=duplicate.version)
        return groups

    def summarize(
        self,
        owner_id: str,
        record_ids: Sequence[str],
        *,
        key: str,
        summarizer: MemorySummarizer,
        target_layer: MemoryLayer = MemoryLayer.LONG_TERM,
        task_id: str | None = None,
        max_chars: int = 2000,
        conflict_policy: ConflictPolicy = ConflictPolicy.REJECT,
    ) -> MemoryRecord:
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
            raise ValidationError("max_chars must be a positive integer")
        if isinstance(record_ids, (str, bytes)) or not isinstance(record_ids, Sequence):
            raise ValidationError("record_ids must be a sequence of memory IDs")
        if not record_ids:
            raise ValidationError("summarize requires at least one source record")
        if any(not isinstance(record_id, str) for record_id in record_ids):
            raise ValidationError("record_ids must contain only strings")
        if len(set(record_ids)) != len(record_ids):
            raise ValidationError("source record ids must be unique")
        records: list[MemoryRecord] = []
        by_id = {record.id: record for record in self.memory.records(owner_id)}
        for record_id in record_ids:
            record = by_id.get(record_id)
            if record is None:
                raise ValidationError(f"source memory not found for owner: {record_id}")
            records.append(record)
        summary = summarizer.summarize(tuple(records), max_chars=max_chars)
        if not isinstance(summary, str) or not summary.strip():
            raise ValidationError("summarizer must return non-empty text")
        if len(summary) > max_chars:
            raise ValidationError("summarizer output exceeds max_chars")
        return self.memory.remember(
            owner_id,
            key,
            summary,
            layer=target_layer,
            task_id=task_id,
            tags=("summary",),
            provenance={
                "source": "memory_consolidation",
                "summarized_from": list(record_ids),
                "summarizer": type(summarizer).__name__,
            },
            conflict_policy=conflict_policy,
        )

    def promote(self, owner_id: str, record_id: str, to_layer: MemoryLayer, **kwargs) -> MemoryRecord:
        return self.memory.promote(owner_id, record_id, to_layer, **kwargs)


def _tokens(text: str) -> tuple[str, ...]:
    import re

    return tuple(re.findall(r"[^\W_]+", text.casefold(), re.UNICODE))


__all__ = [
    "DeterministicMemorySummarizer",
    "DuplicateGroup",
    "MemoryConsolidator",
    "MemoryFactConflict",
    "MemorySummarizer",
]
