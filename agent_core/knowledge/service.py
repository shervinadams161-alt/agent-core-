"""Container-facing knowledge service and metadata-only audit events."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..clock import Clock, SystemClock
from ..errors import NotFoundError, ValidationError
from ..events.bus import EventBus
from ..events.contracts import Event, EventType
from .models import (
    Chunk,
    Document,
    KnowledgeScope,
    SearchHit,
    SearchQuery,
)
from .rag import (
    AnswerEvaluator,
    AnswerGenerator,
    DraftAnswer,
    RAGPipeline,
    RAGResult,
    assemble_context,
    evaluate_answer,
)
from .research import ResearchOrchestrator, SqliteResearchStore
from .retrieval import HybridKnowledgeRetriever
from .store import SqliteKnowledgeIndex


class KnowledgeService:
    """Compose ingestion, retrieval, RAG validation and research without duplicating state."""

    def __init__(
        self,
        index: SqliteKnowledgeIndex,
        retriever: HybridKnowledgeRetriever,
        research: SqliteResearchStore,
        orchestrator: ResearchOrchestrator,
        *,
        events: EventBus | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.index = index
        self.retriever = retriever
        self.research_store = research
        self.research = orchestrator
        self._events = events
        self._clock = clock or SystemClock()

    def _emit(
        self,
        event_type: str,
        aggregate_id: str,
        payload: Mapping[str, Any],
        trace_id: str | None,
    ) -> None:
        if self._events is None:
            return
        self._events.emit(
            Event(
                event_type=event_type,
                aggregate_type="knowledge",
                aggregate_id=aggregate_id,
                payload=dict(payload),
                trace_id=trace_id,
                occurred_at=self._clock.now(),
            )
        )

    @staticmethod
    def _validation(exc: ValueError) -> ValidationError:
        return ValidationError(str(exc) or "invalid knowledge request")

    def ingest(
        self,
        scope: KnowledgeScope,
        source_id: str,
        data: bytes,
        format: str,
        *,
        source_uri: str = "",
        metadata: Mapping[str, Any] | None = None,
        trace_id: str | None = None,
    ) -> Document:
        try:
            document = self.index.ingest(
                scope,
                source_id,
                data,
                format,
                source_uri=source_uri,
                metadata=metadata,
            )
        except ValueError as exc:
            raise self._validation(exc) from exc
        self._emit(
            EventType.KNOWLEDGE_DOCUMENT_INGESTED,
            document.document_id,
            {
                "owner": scope.owner,
                "project": scope.project,
                "source_id": document.source_id,
                "version": document.version,
                "format": document.format,
            },
            trace_id,
        )
        return document

    def get_document(
        self, scope: KnowledgeScope, document_id: str, version: int | None = None
    ) -> Document | None:
        try:
            return self.index.get_document(scope, document_id, version)
        except ValueError as exc:
            raise self._validation(exc) from exc

    def get_chunk(self, scope: KnowledgeScope, chunk_id: str) -> Chunk | None:
        try:
            return self.index.get_chunk(scope, chunk_id)
        except ValueError as exc:
            raise self._validation(exc) from exc

    def search(self, scope: KnowledgeScope, query: SearchQuery) -> list[SearchHit]:
        return self.retriever.search(scope, query)

    def create_research(
        self,
        scope: KnowledgeScope,
        objective: str,
        questions: Sequence[str] | None = None,
        *,
        trace_id: str | None = None,
    ) -> str:
        try:
            plan_id = (
                self.research.plan(scope, objective)
                if questions is None
                else self.research_store.create_plan(scope, objective, questions)
            )
        except ValueError as exc:
            raise self._validation(exc) from exc
        self._emit(
            EventType.KNOWLEDGE_RESEARCH_PLAN_CREATED,
            plan_id,
            {"owner": scope.owner, "project": scope.project},
            trace_id,
        )
        return plan_id

    def get_research(self, scope: KnowledgeScope, plan_id: str) -> dict[str, Any]:
        plan = self.research_store.get_plan(scope, plan_id)
        if plan is None:
            raise NotFoundError("research plan not found", details={"plan_id": plan_id})
        questions = self.research_store.questions(scope, plan_id)
        evidence = self.research_store.evidence(scope, plan_id)
        claims = self.research_store.claims(scope, plan_id)
        return {
            "plan": plan,
            "questions": questions,
            "evidence": evidence,
            "claims": claims,
            "progress": self.research.progress(scope, plan_id),
            "contradictions": self.research.contradictions(scope, plan_id),
        }

    def evidence_plan(
        self, scope: KnowledgeScope, plan_id: str, *, limit: int = 5
    ) -> list[dict[str, Any]]:
        return [
            {
                "question_id": item["question_id"],
                "query": item["query"],
                "candidates": [hit.to_dict() for hit in item["candidates"]],
            }
            for item in self.research.evidence_plan(scope, plan_id, limit=limit)
        ]

    def add_evidence(
        self,
        scope: KnowledgeScope,
        plan_id: str,
        question_id: str,
        chunk_id: str,
        quote: str,
        *,
        quality: Mapping[str, Any] | None = None,
        trace_id: str | None = None,
    ) -> str:
        evidence_id = self.research_store.add_evidence(
            scope, plan_id, question_id, chunk_id, quote, quality=quality
        )
        self._emit(
            EventType.KNOWLEDGE_EVIDENCE_ADDED,
            plan_id,
            {
                "owner": scope.owner,
                "project": scope.project,
                "question_id": question_id,
                "chunk_id": chunk_id,
                "evidence_id": evidence_id,
            },
            trace_id,
        )
        return evidence_id

    def set_question_status(
        self,
        scope: KnowledgeScope,
        plan_id: str,
        question_id: str,
        status: str,
        *,
        trace_id: str | None = None,
    ) -> None:
        self.research_store.set_question_status(scope, plan_id, question_id, status)
        self._emit(
            EventType.KNOWLEDGE_QUESTION_STATUS_CHANGED,
            plan_id,
            {
                "owner": scope.owner,
                "project": scope.project,
                "question_id": question_id,
                "status": status,
            },
            trace_id,
        )

    def add_claim(
        self,
        scope: KnowledgeScope,
        plan_id: str,
        question_id: str,
        *,
        subject: str,
        predicate: str,
        value: str,
        evidence_ids: Sequence[str],
        uncertainty: str = "unassessed",
        trace_id: str | None = None,
    ) -> str:
        claim_id = self.research_store.add_claim(
            scope,
            plan_id,
            question_id,
            subject=subject,
            predicate=predicate,
            value=value,
            evidence_ids=evidence_ids,
            uncertainty=uncertainty,
        )
        self._emit(
            EventType.KNOWLEDGE_CLAIM_ADDED,
            plan_id,
            {
                "owner": scope.owner,
                "project": scope.project,
                "question_id": question_id,
                "claim_id": claim_id,
                "evidence_ids": list(evidence_ids),
            },
            trace_id,
        )
        return claim_id

    def answer(
        self,
        scope: KnowledgeScope,
        query: SearchQuery,
        generator: AnswerGenerator,
        *,
        evaluator: AnswerEvaluator | None = None,
        max_context_chars: int = 4000,
    ) -> RAGResult:
        return RAGPipeline(self.retriever, generator, evaluator=evaluator).answer(
            scope, query, max_context_chars=max_context_chars
        )

    def validate_answer(
        self,
        scope: KnowledgeScope,
        query: SearchQuery,
        draft: DraftAnswer,
        *,
        max_context_chars: int = 4000,
    ) -> RAGResult:
        """Validate citations against freshly retrieved, scoped evidence."""
        try:
            hits = self.retriever.search(scope, query)
            evidence, sources = assemble_context(hits, max_chars=max_context_chars)
        except ValueError as exc:
            raise self._validation(exc) from exc
        if not evidence:
            from .rag import AnswerEvaluation

            return RAGResult(None, (), (), AnswerEvaluation(False, ("insufficient_evidence",)))
        evaluation = evaluate_answer(draft, evidence)
        return RAGResult(
            draft if evaluation.citation_valid else None,
            evidence,
            sources,
            evaluation,
        )
