"""Scoped lexical and embedding retrieval with deterministic offline fallback."""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from ..errors import ValidationError
from ..memory.embeddings import (
    DeterministicHashEmbedding,
    EmbeddingProvider,
    cosine_similarity,
)
from .models import KnowledgeIndex, KnowledgeScope, SearchHit, SearchQuery

_WORD_RE = re.compile(r"\w+", re.UNICODE)


def _tokens(text: str) -> Counter[str]:
    return Counter(_WORD_RE.findall(text.casefold()))


def _lexical(left: Counter[str], right: Counter[str]) -> float:
    if not left or not right:
        return 0.0
    dot = math.fsum(count * right.get(term, 0) for term, count in left.items())
    left_norm = math.sqrt(math.fsum(count * count for count in left.values()))
    right_norm = math.sqrt(math.fsum(count * count for count in right.values()))
    if not left_norm or not right_norm:
        return 0.0
    return max(0.0, min(1.0, dot / (left_norm * right_norm)))


def _fallback(text: str) -> tuple[float, ...]:
    """A deterministic local embedding used when no provider is configured."""
    return DeterministicHashEmbedding(dimensions=256).embed(text)


def _vector(raw: Any) -> tuple[float, ...]:
    if isinstance(raw, str | bytes):
        raise ValueError("embedding must be a numeric sequence")
    try:
        vector = tuple(float(value) for value in raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("embedding must be numeric") from exc
    if not 1 <= len(vector) <= 4096 or not all(math.isfinite(value) for value in vector):
        raise ValueError("embedding must be finite and bounded")
    return vector


def _vectors(
    provider: EmbeddingProvider | None, texts: list[str]
) -> tuple[list[tuple[float, ...]], str]:
    if provider is None:
        return [_fallback(text) for text in texts], "deterministic-fallback"
    try:
        vectors = [_vector(provider.embed(text)) for text in texts]
        dimensions = len(vectors[0]) if vectors else 0
        if any(len(vector) != dimensions for vector in vectors):
            raise ValueError("embedding dimensions differ")
        method = (
            "deterministic-hash"
            if isinstance(provider, DeterministicHashEmbedding)
            else "embedding-provider"
        )
        return vectors, method
    except Exception:
        # A provider failure must not turn into a partial/semantic result or leak
        # candidate text to another owner.  Retry locally over the same scoped list.
        return [_fallback(text) for text in texts], "deterministic-fallback"


class HybridKnowledgeRetriever:
    def __init__(
        self,
        index: KnowledgeIndex,
        provider: EmbeddingProvider | None = None,
        *,
        semantic_weight: float = 0.5,
        use_embeddings: bool = True,
    ) -> None:
        if not isinstance(semantic_weight, int | float) or isinstance(semantic_weight, bool):
            raise ValueError("semantic_weight must be a number")
        if not math.isfinite(semantic_weight) or not 0.0 <= semantic_weight <= 1.0:
            raise ValueError("semantic_weight must be in [0, 1]")
        self.index = index
        self.provider = provider
        self.semantic_weight = float(semantic_weight)
        self.use_embeddings = bool(use_embeddings)

    def search(self, scope: KnowledgeScope, query: SearchQuery) -> list[SearchHit]:
        if not isinstance(query, SearchQuery):
            raise ValidationError("a valid SearchQuery is required")
        chunks = self.index.candidates(scope, query)
        if not chunks:
            return []
        if not self.use_embeddings and query.mode == "semantic":
            # ``embedding_provider=none`` is an explicit lexical-only setting;
            # do not silently substitute a semantic model.
            return []
        terms = _tokens(query.text)
        vectors: list[tuple[float, ...]] = []
        method = "lexical"
        if query.mode != "lexical" and self.use_embeddings:
            vectors, method = _vectors(
                self.provider, [query.text, *(chunk.text for chunk in chunks)]
            )
        results: list[SearchHit] = []
        for index, chunk in enumerate(chunks):
            lexical = _lexical(terms, _tokens(chunk.text))
            semantic = 0.0
            if query.mode != "lexical" and self.use_embeddings:
                semantic = max(0.0, cosine_similarity(vectors[0], vectors[index + 1]))
            if query.mode == "lexical" or not self.use_embeddings:
                score = lexical
            elif query.mode == "semantic":
                score = semantic
            else:
                score = (1.0 - self.semantic_weight) * lexical + self.semantic_weight * semantic
            if score > 0.0:
                results.append(
                    SearchHit(
                        chunk=chunk,
                        score=round(score, 8),
                        lexical_score=round(lexical, 8),
                        semantic_score=round(semantic, 8),
                        method=method,
                    )
                )
        results.sort(
            key=lambda hit: (
                -hit.score,
                hit.chunk.document.document_id,
                -hit.chunk.document.version,
                hit.chunk.ordinal,
                hit.chunk.chunk_id,
            )
        )
        return results[: query.limit]
