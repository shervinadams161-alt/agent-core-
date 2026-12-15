"""Hybrid retrieval with a deterministic local fallback."""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from typing import Sequence

from .models import (
    EmbeddingProvider,
    MemoryRetriever,
    MemoryStore,
    SearchQuery,
    SearchResult,
    timestamp,
    utcnow,
)
from .store import _normal

_TOKEN = re.compile(r"\w+", re.UNICODE)


def _tokens(text: str) -> Counter[str]:
    return Counter(_TOKEN.findall(text.casefold()))


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    # Normalize first so finite provider values cannot overflow or underflow norms.
    left_scale = max(map(abs, left), default=0.0)
    right_scale = max(map(abs, right), default=0.0)
    if not left_scale or not right_scale:
        return 0.0
    a = [value / left_scale for value in left]
    b = [value / right_scale for value in right]
    dot = math.fsum(x * y for x, y in zip(a, b))
    norm = math.sqrt(math.fsum(x * x for x in a)) * math.sqrt(
        math.fsum(y * y for y in b)
    )
    return max(0.0, min(1.0, dot / norm)) if norm else 0.0


def _lexical(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(count * b.get(token, 0) for token, count in a.items())
    return dot / math.sqrt(
        sum(n * n for n in a.values()) * sum(n * n for n in b.values())
    )


def _fallback(text: str) -> list[float]:
    # Stable hashed character trigrams provide approximate subword similarity,
    # not a substitute for a trained embedding model.
    vector = [0.0] * 256
    for token, count in _tokens(text).items():
        word = "^" + token + "$"
        for i in range(max(1, len(word) - 2)):
            gram = word[i : i + 3]
            index = int.from_bytes(
                hashlib.sha256(gram.encode()).digest()[:4], "big"
            ) % len(vector)
            vector[index] += count
    return vector


def _vectors(
    provider: EmbeddingProvider | None, texts: list[str]
) -> tuple[list[list[float]], str]:
    if provider is not None:
        try:
            vectors = [[float(x) for x in v] for v in provider.embed(texts)]
            if (
                len(vectors) != len(texts)
                or not vectors
                or not vectors[0]
                or any(
                    len(v) != len(vectors[0]) or not all(math.isfinite(x) for x in v)
                    for v in vectors
                )
            ):
                raise ValueError("invalid embeddings")
            return vectors, "provider"
        except Exception:
            # Fall back for the entire request so vectors never mix models.
            pass
    return [_fallback(text) for text in texts], "deterministic-fallback"


class HybridRetriever(MemoryRetriever):
    def __init__(
        self,
        store: MemoryStore,
        provider: EmbeddingProvider | None = None,
        *,
        clock=utcnow,
    ):
        self.store, self.provider, self.clock = store, provider, clock

    def search(self, owner: str, query: SearchQuery) -> list[SearchResult]:
        if not isinstance(query.text, str) or not query.text.strip():
            raise ValueError("query text must be nonempty")
        if query.limit < 1 or query.limit > 1000:
            raise ValueError("limit must be between 1 and 1000")
        if query.half_life_seconds is not None and (
            not math.isfinite(query.half_life_seconds) or query.half_life_seconds <= 0
        ):
            raise ValueError("half_life_seconds must be positive and finite")
        as_of = query.as_of or self.clock()
        timestamp(as_of)
        if query.created_after:
            timestamp(query.created_after)
        if query.created_before:
            timestamp(query.created_before)
        memories = [
            m
            for m in self.store.list(owner, layers=query.layers, as_of=as_of)
            if all(
                k in m.metadata and m.metadata[k] == v
                for k, v in query.metadata.items()
            )
            and (not query.created_after or m.created_at >= query.created_after)
            and (not query.created_before or m.created_at <= query.created_before)
        ]
        if not memories:
            return []
        combined = query.text + (" " + query.context if query.context else "")
        vectors, method = _vectors(
            self.provider, [combined] + [m.content for m in memories]
        )
        terms = _tokens(combined)
        results = []
        for m, vector in zip(memories, vectors[1:]):
            lexical = _lexical(terms, _tokens(m.content))
            semantic = _cosine(vectors[0], vector)
            score = 0.5 * lexical + 0.5 * semantic
            if query.half_life_seconds is not None:
                age = max(0.0, (as_of - m.created_at).total_seconds())
                score *= 2 ** (-age / query.half_life_seconds)
            if score > 0:
                results.append(SearchResult(m, score, lexical, semantic, method))
        results.sort(
            key=lambda r: (-r.score, -r.memory.created_at.timestamp(), r.memory.id)
        )
        if query.deduplicate:
            seen: set[str] = set()
            unique = []
            for result in results:
                key = _normal(result.memory.content)
                if key not in seen:
                    seen.add(key)
                    unique.append(result)
            results = unique
        return results[: query.limit]
