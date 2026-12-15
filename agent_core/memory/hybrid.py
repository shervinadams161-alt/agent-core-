"""Layered memory, hybrid retrieval, consolidation, and context optimization over MemoryService."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Sequence

from ..models import MemoryRecord, MemoryScope, MemoryStatus
from .embeddings import DeterministicHashEmbedding, EmbeddingProvider, cosine_similarity
from .permissions import MemoryActor
from .retrieval import ScoredMemory, ScoringWeights, index_terms, rank_memories
from .service import MemoryService


class MemoryLayer(StrEnum):
    WORKING = "working"
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PROCEDURAL = "procedural"


@dataclass(frozen=True, slots=True)
class MemoryProvenance:
    layer: MemoryLayer
    source_agent_id: str
    origin: str = "runtime"
    confidence: float = 0.8
    version: int = 1
    embedding_mode: str = "deterministic_hash"


@dataclass(frozen=True, slots=True)
class HybridScoredMemory:
    record: MemoryRecord
    score: float
    lexical_score: float
    semantic_score: float
    importance_score: float
    recency_score: float
    layer: MemoryLayer
    embedding_mode: str = "deterministic_hash"


@dataclass(frozen=True, slots=True)
class DuplicateCluster:
    canonical_id: str
    duplicate_ids: tuple[str, ...]
    similarity: float


@dataclass(frozen=True, slots=True)
class ConsolidationReport:
    scanned: int
    duplicates_found: int
    superseded_ids: tuple[str, ...]
    expired_count: int
    clusters: tuple[DuplicateCluster, ...]


def infer_layer(record: MemoryRecord) -> MemoryLayer:
    meta_layer = (record.data or {}).get("layer") if isinstance(getattr(record, "data", None), dict) else None
    if isinstance(meta_layer, str):
        try:
            return MemoryLayer(meta_layer)
        except ValueError:
            pass
    if record.kind in ("episode", "event", "conversation"):
        return MemoryLayer.EPISODIC
    if record.kind in ("procedure", "skill", "workflow", "plan"):
        return MemoryLayer.PROCEDURAL
    if record.scope == MemoryScope.SESSION:
        return MemoryLayer.WORKING
    return MemoryLayer.SEMANTIC


class HybridMemoryRetriever:
    """Combines canonical BM25+recency+importance scoring with pluggable semantic embeddings."""

    def __init__(
        self,
        service: MemoryService,
        embedding_provider: EmbeddingProvider | None = None,
        *,
        semantic_weight: float = 0.35,
    ) -> None:
        self._service = service
        self._embedder: EmbeddingProvider = embedding_provider or DeterministicHashEmbedding()
        self._semantic_weight = max(0.0, min(1.0, semantic_weight))

    def search(
        self,
        *,
        actor: MemoryActor,
        query: str,
        agent_id: str,
        session_id: str | None = None,
        scope: MemoryScope | None = None,
        include_shared: bool = True,
        layer: MemoryLayer | None = None,
        limit: int = 10,
        now: datetime | None = None,
    ) -> list[HybridScoredMemory]:
        # Permission checks are enforced by MemoryService.search
        scopes = [scope] if scope is not None else ([MemoryScope.AGENT, MemoryScope.SESSION, MemoryScope.SHARED] if include_shared else [MemoryScope.AGENT, MemoryScope.SESSION])
        lexical_hits: list[ScoredMemory] = self._service.search(
            actor=actor,
            query=query,
            owner_agent_id=agent_id if (scope is not None and not include_shared) else None,
            session_id=session_id if scope == MemoryScope.SESSION else None,
            scopes=scopes,
            limit=max(limit * 3, 25),
        )
        if not lexical_hits:
            return []
        emb_mode = (
            "neural_semantic"
            if getattr(self._embedder, "is_neural_semantic", False)
            else "deterministic_hash"
        )
        q_vec: list[float] | None = None
        try:
            q_vec = self._embedder.embed(query)
        except Exception:
            q_vec = None
            emb_mode = "lexical_fallback"

        combined: list[HybridScoredMemory] = []
        seen_ids: set[str] = set()
        lex_w = 1.0 - self._semantic_weight
        for hit in lexical_hits:
            rec = hit.record
            if rec.id in seen_ids:
                continue
            seen_ids.add(rec.id)
            rec_layer = infer_layer(rec)
            if layer is not None and rec_layer != layer:
                continue
            sem = 0.0
            if q_vec is not None:
                try:
                    r_vec = self._embedder.embed(f"{rec.key or ''} {rec.content}")
                    sem = max(0.0, cosine_similarity(q_vec, r_vec))
                    final_score = lex_w * hit.score + self._semantic_weight * sem
                except Exception:
                    emb_mode = "lexical_fallback"
                    final_score = hit.score
            else:
                final_score = hit.score
            combined.append(
                HybridScoredMemory(
                    record=rec,
                    score=round(final_score, 6),
                    lexical_score=hit.components.get("lexical", 0.0),
                    semantic_score=round(sem, 6),
                    importance_score=hit.components.get("importance", 0.0),
                    recency_score=hit.components.get("recency", 0.0),
                    layer=rec_layer,
                    embedding_mode=emb_mode,
                )
            )
        combined.sort(key=lambda h: (-h.score, h.record.id))
        return combined[:limit]


class MemoryConsolidator:
    """Permission-respecting deduplication, consolidation, and expiry sweep."""

    def __init__(
        self,
        service: MemoryService,
        embedding_provider: EmbeddingProvider | None = None,
        *,
        similarity_threshold: float = 0.88,
    ) -> None:
        self._service = service
        self._embedder = embedding_provider or DeterministicHashEmbedding()
        self._threshold = similarity_threshold
        self._audit_log: list[dict[str, Any]] = []

    def audit_history(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._audit_log)

    def rollback_last(self, *, actor: MemoryActor) -> int:
        if not self._audit_log:
            return 0
        entry = self._audit_log.pop()
        restored = 0
        for snap in entry.get("removed_snapshots", ()):
            try:
                self._service.remember(
                    actor=actor,
                    agent_id=snap["agent_id"],
                    session_id=snap.get("session_id"),
                    scope=MemoryScope(snap["scope"]),
                    kind=snap["kind"],
                    key=snap.get("key"),
                    content=snap["content"],
                    tags=tuple(snap.get("tags", ())),
                    importance=float(snap.get("importance", 0.5)),
                    confidence=float(snap.get("confidence", 0.8)),
                    data=dict(snap.get("data") or {}),
                )
                restored += 1
            except Exception:
                pass
        return restored

    def consolidate(
        self,
        *,
        actor: MemoryActor,
        agent_id: str,
        limit: int = 200,
    ) -> ConsolidationReport:
        expired = self._service.expire_due()
        hits = self._service.search(
            actor=actor,
            query="",
            owner_agent_id=agent_id,
            scopes=[MemoryScope.AGENT, MemoryScope.SESSION],
            limit=min(limit, 100),
        )
        records = [h.record for h in hits if h.record.status == MemoryStatus.ACTIVE]
        if len(records) < 2:
            return ConsolidationReport(
                scanned=len(records),
                duplicates_found=0,
                superseded_ids=(),
                expired_count=expired,
                clusters=(),
            )
        # Sort newest / highest importance first
        ordered = sorted(records, key=lambda r: (-r.importance, -r.version, r.id))
        vecs = {r.id: self._embedder.embed(r.content) for r in ordered}
        seen_dups: set[str] = set()
        clusters: list[DuplicateCluster] = []
        superseded: list[str] = []

        protected_kinds = {"procedure", "policy", "decision"}
        for i, canon in enumerate(ordered):
            if canon.id in seen_dups:
                continue
            dup_ids: list[str] = []
            max_sim = 0.0
            for other in ordered[i + 1 :]:
                if other.id in seen_dups:
                    continue
                if canon.scope != other.scope or canon.kind != other.kind:
                    continue
                # Safeguard: never silently delete high-importance or protected records
                if other.importance >= 0.85 or other.kind in protected_kinds:
                    continue
                sim = cosine_similarity(vecs[canon.id], vecs[other.id])
                if sim >= self._threshold:
                    dup_ids.append(other.id)
                    seen_dups.add(other.id)
                    max_sim = max(max_sim, sim)
            if dup_ids:
                clusters.append(
                    DuplicateCluster(
                        canonical_id=canon.id,
                        duplicate_ids=tuple(dup_ids),
                        similarity=round(max_sim, 4),
                    )
                )
                rec_by_id = {r.id: r for r in ordered}
                snapshots: list[dict[str, Any]] = []
                for did in dup_ids:
                    try:
                        drec = rec_by_id[did]
                        snapshots.append(
                            {
                                "id": drec.id,
                                "agent_id": drec.agent_id,
                                "session_id": drec.session_id,
                                "scope": drec.scope.value,
                                "kind": drec.kind,
                                "key": drec.key,
                                "content": drec.content,
                                "tags": list(drec.tags or ()),
                                "importance": drec.importance,
                                "confidence": drec.confidence,
                                "data": dict(drec.data or {}),
                            }
                        )
                        self._service.delete(did, actor=actor)
                        superseded.append(did)
                    except Exception:
                        pass
                if snapshots:
                    self._audit_log.append(
                        {"canonical_id": canon.id, "removed_snapshots": snapshots}
                    )

        return ConsolidationReport(
            scanned=len(ordered),
            duplicates_found=len(seen_dups),
            superseded_ids=tuple(superseded),
            expired_count=expired,
            clusters=tuple(clusters),
        )


class ContextOptimizer:
    """Packs top-ranked, deduplicated memory items within a token budget."""

    def __init__(self, *, chars_per_token: int = 4) -> None:
        self._cpt = max(1, chars_per_token)

    def select_for_context(
        self,
        hits: Sequence[HybridScoredMemory],
        *,
        max_tokens: int = 1024,
    ) -> list[HybridScoredMemory]:
        budget_chars = max(0, max_tokens) * self._cpt
        used = 0
        selected: list[HybridScoredMemory] = []
        seen_contents: set[str] = set()
        for hit in hits:
            norm = " ".join(hit.record.content.lower().split())
            if norm in seen_contents:
                continue
            cost = len(hit.record.content) + len(hit.record.key or "") + 16
            if used + cost > budget_chars:
                continue
            seen_contents.add(norm)
            selected.append(hit)
            used += cost
        return selected
