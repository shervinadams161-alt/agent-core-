"""Scoped lexical and embedding retrieval, with deterministic offline fallback."""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from typing import Sequence

from agent_memory import EmbeddingProvider
from .models import KnowledgeIndex, Scope, SearchHit, SearchQuery


def _tokens(text: str) -> Counter[str]: return Counter(re.findall(r'\w+', text.casefold(), re.UNICODE))


def _lexical(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b: return 0.0
    return sum(n*b.get(k, 0) for k,n in a.items()) / math.sqrt(sum(n*n for n in a.values()) * sum(n*n for n in b.values()))


def _fallback(text: str) -> list[float]:
    vec = [0.0] * 256
    for word, count in _tokens(text).items():
        s = '^' + word + '$'
        for i in range(max(1, len(s)-2)):
            h = hashlib.sha256(s[i:i+3].encode()).digest()
            vec[int.from_bytes(h[:4], 'big') % 256] += count
    return vec


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    # Scaling before norms avoids overflow from large but finite provider values.
    ma, mb = max(map(abs,a), default=0), max(map(abs,b), default=0)
    if ma == 0 or mb == 0: return 0.0
    a1, b1 = [v/ma for v in a], [v/mb for v in b]
    dot = math.fsum(x*y for x,y in zip(a1,b1))
    norm = math.sqrt(math.fsum(x*x for x in a1)) * math.sqrt(math.fsum(y*y for y in b1))
    return max(0.0, min(1.0, dot / norm)) if norm else 0.0


def _vectors(provider: EmbeddingProvider | None, texts: list[str]) -> tuple[list[list[float]], str]:
    if provider is not None:
        try:
            raw = provider.embed(texts)
            vectors = [[float(x) for x in vec] for vec in raw]
            if len(vectors) != len(texts) or not vectors or not 1 <= len(vectors[0]) <= 4096 or any(
                len(v) != len(vectors[0]) or not all(math.isfinite(x) for x in v) for v in vectors): raise ValueError('invalid embeddings')
            return vectors, 'embedding-provider'
        except Exception:
            pass
    return [_fallback(text) for text in texts], 'deterministic-fallback'


class HybridKnowledgeRetriever:
    def __init__(self, index: KnowledgeIndex, provider: EmbeddingProvider | None = None):
        self.index, self.provider = index, provider

    def search(self, scope: Scope, query: SearchQuery) -> list[SearchHit]:
        if not isinstance(query, SearchQuery) or not isinstance(query.text, str) or not query.text.strip() or len(query.text) > 10000: raise ValueError('invalid query')
        if query.mode not in {'lexical','semantic','hybrid'}: raise ValueError('invalid retrieval mode')
        if not isinstance(query.limit, int) or isinstance(query.limit, bool) or not 1 <= query.limit <= 1000: raise ValueError('invalid limit')
        chunks = self.index.candidates(scope, query)
        if not chunks: return []
        vectors, method = ([], 'lexical') if query.mode == 'lexical' else _vectors(self.provider, [query.text] + [c.text for c in chunks])
        terms = _tokens(query.text); results = []
        for i, chunk in enumerate(chunks):
            lexical = _lexical(terms, _tokens(chunk.text))
            semantic = 0.0 if query.mode == 'lexical' else _cosine(vectors[0], vectors[i+1])
            score = lexical if query.mode == 'lexical' else semantic if query.mode == 'semantic' else (lexical + semantic) / 2
            if score > 0: results.append(SearchHit(chunk, score, lexical, semantic, method))
        results.sort(key=lambda hit: (-hit.score, hit.chunk.document.document_id, -hit.chunk.document.version, hit.chunk.ordinal))
        return results[:query.limit]
