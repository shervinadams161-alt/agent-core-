"""Offline walkthrough of all five memory layers and hybrid retrieval."""
from __future__ import annotations

import json

from agent_core.memory import (
    DeterministicHashEmbedding,
    DeterministicMemorySummarizer,
    MemoryLayer,
    MemoryManager,
    MemoryQuery,
    MemoryRelation,
)


memory = MemoryManager(embedding_provider=DeterministicHashEmbedding())

# Working memory is task-scoped and expires according to its retention policy.
memory.remember_working(
    "research-agent", "task-warsaw", "current-question", "Verify the capital and country."
)

# Episodic memories keep a timestamped execution sequence and outcome.
episode = memory.record_episode(
    "research-agent",
    "task-warsaw",
    "lookup-warsaw",
    "Checked the reference and confirmed Warsaw is the capital of Poland.",
    event_sequence=("lookup_started", "source_checked", "answer_confirmed"),
    outcome="success",
    provenance={"source": "offline-example", "source_version": 1},
)

# Semantic records retain typed relationships and provenance.
fact = memory.remember_fact(
    "research-agent",
    "warsaw-capital",
    "Warsaw is the capital of Poland.",
    relationships=(MemoryRelation("Warsaw", "capital_of", "Poland"),),
    tags=("geography", "verified"),
    provenance={"source": "offline-example", "confidence_basis": "fixture"},
)

# Procedures are versioned, reusable instructions.
procedure = memory.remember_procedure(
    "research-agent",
    "verify-capital",
    "Check a trusted source; verify the country relation; record provenance.",
    tags=("research",),
)

# Long-term entries keep the legacy key/value API available.
memory.store("research-agent", "answer-style", "concise with citations")

query = MemoryQuery(
    owner_id="research-agent",
    text="Warsaw capital Poland",
    context="geography verification",
    layers=(MemoryLayer.SEMANTIC, MemoryLayer.EPISODIC),
    tags=("verified",),
    limit=5,
    max_context_chars=1200,
)
context = memory.build_context(query, max_chars=1200)

# Promotion copies an episode into long-term memory; the source is retained.
promoted = memory.promote("research-agent", episode.id, MemoryLayer.LONG_TERM, key="warsaw-episode")
summary = memory.summarize(
    "research-agent",
    (episode.id, fact.id),
    key="warsaw-summary",
    summarizer=DeterministicMemorySummarizer(),
    target_layer=MemoryLayer.LONG_TERM,
    max_chars=300,
)

print(json.dumps({
    "retrieved": [
        {"layer": item.record.layer.value, "key": item.record.key, "score": round(item.score, 4)}
        for item in memory.retrieve(query)
    ],
    "context": context.text,
    "procedure_version": procedure.procedure_version,
    "promoted_record": promoted.id,
    "summary": summary.content,
    "audit_operations": [event.operation for event in memory.audit_events("research-agent")],
}, indent=2, sort_keys=True))
