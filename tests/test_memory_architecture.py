"""Phase 7: layered memory, retrieval, consolidation, and data lifecycle tests."""

from __future__ import annotations

import tempfile
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

from agent_core.errors import MemoryConflictError, NotFoundError, ValidationError
from agent_core.memory import (
    ConflictPolicy,
    DeterministicHashEmbedding,
    DeterministicMemorySummarizer,
    FileMemoryStorage,
    MemoryEvent,
    MemoryLayer,
    MemoryManager,
    MemoryQuery,
    MemoryRelation,
    RetentionPolicy,
)
from agent_core.persistence import FileStore


class FakeClock:
    def __init__(self, current: float = 1_700_000_000.0):
        self.current = current

    def __call__(self) -> float:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += seconds


class FixedEmbeddingProvider:
    """Small deterministic mock embedding service used only by these tests."""

    version = "fixed-test-v1"

    def embed(self, text: str) -> tuple[float, float]:
        lowered = text.casefold()
        if lowered.strip() == "query-quasar" or "astronomy-note" in lowered:
            return (1.0, 0.0)
        if "music" in lowered:
            return (0.0, 1.0)
        return (0.0, 0.0)


class UnavailableEmbeddingProvider:
    def embed(self, text: str) -> tuple[float, ...]:
        raise RuntimeError("embedding endpoint unavailable")


class TestLayeredMemoryRecords(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.memory = MemoryManager(clock=self.clock)

    def test_all_memory_layers_capture_layer_specific_metadata(self) -> None:
        working = self.memory.remember_working("agent-a", "task-1", "scratch", "current plan")
        episode = self.memory.record_episode(
            "agent-a",
            "task-1",
            "task-1-result",
            "completed report",
            event_sequence=("started", "tool_called", "completed"),
            outcome="success",
        )
        fact = self.memory.remember_fact(
            "agent-a",
            "city",
            "Warsaw is in Poland",
            relationships=(MemoryRelation("Warsaw", "located_in", "Poland"),),
            provenance={"source": "user-confirmed", "turn": 12},
        )
        procedure = self.memory.remember_procedure(
            "agent-a", "daily-report", "collect; summarize; review"
        )
        long_term = self.memory.remember("agent-a", "preference", "concise answers")

        self.assertEqual(working.layer, MemoryLayer.WORKING)
        self.assertEqual(working.task_id, "task-1")
        self.assertIsNotNone(working.expires_at)
        other_task = self.memory.remember_working("agent-a", "task-2", "scratch", "different task state")
        self.assertNotEqual(working.id, other_task.id)
        self.assertEqual(self.memory.search("agent-a", "scratch", layers=(MemoryLayer.WORKING,), task_id="task-1")[0].record.id, working.id)
        self.assertEqual(self.memory.search("agent-a", "scratch", layers=(MemoryLayer.WORKING,), task_id="task-2")[0].record.id, other_task.id)
        self.assertEqual(episode.layer, MemoryLayer.EPISODIC)
        self.assertEqual([event.name for event in episode.events], ["started", "tool_called", "completed"])
        self.assertEqual(episode.outcome, "success")
        self.assertEqual(fact.layer, MemoryLayer.SEMANTIC)
        self.assertEqual(fact.relationships[0].object, "Poland")
        self.assertEqual(fact.provenance["source"], "user-confirmed")
        self.assertEqual(procedure.layer, MemoryLayer.PROCEDURAL)
        self.assertEqual(procedure.procedure_version, 1)
        self.assertEqual(long_term.layer, MemoryLayer.LONG_TERM)
        self.assertIsNone(long_term.expires_at)

    def test_procedure_versions_require_controlled_replace(self) -> None:
        original = self.memory.remember_procedure("agent-a", "deploy", "build; test")
        with self.assertRaises(MemoryConflictError):
            self.memory.remember_procedure("agent-a", "deploy", "build; test; release")
        updated = self.memory.remember_procedure(
            "agent-a",
            "deploy",
            "build; test; release",
            conflict_policy=ConflictPolicy.REPLACE,
            expected_version=original.version,
        )
        self.assertEqual(updated.version, 2)
        self.assertEqual(updated.procedure_version, 2)
        with self.assertRaises(MemoryConflictError):
            self.memory.remember_procedure(
                "agent-a", "deploy", "stale", procedure_version=1, conflict_policy=ConflictPolicy.REPLACE
            )

    def test_generic_procedural_writes_automatically_advance_procedure_version(self) -> None:
        original = self.memory.remember(
            "agent-a", "workflow", "collect; review", layer=MemoryLayer.PROCEDURAL
        )
        self.assertEqual(original.procedure_version, 1)
        updated = self.memory.remember(
            "agent-a",
            "workflow",
            "collect; review; publish",
            layer=MemoryLayer.PROCEDURAL,
            conflict_policy=ConflictPolicy.REPLACE,
            expected_version=original.version,
        )
        self.assertEqual(updated.procedure_version, 2)
        with self.assertRaises(MemoryConflictError):
            self.memory.remember(
                "agent-a",
                "workflow",
                "stale workflow",
                layer=MemoryLayer.PROCEDURAL,
                procedure_version=2,
                conflict_policy=ConflictPolicy.REPLACE,
            )

    def test_secret_like_content_and_sensitive_provenance_are_redacted(self) -> None:
        record = self.memory.remember(
            "agent-a",
            "credential-note",
            "api_key=sk-123456789abcdefghi",
            provenance={"api_token": "must-not-persist", "source": "manual"},
        )
        self.assertNotIn("sk-123456789abcdefghi", record.content)
        self.assertEqual(record.provenance["api_token"], "[REDACTED]")
        self.assertEqual(record.provenance["source"], "manual")
        snapshot = str(self.memory.snapshot())
        self.assertNotIn("must-not-persist", snapshot)

    def test_conflicting_semantic_relations_are_reported_not_silently_resolved(self) -> None:
        first = self.memory.remember_fact(
            "agent-a",
            "capital-1",
            "City A is the capital",
            relationships=(MemoryRelation("Exampleland", "capital", "City A"),),
        )
        second = self.memory.remember_fact(
            "agent-a",
            "capital-2",
            "City B is the capital",
            relationships=(MemoryRelation("Exampleland", "capital", "City B"),),
        )
        conflicts = self.memory.consolidator.detect_conflicts("agent-a")
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(set(conflicts[0].objects), {"City A", "City B"})
        self.assertEqual({record.id for record in conflicts[0].records}, {first.id, second.id})


class TestMemoryRetrieval(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.memory = MemoryManager(clock=self.clock)

    def test_hybrid_retrieval_ranks_semantically_related_record(self) -> None:
        lexical = self.memory.remember(
            "agent-a", "lexical-hit", "query-quasar star catalog", provenance={"source": "fixture"}
        )
        semantic = self.memory.remember(
            "agent-a", "astronomy-note", "deep space observation", layer=MemoryLayer.SEMANTIC
        )
        self.memory.remember("agent-a", "music-note", "guitar chord progression", layer=MemoryLayer.SEMANTIC)
        self.memory.retriever.embedding_provider = FixedEmbeddingProvider()
        results = self.memory.retrieve(
            MemoryQuery(
                owner_id="agent-a",
                text="query-quasar",
                lexical_weight=0,
                semantic_weight=1,
                context_weight=0,
                recency_weight=0,
                half_life_seconds=None,
            )
        )
        self.assertEqual(results[0].record.id, semantic.id)
        self.assertIsNotNone(results[0].semantic_score)
        self.assertNotEqual(lexical.id, results[0].record.id)

    def test_embedding_outage_has_deterministic_lexical_fallback(self) -> None:
        self.memory.remember("agent-a", "recovery", "database recovery procedure", ttl_seconds=0)
        self.memory.remember("agent-a", "backup", "database backup and restore", ttl_seconds=0)
        expected = self.memory.search("agent-a", "database recovery", half_life_seconds=None)
        self.memory.retriever.embedding_provider = UnavailableEmbeddingProvider()
        actual = self.memory.search("agent-a", "database recovery", half_life_seconds=None)
        self.assertEqual([item.record.id for item in actual], [item.record.id for item in expected])
        self.assertEqual([item.score for item in actual], [item.score for item in expected])
        self.assertTrue(any(event.operation == "embedding_fallback" for event in self.memory.audit_events("agent-a")))

    def test_deterministic_hash_embedding_is_repeatable(self) -> None:
        embedder = DeterministicHashEmbedding(dimensions=32)
        self.assertEqual(embedder.embed("alpha beta"), embedder.embed("alpha beta"))
        self.assertEqual(len(embedder.embed("alpha beta")), 32)

    def test_metadata_layer_time_and_context_filters(self) -> None:
        old = self.memory.remember(
            "agent-a", "old-key", "database recovery guide", layer=MemoryLayer.EPISODIC,
            tags=("ops", "db"), task_id="task-old", provenance={"source": "incident"}, ttl_seconds=0,
        )
        self.clock.advance(100)
        recent = self.memory.remember(
            "agent-a", "new-key", "database recovery checklist", layer=MemoryLayer.PROCEDURAL,
            tags=("ops",), task_id="task-new", provenance={"source": "runbook"}, ttl_seconds=0,
        )
        filtered = self.memory.search(
            "agent-a",
            "database recovery",
            layers=(MemoryLayer.PROCEDURAL,),
            tags=("ops",),
            task_id="task-new",
            source="runbook",
            created_after=self.clock.current - 1,
            key_prefix="new",
            context="on-call operations",
            half_life_seconds=10,
        )
        self.assertEqual([item.record.id for item in filtered], [recent.id])
        self.assertNotEqual(old.id, recent.id)

    def test_time_aware_ranking_prefers_newer_equally_relevant_memory(self) -> None:
        old = self.memory.remember("agent-a", "old", "shared incident topic from past", ttl_seconds=0)
        self.clock.advance(100)
        recent = self.memory.remember("agent-a", "recent", "shared incident topic from now", ttl_seconds=0)
        results = self.memory.search(
            "agent-a",
            "shared incident topic",
            lexical_weight=0.5,
            semantic_weight=0,
            context_weight=0,
            recency_weight=0.5,
            half_life_seconds=10,
        )
        self.assertEqual(results[0].record.id, recent.id)
        self.assertGreater(results[0].recency_score, next(item for item in results if item.record.id == old.id).recency_score)

    def test_context_budget_and_duplicate_result_collapse(self) -> None:
        first = self.memory.remember("agent-a", "fact-a", "The same safe fact", layer=MemoryLayer.SEMANTIC)
        second = self.memory.remember(
            "agent-a", "fact-b", " the same safe fact ", layer=MemoryLayer.EPISODIC, task_id="task-dup"
        )
        long = self.memory.remember("agent-a", "large", "shared topic " + ("x" * 200), ttl_seconds=0)
        results = self.memory.search("agent-a", "same safe fact", half_life_seconds=None)
        collapsed = next(item for item in results if item.record.id in (first.id, second.id))
        self.assertEqual(len(collapsed.duplicate_ids), 1)
        query = MemoryQuery(owner_id="agent-a", text="shared topic", max_context_chars=30, half_life_seconds=None)
        context = self.memory.build_context(query, max_chars=30)
        self.assertLessEqual(context.used_chars, 30)
        self.assertLessEqual(len(context.text), 30)
        self.assertNotIn(long.content, context.text)
        self.assertIn(long.id, context.omitted_ids)

    def test_retrieval_cannot_cross_agent_ownership_boundary(self) -> None:
        self.memory.remember("agent-a", "private", "private payroll record")
        self.memory.remember("agent-b", "private", "private payroll record")
        results = self.memory.search("agent-a", "payroll", half_life_seconds=None)
        self.assertTrue(results)
        self.assertTrue(all(item.record.owner_id == "agent-a" for item in results))
        self.assertEqual(self.memory.records("agent-a")[0].owner_id, "agent-a")
        self.assertIsNone(self.memory.get_record("agent-a", self.memory.records("agent-b")[0].id))


class TestMemoryLifecycleAndStorage(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()

    def test_expiration_policy_purges_working_memory_and_audits(self) -> None:
        policy = RetentionPolicy(working_ttl_seconds=5, episodic_ttl_seconds=None)
        memory = MemoryManager(clock=self.clock, retention_policy=policy)
        record = memory.remember_working("agent-a", "task-1", "scratch", "temporary")
        self.assertEqual(record.expires_at, self.clock.current + 5)
        self.clock.advance(6)
        self.assertEqual(memory.search("agent-a", "temporary"), [])
        self.assertEqual(memory.purge_expired("agent-a"), 1)
        self.assertEqual(memory.count("agent-a"), 0)
        self.assertTrue(any(event.operation == "expire" for event in memory.audit_events("agent-a")))

    def test_expired_key_can_be_reused_without_removing_other_working_records(self) -> None:
        memory = MemoryManager(clock=self.clock, retention_policy=RetentionPolicy(working_ttl_seconds=2))
        expired = memory.remember_working("agent-a", "task-1", "scratch", "old state")
        live = memory.remember_working("agent-a", "task-2", "scratch", "live state", ttl_seconds=10)
        self.clock.advance(3)
        replacement = memory.remember_working("agent-a", "task-1", "scratch", "new state")
        self.assertNotEqual(expired.id, replacement.id)
        self.assertEqual(memory.count("agent-a"), 2)
        self.assertEqual(memory.get_record("agent-a", live.id).content, "live state")
        self.assertEqual(memory.get_record("agent-a", replacement.id).content, "new state")

    def test_delete_is_owner_scoped_and_clear_removes_all_layers(self) -> None:
        memory = MemoryManager(clock=self.clock)
        record = memory.remember_fact("agent-a", "city", "Warsaw", ttl_seconds=0)
        self.assertFalse(memory.delete_by_id("agent-b", record.id))
        memory.remember_working("agent-a", "task-1", "tmp", "scratch")
        self.assertEqual(memory.clear("agent-a"), 2)
        self.assertEqual(memory.count("agent-a"), 0)
        self.assertTrue(any(event.operation == "clear" for event in memory.audit_events("agent-a")))

    def test_versioned_updates_reject_conflicts_and_support_explicit_merge(self) -> None:
        memory = MemoryManager(clock=self.clock)
        original = memory.remember("agent-a", "policy", "retain seven days", ttl_seconds=0)
        with self.assertRaises(MemoryConflictError):
            memory.remember("agent-a", "policy", "retain thirty days", ttl_seconds=0)
        updated = memory.remember(
            "agent-a", "policy", "retain thirty days", ttl_seconds=0,
            conflict_policy=ConflictPolicy.REPLACE, expected_version=original.version,
        )
        self.assertEqual(updated.version, 2)
        self.assertEqual(updated.content, "retain thirty days")
        with self.assertRaises(MemoryConflictError):
            memory.remember(
                "agent-a", "policy", "stale write", ttl_seconds=0,
                conflict_policy=ConflictPolicy.REPLACE, expected_version=original.version,
            )
        merged = memory.remember(
            "agent-a", "policy", "include annual review", ttl_seconds=0,
            conflict_policy=ConflictPolicy.MERGE, expected_version=updated.version,
        )
        self.assertIn("retain thirty days", merged.content)
        self.assertIn("include annual review", merged.content)
        self.assertEqual(merged.version, 3)

    def test_concurrent_compare_and_set_allows_only_one_update(self) -> None:
        memory = MemoryManager(clock=self.clock)
        original = memory.remember("agent-a", "shared", "initial", ttl_seconds=0)
        barrier = threading.Barrier(3)
        successes: list[str] = []
        conflicts: list[BaseException] = []

        def update(value: str) -> None:
            barrier.wait(timeout=2)
            try:
                memory.remember(
                    "agent-a",
                    "shared",
                    value,
                    ttl_seconds=0,
                    conflict_policy=ConflictPolicy.REPLACE,
                    expected_version=original.version,
                )
                successes.append(value)
            except MemoryConflictError as exc:
                conflicts.append(exc)

        threads = [threading.Thread(target=update, args=(value,)) for value in ("left", "right")]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=2)
        for thread in threads:
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(memory.recall("agent-a", "shared"), successes[0])

    def test_file_write_failure_rolls_back_in_memory_update(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            storage = FileMemoryStorage(Path(directory) / "memory.json")
            memory = MemoryManager(storage=storage, clock=self.clock)
            original = memory.remember("agent-a", "stable", "persisted", ttl_seconds=0)
            with patch("agent_core.memory_storage.FileStore.save", side_effect=OSError("simulated disk error")):
                with self.assertRaises(OSError):
                    memory.remember(
                        "agent-a", "stable", "not-persisted", ttl_seconds=0,
                        conflict_policy=ConflictPolicy.REPLACE,
                        expected_version=original.version,
                    )
            self.assertEqual(memory.recall("agent-a", "stable"), "persisted")

    def test_migrates_v1_and_nested_snapshots_without_losing_values(self) -> None:
        legacy_v1 = {
            "version": 1,
            "entries": [
                {"agent_id": "agent-a", "key": "city", "value": "Warsaw"},
                {"agent_id": "agent-a", "key": "topic", "value": "privacy"},
            ],
        }
        memory = MemoryManager(clock=self.clock)
        memory.restore(legacy_v1)
        self.assertEqual(memory.recall_all("agent-a"), {"city": "Warsaw", "topic": "privacy"})
        records = memory.records("agent-a")
        self.assertTrue(all(record.layer is MemoryLayer.LONG_TERM for record in records))
        self.assertTrue(all(record.expires_at is None for record in records))
        self.assertEqual(memory.snapshot()["version"], 2)

        nested = MemoryManager(clock=self.clock)
        nested.restore({"agent-b": {"timezone": "UTC"}})
        self.assertEqual(nested.recall("agent-b", "timezone"), "UTC")

        limited = MemoryManager(max_entries=1, clock=self.clock)
        limited.restore(legacy_v1)
        restore_event = next(event for event in limited.audit_events() if event.operation == "restore")
        self.assertEqual(restore_event.details["records_dropped_by_capacity"], 1)

    def test_file_storage_rewrites_legacy_format_after_safe_migration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.json"
            FileStore(str(path)).save({
                "version": 1,
                "entries": [{"agent_id": "agent-a", "key": "old", "value": "preserved"}],
            })
            storage = FileMemoryStorage(path, max_entries=10)
            self.assertEqual(storage.get("agent-a", "old").content, "preserved")
            persisted = FileStore(str(path)).load()
            self.assertEqual(persisted["version"], 2)
            self.assertEqual(persisted["records"][0]["layer"], "long_term")
            reopened = MemoryManager(storage=FileMemoryStorage(path, max_entries=10), clock=self.clock)
            self.assertEqual(reopened.recall("agent-a", "old"), "preserved")

    def test_file_storage_refuses_to_migrate_when_capacity_would_drop_records(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.json"
            legacy = {
                "version": 1,
                "entries": [
                    {"agent_id": "agent-a", "key": "one", "value": "1"},
                    {"agent_id": "agent-a", "key": "two", "value": "2"},
                ],
            }
            FileStore(str(path)).save(legacy)
            with self.assertRaises(ValidationError):
                FileMemoryStorage(path, max_entries=1)
            self.assertEqual(FileStore(str(path)).load(), legacy)

    def test_persistence_round_trip_retains_layer_metadata_and_expiration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.json"
            memory = MemoryManager(storage=FileMemoryStorage(path), clock=self.clock)
            original = memory.record_episode(
                "agent-a", "task-7", "episode", "finished",
                event_sequence=(MemoryEvent("started", self.clock.current), "finished"),
                outcome="ok", ttl_seconds=500, provenance={"source": "test"},
            )
            restored = MemoryManager(storage=FileMemoryStorage(path), clock=self.clock)
            actual = restored.get_record("agent-a", original.id)
            self.assertIsNotNone(actual)
            self.assertEqual(actual.layer, MemoryLayer.EPISODIC)
            self.assertEqual(actual.events[0].name, "started")
            self.assertEqual(actual.events[1].name, "finished")
            self.assertEqual(actual.expires_at, original.expires_at)
            self.assertEqual(actual.provenance["source"], "test")

    def test_concurrent_writes_keep_all_distinct_records(self) -> None:
        memory = MemoryManager(max_entries=1000, clock=self.clock)
        errors: list[BaseException] = []

        def write(agent_number: int) -> None:
            try:
                for index in range(100):
                    memory.remember(
                        f"agent-{agent_number}", f"key-{index}", f"value-{index}",
                        ttl_seconds=0,
                    )
            except BaseException as exc:  # surfaced after all workers join
                errors.append(exc)

        threads = [threading.Thread(target=write, args=(agent,)) for agent in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(memory.count(), 800)
        self.assertEqual(memory.count("agent-5"), 100)

    def test_audit_log_is_metadata_only_and_bounded(self) -> None:
        memory = MemoryManager(clock=self.clock)
        memory.remember("agent-a", "secret-key", "api_key=sk-123456789abcdefghi", ttl_seconds=0)
        memory.search("agent-a", "credential phrase", half_life_seconds=None)
        audit = memory.audit_events("agent-a")
        serialized = str([event.to_dict() for event in audit])
        self.assertNotIn("sk-123456789abcdefghi", serialized)
        self.assertNotIn("credential phrase", serialized)
        self.assertTrue(any(event.operation == "retrieve" for event in audit))


class TestMemoryConsolidation(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.memory = MemoryManager(clock=self.clock)

    def test_duplicate_detection_is_non_destructive_unless_requested(self) -> None:
        first = self.memory.remember("agent-a", "one", "same facts here", ttl_seconds=0)
        second = self.memory.remember("agent-a", "two", " Same   facts here ", ttl_seconds=0)
        groups = self.memory.consolidator.detect_duplicates("agent-a")
        self.assertEqual(len(groups), 1)
        self.assertEqual(set(groups[0].record_ids), {first.id, second.id})
        self.assertEqual(self.memory.count("agent-a"), 2)
        self.memory.consolidator.consolidate_duplicates("agent-a", delete_duplicates=True, keep="oldest")
        self.assertEqual(self.memory.count("agent-a"), 1)
        self.assertIsNotNone(self.memory.get_record("agent-a", first.id))

    def test_near_duplicate_detection_uses_explicit_threshold(self) -> None:
        self.memory.remember("agent-a", "one", "red blue green", ttl_seconds=0)
        self.memory.remember("agent-a", "two", "red blue yellow", ttl_seconds=0)
        self.assertEqual(self.memory.consolidator.detect_duplicates("agent-a", similarity_threshold=1.0), ())
        groups = self.memory.consolidator.detect_duplicates("agent-a", similarity_threshold=0.5)
        self.assertEqual(len(groups), 1)
        self.assertAlmostEqual(groups[0].similarity, 0.5)

    def test_promotion_and_deterministic_summary_preserve_provenance(self) -> None:
        episode = self.memory.record_episode(
            "agent-a", "task-1", "episode-1", "Collected evidence. Reviewed report.",
            event_sequence=("started", "completed"), ttl_seconds=0,
        )
        promoted = self.memory.promote("agent-a", episode.id, MemoryLayer.SEMANTIC)
        self.assertEqual(promoted.layer, MemoryLayer.SEMANTIC)
        self.assertEqual(promoted.provenance["promoted_from"], episode.id)
        self.assertEqual(promoted.events, episode.events)
        summary = self.memory.summarize(
            "agent-a",
            (episode.id, promoted.id),
            key="summary-1",
            summarizer=DeterministicMemorySummarizer(),
            target_layer=MemoryLayer.LONG_TERM,
            max_chars=80,
        )
        self.assertIn("Collected evidence.", summary.content)
        self.assertEqual(summary.provenance["source"], "memory_consolidation")
        self.assertEqual(summary.provenance["summarized_from"], (episode.id, promoted.id))
        task_summary = self.memory.summarize(
            "agent-a",
            (episode.id, promoted.id),
            key="working-summary",
            summarizer=DeterministicMemorySummarizer(),
            target_layer=MemoryLayer.WORKING,
            task_id="task-1",
            max_chars=80,
        )
        self.assertEqual(task_summary.layer, MemoryLayer.WORKING)
        self.assertEqual(task_summary.task_id, "task-1")

    def test_promotion_can_target_task_scoped_and_versioned_layers(self) -> None:
        source = self.memory.remember("agent-a", "source", "Reusable notes", ttl_seconds=0)
        episode = self.memory.promote(
            "agent-a", source.id, MemoryLayer.EPISODIC, task_id="task-promoted"
        )
        self.assertEqual(episode.task_id, "task-promoted")
        procedure = self.memory.promote("agent-a", source.id, MemoryLayer.PROCEDURAL)
        self.assertEqual(procedure.procedure_version, 1)

    def test_summarize_rejects_records_from_another_owner(self) -> None:
        record = self.memory.remember("agent-a", "one", "private note", ttl_seconds=0)
        with self.assertRaises(ValidationError):
            self.memory.summarize(
                "agent-b", (record.id,), key="bad", summarizer=DeterministicMemorySummarizer()
            )


if __name__ == "__main__":
    unittest.main()
