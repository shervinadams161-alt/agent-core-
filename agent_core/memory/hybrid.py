"""Layered memory, hybrid retrieval, consolidation, and context optimization over MemoryService."""

from __future__ import annotations

import copy
import logging
import threading

from collections.abc import Sequence

logger = logging.getLogger(__name__)
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from ..models import MemoryRecord, MemoryScope, MemoryStatus
from .embeddings import DeterministicHashEmbedding, EmbeddingProvider, cosine_similarity
from .permissions import MemoryActor
from .retrieval import ScoredMemory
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
    retrieval_sources: tuple[str, ...] = ("lexical",)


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
    data = getattr(record, "data", None)
    meta_layer = data.get("layer") if isinstance(data, dict) else None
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
        use_embeddings: bool = True,
    ) -> None:
        self._service = service
        self._embedder: EmbeddingProvider = (
            embedding_provider if embedding_provider is not None else DeterministicHashEmbedding()
        )
        self._use_embeddings = use_embeddings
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
        # Permission checks are enforced by MemoryService.search on both paths.
        scopes = (
            [scope]
            if scope is not None
            else (
                [MemoryScope.AGENT, MemoryScope.SESSION, MemoryScope.SHARED]
                if include_shared
                else [MemoryScope.AGENT, MemoryScope.SESSION]
            )
        )
        owner_filter = agent_id if scope is not None and not include_shared else None
        session_filter = session_id if scope == MemoryScope.SESSION else None
        lexical_hits: list[ScoredMemory] = self._service.search(
            actor=actor,
            query=query,
            owner_agent_id=owner_filter,
            session_id=session_filter,
            scopes=scopes,
            limit=max(limit * 3, 25),
        )
        lexical_by_id = {hit.record.id: hit for hit in lexical_hits}

        if self._use_embeddings:
            embedding_mode = (
                "neural_semantic"
                if getattr(self._embedder, "is_neural_semantic", False)
                else "deterministic_hash"
            )
            try:
                query_vector = self._embedder.embed(query)
            except Exception:
                query_vector = None
                embedding_mode = "lexical_fallback"
        else:
            query_vector = None
            embedding_mode = "lexical_only"

        # Semantic retrieval has its own permission-filtered candidate pool.
        # An empty lexical query returns all readable records ranked by
        # importance, confidence, and recency, so lexical misses do not prevent
        # a relevant embedded record from being considered.
        semantic_by_id: dict[str, tuple[ScoredMemory, float]] = {}
        if query_vector is not None and self._semantic_weight > 0.0:
            candidates = self._service.search(
                actor=actor,
                query="",
                owner_agent_id=owner_filter,
                session_id=session_filter,
                scopes=scopes,
                limit=max(limit * 5, 100),
            )
            threshold = 0.20 if getattr(self._embedder, "is_neural_semantic", False) else 0.65
            for candidate in candidates:
                record = candidate.record
                try:
                    record_vector = self._embedder.embed(f"{record.key or ''} {record.content}")
                    semantic_score = max(0.0, cosine_similarity(query_vector, record_vector))
                except Exception:
                    embedding_mode = "lexical_fallback"
                    semantic_by_id.clear()
                    break
                if record.id in lexical_by_id or semantic_score >= threshold:
                    semantic_by_id[record.id] = (candidate, semantic_score)

        candidate_ids = list(dict.fromkeys((*lexical_by_id.keys(), *semantic_by_id.keys())))
        combined: list[HybridScoredMemory] = []
        lexical_weight = 1.0 - self._semantic_weight
        for record_id in candidate_ids:
            lexical_hit = lexical_by_id.get(record_id)
            semantic_entry = semantic_by_id.get(record_id)
            semantic_hit = semantic_entry[0] if semantic_entry is not None else None
            if lexical_hit is not None:
                record = lexical_hit.record
            else:
                assert semantic_hit is not None
                record = semantic_hit.record
            record_layer = infer_layer(record)
            if layer is not None and record_layer != layer:
                continue

            semantic_score = semantic_entry[1] if semantic_entry is not None else 0.0
            sources: list[str] = []
            if lexical_hit is not None:
                sources.append("lexical")
            if semantic_entry is not None and semantic_score > 0.0:
                sources.append("semantic")

            if lexical_hit is not None and semantic_entry is not None:
                score = lexical_weight * lexical_hit.score + self._semantic_weight * semantic_score
            elif lexical_hit is not None:
                score = lexical_hit.score
            else:
                assert semantic_hit is not None
                score = lexical_weight * semantic_hit.score + self._semantic_weight * semantic_score

            components = lexical_hit or semantic_hit
            assert components is not None
            combined.append(
                HybridScoredMemory(
                    record=record,
                    score=round(score, 6),
                    lexical_score=(
                        lexical_hit.components.get("lexical", 0.0)
                        if lexical_hit is not None
                        else 0.0
                    ),
                    semantic_score=round(semantic_score, 6),
                    importance_score=components.components.get("importance", 0.0),
                    recency_score=components.components.get("recency", 0.0),
                    layer=record_layer,
                    embedding_mode=embedding_mode,
                    retrieval_sources=tuple(sources),
                )
            )
        combined.sort(key=lambda hit: (-hit.score, hit.record.id))
        return combined[:limit]


class MemoryConsolidator:
    """Permission-respecting deduplication, consolidation, and expiry sweep."""

    def __init__(
        self,
        service: MemoryService,
        embedding_provider: EmbeddingProvider | None = None,
        *,
        similarity_threshold: float = 0.88,
        use_embeddings: bool = True,
    ) -> None:
        self._service = service
        self._embedder = (
            embedding_provider if embedding_provider is not None else DeterministicHashEmbedding()
        )
        self._use_embeddings = use_embeddings
        self._threshold = similarity_threshold
        self._lock = threading.RLock()
        self._audit_log: list[dict[str, Any]] = []
        self.last_rollback_report: dict[str, Any] | None = None

    def audit_history(self) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(copy.deepcopy(entry) for entry in self._audit_log)

    def rollback_last(self, *, actor: MemoryActor) -> int:
        """Restore the most recent consolidation entry without discarding un-restored items.

        The audit entry is popped **only** after every snapshot in that entry is
        confirmed restored. On partial failure, only the failed snapshots remain
        on the entry so a subsequent retry will not duplicate already-restored
        records.
        """
        with self._lock:
            if not self._audit_log:
                self.last_rollback_report = {
                    "restored": 0,
                    "failed": 0,
                    "remaining": 0,
                    "errors": [],
                }
                return 0
            entry = self._audit_log[-1]
            snapshots = list(entry.get("removed_snapshots", ()))
            restored = 0
            remaining: list[dict[str, Any]] = []
            errors: list[dict[str, str]] = []
            for snap in snapshots:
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
                except Exception as exc:
                    remaining.append(snap)
                    errors.append(
                        {
                            "memory_id": str(snap.get("id", "")),
                            "error_type": type(exc).__name__,
                            "message": str(exc),
                        }
                    )
                    logger.warning(
                        "memory.consolidation_rollback_failed",
                        extra={"memory_id": snap.get("id"), "error_type": type(exc).__name__},
                    )
            if remaining:
                entry["removed_snapshots"] = remaining
            else:
                self._audit_log.pop()
            self.last_rollback_report = {
                "restored": restored,
                "failed": len(remaining),
                "remaining": len(remaining),
                "errors": errors,
            }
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
        if len(records) < 2 or not self._use_embeddings:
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
                        snapshot = {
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
                        self._service.delete(did, actor=actor)
                        snapshots.append(snapshot)
                        superseded.append(did)
                    except Exception as exc:
                        logger.warning(
                            "memory.consolidation_delete_failed",
                            extra={"memory_id": did, "error_type": type(exc).__name__},
                        )
                if snapshots:
                    with self._lock:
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
