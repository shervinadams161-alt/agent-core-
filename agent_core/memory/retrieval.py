"""Lexical retrieval over memory records.

Scoring is deterministic and has no learned or embedding component:

* **lexical** — Okapi BM25 over the record's key, content, tags and flattened
  structured data, computed against the candidate set as the corpus; common
  function words are ignored;
* **importance** and **confidence** — the record's own signals, in ``[0, 1]``;
* **recency** — exponential decay on ``updated_at`` with a configurable
  half-life.

The final score is a weighted sum; ties are broken by ``updated_at`` (newest
first) and then by record id, so the order is stable for a given data set.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..models import MemoryRecord

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)

#: Function words carry no retrieval signal: without this, a record sharing
#: only "the" or "is" with the prompt would count as a lexical match.
_STOPWORDS = frozenset(
    "a an and are as at be but by for from has have he her his i if in is it its me my "
    "no not of on or our she so that the their them then there these they this to was we "
    "were what when where which who will with you your".split()
)


def tokenize(text: str) -> tuple[str, ...]:
    """Lower-cased word tokens (unicode-aware, punctuation dropped)."""
    return tuple(_TOKEN_RE.findall(text.lower()))


def index_terms(text: str) -> tuple[str, ...]:
    """Tokens used for scoring: :func:`tokenize` without stopwords."""
    return tuple(token for token in tokenize(text) if token not in _STOPWORDS)


def _flatten(value: Any, out: list[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            out.append(str(key))
            _flatten(item, out)
    elif isinstance(value, list | tuple):
        for item in value:
            _flatten(item, out)
    elif value is not None and not isinstance(value, bool):
        out.append(str(value))
    elif isinstance(value, bool):
        out.append("true" if value else "false")


def document_terms(record: MemoryRecord) -> dict[str, int]:
    """Term frequencies of one record over key, content, tags and data."""
    parts: list[str] = [record.key or "", record.content, " ".join(record.tags)]
    flat: list[str] = []
    _flatten(record.data, flat)
    parts.append(" ".join(flat))
    counts: dict[str, int] = {}
    for token in index_terms(" ".join(parts)):
        counts[token] = counts.get(token, 0) + 1
    return counts


@dataclass(frozen=True, slots=True)
class ScoringWeights:
    """Weights of the combined score (the lexical term is normalised to ``[0, 1)``)."""

    lexical: float = 1.0
    importance: float = 0.35
    confidence: float = 0.15
    recency: float = 0.25
    half_life_days: float = 30.0
    k1: float = 1.5
    b: float = 0.75


@dataclass(frozen=True, slots=True)
class ScoredMemory:
    record: MemoryRecord
    score: float
    components: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        payload = self.record.to_dict()
        payload["score"] = round(self.score, 6)
        payload["score_components"] = {k: round(v, 6) for k, v in self.components.items()}
        return payload


def recency_score(updated_at: datetime, *, now: datetime, half_life_days: float) -> float:
    """``1.0`` for a record updated now, halving every ``half_life_days``."""
    if half_life_days <= 0:
        return 1.0
    age_seconds = max(0.0, (now - updated_at).total_seconds())
    return 0.5 ** (age_seconds / (half_life_days * 86400.0))


def bm25_scores(
    documents: list[dict[str, int]], query: str, *, k1: float = 1.5, b: float = 0.75
) -> list[float]:
    """Okapi BM25 of every document for ``query`` (empty query → all zeros)."""
    terms = set(index_terms(query))
    if not terms or not documents:
        return [0.0] * len(documents)
    total = len(documents)
    lengths = [sum(doc.values()) for doc in documents]
    avg_length = max(1.0, sum(lengths) / total)
    doc_freq = {term: sum(1 for doc in documents if term in doc) for term in terms}
    scores: list[float] = []
    for doc, length in zip(documents, lengths, strict=True):
        score = 0.0
        for term in terms:
            tf = doc.get(term, 0)
            if tf == 0:
                continue
            df = doc_freq[term]
            idf = math.log(1.0 + (total - df + 0.5) / (df + 0.5))
            denominator = tf + k1 * (1.0 - b + b * length / avg_length)
            score += idf * (tf * (k1 + 1.0)) / denominator
        scores.append(score)
    return scores


def rank_memories(
    records: list[MemoryRecord],
    query: str,
    *,
    now: datetime,
    limit: int = 10,
    offset: int = 0,
    weights: ScoringWeights | None = None,
    require_match: bool = False,
) -> list[ScoredMemory]:
    """Rank ``records`` for ``query``; the order is deterministic.

    With ``require_match`` a query that has searchable terms drops every
    record matching none of them *before* the limit is applied.  A query
    without searchable terms (empty, or only function words) ranks by the
    other signals, as a listing.
    """
    if limit <= 0 or not records:
        return []
    w = weights or ScoringWeights()
    documents = [document_terms(record) for record in records]
    lexical = bm25_scores(documents, query, k1=w.k1, b=w.b)
    scored: list[ScoredMemory] = []
    for record, raw in zip(records, lexical, strict=True):
        components = {
            "lexical": raw / (1.0 + raw),
            "importance": float(record.importance),
            "confidence": float(record.confidence),
            "recency": recency_score(record.updated_at, now=now, half_life_days=w.half_life_days),
        }
        score = (
            w.lexical * components["lexical"]
            + w.importance * components["importance"]
            + w.confidence * components["confidence"]
            + w.recency * components["recency"]
        )
        scored.append(ScoredMemory(record=record, score=score, components=components))
    scored.sort(key=lambda item: (-item.score, -item.record.updated_at.timestamp(), item.record.id))
    if require_match and index_terms(query):
        scored = [item for item in scored if item.components["lexical"] > 0.0]
    start = max(0, int(offset))
    return scored[start : start + limit]


def retention_value(record: MemoryRecord, *, now: datetime, half_life_days: float = 30.0) -> float:
    """Value used to pick eviction victims: importance * confidence * recency."""
    return (
        float(record.importance)
        * float(record.confidence)
        * recency_score(record.updated_at, now=now, half_life_days=half_life_days)
    )


__all__ = [
    "ScoredMemory",
    "ScoringWeights",
    "bm25_scores",
    "document_terms",
    "index_terms",
    "rank_memories",
    "recency_score",
    "retention_value",
    "tokenize",
]
