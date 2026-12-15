"""Lexical retrieval: BM25 + importance + confidence + recency, deterministic."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from agent_core.memory.retrieval import (
    ScoringWeights,
    bm25_scores,
    document_terms,
    index_terms,
    rank_memories,
    recency_score,
    retention_value,
    tokenize,
)
from agent_core.models import MemoryRecord, MemoryScope, MemoryStatus

NOW = datetime(2026, 6, 1, tzinfo=UTC)


def _record(**overrides: Any) -> MemoryRecord:
    fields: dict[str, Any] = {
        "id": "mem_1",
        "agent_id": "agt_a",
        "session_id": None,
        "scope": MemoryScope.AGENT,
        "kind": "fact",
        "key": None,
        "content": "",
        "data": {},
        "tags": (),
        "importance": 0.5,
        "confidence": 1.0,
        "source": "test",
        "status": MemoryStatus.ACTIVE,
        "version": 1,
        "supersedes_id": None,
        "created_at": NOW,
        "updated_at": NOW,
        "expires_at": None,
    }
    fields.update(overrides)
    return MemoryRecord(**fields)


class TestTokenize:
    def test_lowercases_and_drops_punctuation(self) -> None:
        assert tokenize("Deploy-Window: Tuesdays, at 02:00 UTC!") == (
            "deploy",
            "window",
            "tuesdays",
            "at",
            "02",
            "00",
            "utc",
        )

    def test_index_terms_drop_function_words(self) -> None:
        assert index_terms("When is the deploy window?") == ("deploy", "window")
        assert index_terms("the is at") == ()

    def test_document_terms_cover_key_content_tags_and_data(self) -> None:
        terms = document_terms(
            _record(
                key="deploy_window",
                content="Tuesdays at 02:00",
                tags=("ops",),
                data={"channel": "slack", "retries": [1, 2]},
            )
        )
        for term in ("deploy_window", "tuesdays", "ops", "channel", "slack", "retries", "1", "2"):
            assert terms[term] >= 1


class TestBm25:
    def test_matching_document_scores_above_non_matching(self) -> None:
        docs = [{"deploy": 2, "window": 1}, {"lunch": 3}]
        scores = bm25_scores(docs, "deploy window")
        assert scores[0] > 0 and scores[1] == 0.0

    def test_rare_term_outweighs_common_term(self) -> None:
        docs = [{"common": 1, "rare": 1}, {"common": 1}, {"common": 1}]
        rare = bm25_scores(docs, "rare")
        common = bm25_scores(docs, "common")
        assert rare[0] > common[0] > 0
        assert rare[1] == rare[2] == 0.0

    def test_empty_query_or_corpus_scores_zero(self) -> None:
        assert bm25_scores([{"a": 1}], "") == [0.0]
        assert bm25_scores([], "a") == []

    def test_shared_function_words_are_not_a_match(self) -> None:
        docs = [{"lunch": 1, "menu": 1}, {"deploy": 1, "window": 1}]
        scores = bm25_scores(docs, "when is the deploy window")
        assert scores[0] == 0.0 and scores[1] > 0


class TestRanking:
    def test_lexical_match_wins_over_equal_signals(self) -> None:
        match = _record(id="mem_match", content="the deploy window is Tuesday")
        other = _record(id="mem_other", content="the lunch menu is pasta")
        ranked = rank_memories([other, match], "deploy window", now=NOW)
        assert [item.record.id for item in ranked] == ["mem_match", "mem_other"]
        assert ranked[0].components["lexical"] > 0
        assert ranked[1].components["lexical"] == 0.0

    def test_importance_breaks_ties_between_equally_matching_records(self) -> None:
        low = _record(id="mem_low", content="deploy window", importance=0.1)
        high = _record(id="mem_high", content="deploy window", importance=0.9)
        ranked = rank_memories([low, high], "deploy window", now=NOW)
        assert [item.record.id for item in ranked] == ["mem_high", "mem_low"]

    def test_recency_breaks_ties(self) -> None:
        old = _record(id="mem_old", content="deploy window", updated_at=NOW - timedelta(days=90))
        new = _record(id="mem_new", content="deploy window", updated_at=NOW)
        ranked = rank_memories([old, new], "deploy window", now=NOW)
        assert [item.record.id for item in ranked] == ["mem_new", "mem_old"]
        assert ranked[0].components["recency"] > ranked[1].components["recency"]

    def test_confidence_is_part_of_the_score(self) -> None:
        unsure = _record(id="mem_unsure", content="deploy window", confidence=0.2)
        sure = _record(id="mem_sure", content="deploy window", confidence=1.0)
        ranked = rank_memories([unsure, sure], "deploy window", now=NOW)
        assert ranked[0].record.id == "mem_sure"

    def test_empty_query_ranks_by_signals_only(self) -> None:
        important = _record(id="mem_i", content="x", importance=0.9)
        trivial = _record(id="mem_t", content="y", importance=0.1)
        ranked = rank_memories([trivial, important], "", now=NOW)
        assert [item.record.id for item in ranked] == ["mem_i", "mem_t"]
        assert all(item.components["lexical"] == 0.0 for item in ranked)

    def test_order_is_deterministic_regardless_of_input_order(self) -> None:
        records = [
            _record(id=f"mem_{i}", content="deploy window" if i % 2 else "lunch", importance=i / 10)
            for i in range(8)
        ]
        forward = [item.record.id for item in rank_memories(records, "deploy", now=NOW)]
        backward = [
            item.record.id for item in rank_memories(list(reversed(records)), "deploy", now=NOW)
        ]
        assert forward == backward

    def test_require_match_drops_non_matching_records_before_the_limit(self) -> None:
        records = [
            _record(id="mem_1", content="the lunch menu is pasta", importance=1.0),
            _record(
                id="mem_2", content="the deploy window is Tuesday", importance=0.0, confidence=0.0
            ),
        ]
        # the non-matching record outranks the match on the other signals alone
        assert [i.record.id for i in rank_memories(records, "deploy", now=NOW, limit=1)] == [
            "mem_1"
        ]
        strict = rank_memories(records, "deploy", now=NOW, limit=1, require_match=True)
        assert [item.record.id for item in strict] == ["mem_2"]
        # a query without searchable terms is a listing, not a filter
        for query in ("", "the is at"):
            listed = rank_memories(records, query, now=NOW, limit=5, require_match=True)
            assert {item.record.id for item in listed} == {"mem_1", "mem_2"}

    def test_limit_and_empty_input(self) -> None:
        records = [_record(id=f"mem_{i}", content="deploy") for i in range(5)]
        assert len(rank_memories(records, "deploy", now=NOW, limit=2)) == 2
        assert rank_memories(records, "deploy", now=NOW, limit=0) == []
        assert rank_memories([], "deploy", now=NOW) == []

    def test_scored_memory_serialises_score_and_components(self) -> None:
        item = rank_memories([_record(content="deploy")], "deploy", now=NOW)[0]
        payload = item.to_dict()
        assert payload["id"] == "mem_1"
        assert 0 < payload["score"] < 2
        assert set(payload["score_components"]) == {
            "lexical",
            "importance",
            "confidence",
            "recency",
        }


class TestSignals:
    def test_recency_halves_every_half_life(self) -> None:
        assert recency_score(NOW, now=NOW, half_life_days=30) == 1.0
        assert recency_score(NOW - timedelta(days=30), now=NOW, half_life_days=30) == 0.5
        # a clock slightly behind the record must not produce a score above 1
        assert recency_score(NOW + timedelta(days=1), now=NOW, half_life_days=30) == 1.0

    def test_retention_value_combines_importance_confidence_and_age(self) -> None:
        fresh = _record(importance=1.0, confidence=1.0)
        stale = _record(importance=1.0, confidence=1.0, updated_at=NOW - timedelta(days=60))
        assert retention_value(fresh, now=NOW) == 1.0
        assert retention_value(stale, now=NOW) == 0.25
        assert retention_value(_record(importance=0.0), now=NOW) == 0.0

    def test_weights_are_configurable(self) -> None:
        records = [_record(id="mem_a", content="deploy", importance=0.0)]
        default = rank_memories(records, "deploy", now=NOW)[0]
        no_lexical = rank_memories(records, "deploy", now=NOW, weights=ScoringWeights(lexical=0.0))[
            0
        ]
        assert no_lexical.score < default.score
