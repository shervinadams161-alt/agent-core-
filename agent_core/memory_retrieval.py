"""Hybrid lexical/semantic retrieval and bounded context construction."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from typing import Protocol

from agent_core.errors import ValidationError
from agent_core.memory_audit import MemoryAuditEvent, MemoryAuditSink
from agent_core.memory_storage import MemoryStorage
from agent_core.memory_types import (
    MemoryContext,
    MemoryLayer,
    MemoryQuery,
    MemoryRecord,
    MemorySearchResult,
)

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


class EmbeddingProvider(Protocol):
    """Minimal embedding boundary; implementations may call local or remote models."""

    def embed(self, text: str) -> Sequence[float]: ...


class MemoryRetriever(Protocol):
    """Retrieval contract consumed by memory-aware applications."""

    def retrieve(self, query: MemoryQuery) -> list[MemorySearchResult]: ...


class DeterministicHashEmbedding:
    """Offline deterministic token-hash embedding for tests and demonstrations.

    This is not a learned semantic model. It provides a reproducible vector
    interface without a service dependency; deployments should inject a
    versioned embedding implementation when semantic similarity is required.
    """

    def __init__(self, dimensions: int = 128):
        if isinstance(dimensions, bool) or not isinstance(dimensions, int) or dimensions < 8:
            raise ValidationError("embedding dimensions must be an integer >= 8")
        self.dimensions = dimensions
        self.version = f"hash-v1-{dimensions}"

    def embed(self, text: str) -> tuple[float, ...]:
        if not isinstance(text, str):
            raise ValidationError("embedding input must be a string")
        vector = [0.0] * self.dimensions
        for token in _tokens(text):
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "big") % self.dimensions
            sign = 1.0 if digest[4] & 1 else -1.0
            vector[index] += sign
        norm = math.sqrt(sum(value * value for value in vector))
        if norm:
            vector = [value / norm for value in vector]
        return tuple(vector)


def _tokens(text: str) -> list[str]:
    return [token.casefold() for token in _TOKEN_RE.findall(text)]


def _document(record: MemoryRecord) -> str:
    relationships = tuple(
        f"{relation.subject} {relation.predicate} {relation.object}"
        for relation in record.relationships
    )
    return " ".join((record.key, record.content, *record.tags, *relationships))


def _validated_vector(vector: Sequence[float]) -> tuple[float, ...]:
    if isinstance(vector, (str, bytes)) or not isinstance(vector, Sequence) or not vector:
        raise ValidationError("embedding vectors must be non-empty sequences")
    try:
        values = tuple(float(item) for item in vector)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValidationError("embedding vectors must contain numeric values") from exc
    if any(not math.isfinite(item) for item in values):
        raise ValidationError("embedding vectors must contain finite numbers")
    return values


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    left_values = _validated_vector(left)
    right_values = _validated_vector(right)
    if len(left_values) != len(right_values):
        raise ValidationError("embedding vectors must have the same dimension")
    left_norm = math.sqrt(sum(item * item for item in left_values))
    right_norm = math.sqrt(sum(item * item for item in right_values))
    if left_norm == 0 or right_norm == 0:
        return 0.0
    cosine = sum(a * b for a, b in zip(left_values, right_values, strict=True)) / (left_norm * right_norm)
    # Orthogonal and negatively aligned vectors should not add relevance.
    return max(0.0, min(1.0, cosine))


def _lexical_score(query: str, documents: Sequence[str]) -> list[float]:
    query_tokens = _tokens(query)
    if not query_tokens or not documents:
        return [0.0] * len(documents)
    tokenized = [_tokens(document) for document in documents]
    doc_frequency: dict[str, int] = {}
    for tokens in tokenized:
        for token in set(tokens):
            doc_frequency[token] = doc_frequency.get(token, 0) + 1
    query_unique = tuple(dict.fromkeys(query_tokens))
    n_docs = len(documents)
    weights = {
        token: math.log(1.0 + (n_docs - doc_frequency.get(token, 0) + 0.5) / (doc_frequency.get(token, 0) + 0.5))
        for token in query_unique
    }
    denominator = sum(weights.values()) or 1.0
    normalized_query = " ".join(query_tokens)
    results: list[float] = []
    for raw_document, tokens in zip(documents, tokenized, strict=True):
        counts: dict[str, int] = {}
        for token in tokens:
            counts[token] = counts.get(token, 0) + 1
        matched = sum(
            weights[token] * (1.0 + math.log(counts[token]))
            for token in query_unique
            if counts.get(token, 0)
        )
        score = min(1.0, matched / denominator)
        normalized_doc = " ".join(_tokens(raw_document))
        if normalized_query and normalized_query in normalized_doc:
            score = min(1.0, score + 0.1)
        results.append(score)
    return results


def _normal_content(content: str) -> str:
    return " ".join(content.casefold().split())


class HybridMemoryRetriever:
    """Deterministic owner-scoped ranking with optional semantic embeddings.

    The lexical path always works offline. If the embedding service is missing,
    raises, or returns an invalid vector, the entire query falls back to the
    same deterministic lexical/context/time ranking and records an audit event.
    No error message or query text is written to the audit trail.
    """

    def __init__(
        self,
        storage: MemoryStorage,
        *,
        embedding_provider: EmbeddingProvider | None = None,
        clock=None,
        audit: MemoryAuditSink | None = None,
    ):
        self.storage = storage
        self.embedding_provider = embedding_provider
        self._clock = clock or __import__("time").time
        self._audit = audit

    def _emit(self, operation: str, owner_id: str, *, record_ids: tuple[str, ...] = (), details: dict | None = None) -> None:
        if self._audit is None:
            return
        self._audit.record(
            MemoryAuditEvent(
                operation=operation,
                owner_id=owner_id,
                occurred_at=float(self._clock()),
                record_ids=record_ids,
                details=details or {},
            )
        )

    @staticmethod
    def _matches(record: MemoryRecord, query: MemoryQuery, now: float) -> bool:
        if record.owner_id != query.owner_id:
            return False
        if record.expires_at is not None and record.expires_at <= now:
            return False
        if query.layers and record.layer not in query.layers:
            return False
        if query.tags:
            if query.tags_mode == "all" and not set(query.tags).issubset(record.tags):
                return False
            if query.tags_mode == "any" and not set(query.tags).intersection(record.tags):
                return False
        if query.task_id is not None and record.task_id != query.task_id:
            return False
        if query.source is not None and record.provenance.get("source") != query.source:
            return False
        if query.key_prefix is not None and not record.key.startswith(query.key_prefix):
            return False
        if query.created_after is not None and record.created_at < query.created_after:
            return False
        if query.created_before is not None and record.created_at > query.created_before:
            return False
        return True

    def _semantic_scores(self, query_text: str, records: Sequence[MemoryRecord]) -> list[float] | None:
        provider = self.embedding_provider
        if provider is None:
            return None
        try:
            query_vector = tuple(provider.embed(query_text))
            if not query_vector:
                raise ValidationError("embedding provider returned an empty query vector")
            document_vectors = [tuple(provider.embed(_document(record))) for record in records]
            return [_cosine(query_vector, vector) for vector in document_vectors]
        except Exception as exc:
            self._emit(
                "embedding_fallback",
                records[0].owner_id if records else "unknown",
                details={"error_type": type(exc).__name__, "records_considered": len(records)},
            )
            return None

    def retrieve(self, query: MemoryQuery) -> list[MemorySearchResult]:
        if not isinstance(query, MemoryQuery):
            raise ValidationError("retrieve expects a MemoryQuery")
        now = float(query.now if query.now is not None else self._clock())
        records = [
            record
            for record in self.storage.list_records(query.owner_id)
            if self._matches(record, query, now)
        ]
        if not records:
            self._emit("retrieve", query.owner_id, details={"result_count": 0, "query_hash": hashlib.sha256(query.text.encode()).hexdigest()[:16]})
            return []

        docs = [_document(record) for record in records]
        lexical = _lexical_score(query.text, docs)
        context_scores = _lexical_score(query.context, docs) if query.context.strip() else [0.0] * len(records)
        semantic = self._semantic_scores(query.text or query.context, records)
        recency: list[float] = []
        for record in records:
            if query.half_life_seconds is None:
                recency.append(0.0)
            else:
                age = max(0.0, now - record.updated_at)
                recency.append(2.0 ** (-age / query.half_life_seconds))

        ranked: list[MemorySearchResult] = []
        lexical_weight = query.lexical_weight
        if semantic is None:
            # Keep semantic-only requests useful during an outage by routing
            # the unavailable semantic weight through deterministic lexical
            # relevance rather than returning arbitrary recent records.
            lexical_weight += query.semantic_weight
        relevance_enabled = bool(
            lexical_weight
            or (semantic is not None and query.semantic_weight)
            or (query.context.strip() and query.context_weight)
        )
        for index, record in enumerate(records):
            relevance = lexical[index] * lexical_weight
            if semantic is not None:
                relevance += semantic[index] * query.semantic_weight
            if query.context.strip():
                relevance += context_scores[index] * query.context_weight
            if relevance_enabled and relevance <= 0:
                continue
            active_weights = [(lexical_weight, lexical[index])]
            if semantic is not None:
                active_weights.append((query.semantic_weight, semantic[index]))
            if query.context.strip():
                active_weights.append((query.context_weight, context_scores[index]))
            if query.half_life_seconds is not None:
                active_weights.append((query.recency_weight, recency[index]))
            total = sum(weight for weight, _ in active_weights)
            score = (
                sum(weight * value for weight, value in active_weights) / total
                if total > 0
                else 0.0
            )
            ranked.append(
                MemorySearchResult(
                    record=record,
                    score=score,
                    lexical_score=lexical[index],
                    semantic_score=semantic[index] if semantic is not None else None,
                    context_score=context_scores[index],
                    recency_score=recency[index],
                )
            )
        ranked.sort(key=lambda item: (-item.score, -item.record.updated_at, item.record.id))

        if query.deduplicate:
            deduplicated: list[MemorySearchResult] = []
            positions: dict[str, int] = {}
            for result in ranked:
                normalized = _normal_content(result.record.content)
                if not normalized:
                    deduplicated.append(result)
                    continue
                previous_index = positions.get(normalized)
                if previous_index is None:
                    positions[normalized] = len(deduplicated)
                    deduplicated.append(result)
                else:
                    previous = deduplicated[previous_index]
                    deduplicated[previous_index] = MemorySearchResult(
                        record=previous.record,
                        score=previous.score,
                        lexical_score=previous.lexical_score,
                        semantic_score=previous.semantic_score,
                        context_score=previous.context_score,
                        recency_score=previous.recency_score,
                        duplicate_ids=(*previous.duplicate_ids, result.record.id),
                    )
            ranked = deduplicated

        if query.max_context_chars is not None:
            selected: list[MemorySearchResult] = []
            used = 0
            for item in ranked:
                cost = len(item.record.content)
                if used + cost > query.max_context_chars:
                    continue
                selected.append(item)
                used += cost
                if len(selected) >= query.limit:
                    break
            ranked = selected
        else:
            ranked = ranked[: query.limit]
        self.storage.touch(query.owner_id, [item.record.id for item in ranked])
        query_hash = hashlib.sha256((query.text + "\0" + query.context).encode()).hexdigest()[:16]
        self._emit(
            "retrieve",
            query.owner_id,
            record_ids=tuple(item.record.id for item in ranked),
            details={"result_count": len(ranked), "query_hash": query_hash, "semantic": semantic is not None},
        )
        return ranked

    def build_context(self, query: MemoryQuery, *, max_chars: int = 8000) -> MemoryContext:
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
            raise ValidationError("max_chars must be a positive integer")
        from dataclasses import replace

        budget = min(max_chars, query.max_context_chars or max_chars)
        results = self.retrieve(replace(query, max_context_chars=None))
        chunks: list[str] = []
        included: list[MemoryRecord] = []
        omitted: list[str] = []
        used = 0
        for result in results:
            record = result.record
            chunk = f"[{record.layer.value}:{record.key}] {record.content}"
            separator = "\n\n" if chunks else ""
            cost = len(separator) + len(chunk)
            if used + cost > budget:
                omitted.append(record.id)
                continue
            chunks.append(chunk)
            included.append(record)
            used += cost
        return MemoryContext("\n\n".join(chunks), tuple(included), used, tuple(omitted))


__all__ = [
    "DeterministicHashEmbedding",
    "EmbeddingProvider",
    "HybridMemoryRetriever",
    "MemoryRetriever",
]
