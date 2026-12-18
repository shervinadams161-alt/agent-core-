"""Tests for unified layered memory, hybrid retrieval, consolidation, and context optimization."""

from __future__ import annotations

import math
from pathlib import Path

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container, build_container
from agent_core.config import Settings
from agent_core.memory.embeddings import (
    DeterministicHashEmbedding,
    EmbeddingProvider,
    cosine_similarity,
)
from agent_core.memory.hybrid import (
    ContextOptimizer,
    HybridMemoryRetriever,
    MemoryLayer,
)
from agent_core.memory.permissions import MemoryActor
from agent_core.models import MemoryScope


def test_deterministic_hash_embedding_similarity() -> None:
    emb = DeterministicHashEmbedding(dimensions=128)
    v1 = emb.embed("distributed task orchestration and workflow engine")
    v2 = emb.embed("distributed workflow engine for task orchestration")
    v3 = emb.embed("chocolate cake baking recipe")
    assert len(v1) == 128
    assert cosine_similarity(v1, v2) > cosine_similarity(v1, v3)


def test_cosine_similarity_is_stable_for_extreme_finite_vectors() -> None:
    expected = 1 / math.sqrt(2)
    for value in (1e308, 1e-308, 5e-324):
        assert math.isclose(
            cosine_similarity([value, value], [value, 0.0]),
            expected,
            rel_tol=1e-12,
        )
        assert math.isclose(cosine_similarity([value, value], [value, value]), 1.0, rel_tol=1e-12)
        assert math.isclose(cosine_similarity([value, 0.0], [-value, 0.0]), -1.0, rel_tol=1e-12)

    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0
    assert cosine_similarity([float("inf"), 1.0], [1.0, 0.0]) == 0.0
    assert cosine_similarity([float("nan"), 1.0], [1.0, 0.0]) == 0.0


def test_hybrid_retrieval_respects_permissions_and_layers(container: Container) -> None:
    a1 = container.agents.register(RegisterAgentRequest(name="mem-agent-1"))
    a2 = container.agents.register(RegisterAgentRequest(name="mem-agent-2"))
    actor1 = MemoryActor.agent(a1.id)
    actor2 = MemoryActor.agent(a2.id)

    container.memories.remember(
        actor=actor1,
        agent_id=a1.id,
        scope=MemoryScope.AGENT,
        kind="fact",
        key="secret_note",
        content="Agent 1 private workflow orchestration checkpoint secret",
        data={"layer": MemoryLayer.SEMANTIC.value},
        importance=0.9,
    )
    container.memories.remember(
        actor=MemoryActor.operator(),
        agent_id=a1.id,
        scope=MemoryScope.SHARED,
        kind="procedure",
        key="shared_proc",
        content="Shared workflow orchestration retry procedure",
        data={"layer": MemoryLayer.PROCEDURAL.value},
        importance=0.8,
    )

    assert container.hybrid_memory is not None
    hits_a1 = container.hybrid_memory.search(
        actor=actor1,
        agent_id=a1.id,
        query="workflow orchestration",
        layer=MemoryLayer.PROCEDURAL,
    )
    assert len(hits_a1) == 1
    assert hits_a1[0].layer == MemoryLayer.PROCEDURAL

    # Agent 2 can see shared memory, NOT Agent 1's private AGENT-scoped memory
    hits_a2 = container.hybrid_memory.search(
        actor=actor2,
        agent_id=a2.id,
        query="workflow orchestration checkpoint secret",
        include_shared=True,
    )
    assert all(h.record.agent_id != a1.id or h.record.scope == MemoryScope.SHARED for h in hits_a2)


class _ConceptualEmbedder(EmbeddingProvider):
    is_neural_semantic = True
    dimensions = 3

    def embed(self, text: str) -> tuple[float, ...]:
        normalized = text.lower()
        if "canine" in normalized or "dog" in normalized:
            return (1.0, 0.0, 0.0)
        if "feline" in normalized or "cat" in normalized:
            return (0.0, 1.0, 0.0)
        return (0.0, 0.0, 1.0)


def test_semantic_retrieval_finds_zero_overlap_without_cross_agent_leak(
    container: Container,
) -> None:
    agent = container.agents.register(RegisterAgentRequest(name="semantic-agent"))
    other_agent = container.agents.register(RegisterAgentRequest(name="private-agent"))
    actor = MemoryActor.agent(agent.id)
    other_actor = MemoryActor.agent(other_agent.id)
    container.memories.remember(
        actor=actor,
        agent_id=agent.id,
        content="My dog loves running",
        scope=MemoryScope.AGENT,
    )
    container.memories.remember(
        actor=other_actor,
        agent_id=other_agent.id,
        content="Secret canine mission",
        scope=MemoryScope.AGENT,
    )

    retriever = HybridMemoryRetriever(container.memories, embedding_provider=_ConceptualEmbedder())
    hits = retriever.search(actor=actor, agent_id=agent.id, query="canine", limit=5)

    assert len(hits) == 1
    assert hits[0].record.content == "My dog loves running"
    assert hits[0].retrieval_sources == ("semantic",)
    assert hits[0].embedding_mode == "neural_semantic"


def test_none_embedding_setting_wires_lexical_only_memory(tmp_path: Path) -> None:
    container = build_container(
        Settings(db_path=tmp_path / "memory-none.sqlite", embedding_provider="none"), env={}
    )
    try:
        agent = container.agents.register(RegisterAgentRequest(name="lexical-only-agent"))
        actor = MemoryActor.agent(agent.id)
        for importance in (0.9, 0.4):
            container.memories.remember(
                actor=actor,
                agent_id=agent.id,
                scope=MemoryScope.AGENT,
                kind="fact",
                content="Workflow checkpoint with identical retained details",
                importance=importance,
            )

        assert container.hybrid_memory is not None
        hits = container.hybrid_memory.search(
            actor=actor,
            agent_id=agent.id,
            query="workflow checkpoint",
        )
        assert hits
        assert all(hit.embedding_mode == "lexical_only" for hit in hits)
        assert all("semantic" not in hit.retrieval_sources for hit in hits)

        assert container.memory_consolidator is not None
        report = container.memory_consolidator.consolidate(actor=actor, agent_id=agent.id)
        assert report.scanned == 2
        assert report.duplicates_found == 0
        assert report.superseded_ids == ()
    finally:
        container.close()


def test_memory_consolidator_deduplicates_near_identical_records(container: Container) -> None:
    a1 = container.agents.register(RegisterAgentRequest(name="consol-agent"))
    actor = MemoryActor.agent(a1.id)
    container.memories.remember(
        actor=actor,
        agent_id=a1.id,
        scope=MemoryScope.AGENT,
        kind="fact",
        content="Use SQLite WAL mode for concurrent task checkpoints",
        importance=0.9,
    )
    container.memories.remember(
        actor=actor,
        agent_id=a1.id,
        scope=MemoryScope.AGENT,
        kind="fact",
        content="Use SQLite WAL mode for concurrent task checkpoints",
        importance=0.4,
    )
    assert container.memory_consolidator is not None
    report = container.memory_consolidator.consolidate(actor=actor, agent_id=a1.id)
    assert report.duplicates_found >= 1
    assert len(report.superseded_ids) >= 1


def test_context_optimizer_respects_token_budget(container: Container) -> None:
    a1 = container.agents.register(RegisterAgentRequest(name="ctx-opt-agent"))
    actor = MemoryActor.agent(a1.id)
    for i in range(5):
        container.memories.remember(
            actor=actor,
            agent_id=a1.id,
            scope=MemoryScope.AGENT,
            kind="fact",
            content=f"Memory item {i} " + ("x" * 100),
            importance=0.7,
        )
    assert container.hybrid_memory is not None
    hits = container.hybrid_memory.search(
        actor=actor, agent_id=a1.id, query="Memory item", limit=10
    )
    opt = ContextOptimizer(chars_per_token=4)
    selected = opt.select_for_context(hits, max_tokens=40)
    assert 1 <= len(selected) < len(hits)
