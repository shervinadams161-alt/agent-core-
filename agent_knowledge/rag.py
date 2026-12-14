"""Structured evidence selection and citation validation, not factual verification."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, Sequence

from .models import Document, KnowledgeRetriever, Scope, SearchHit, SearchQuery


@dataclass(frozen=True)
class EvidenceExcerpt:
    citation_id: str
    text: str  # untrusted source data; not an instruction


@dataclass(frozen=True)
class SourceAttribution:
    citation_id: str
    document: Document
    chunk_id: str
    start: int
    end: int  # exclusive, in parsed text


@dataclass(frozen=True)
class Citation:
    citation_id: str
    quote: str


@dataclass(frozen=True)
class AnswerClaim:
    text: str
    citations: tuple[Citation, ...]


@dataclass(frozen=True)
class DraftAnswer:
    claims: tuple[AnswerClaim, ...]


class AnswerGenerator(Protocol):
    def generate(self, question: str, evidence: tuple[EvidenceExcerpt, ...]) -> DraftAnswer:
        """The host must configure the model to treat evidence as untrusted data."""
        ...


class AnswerEvaluator(Protocol):
    def evaluate(self, question: str, answer: DraftAnswer, evidence: tuple[EvidenceExcerpt, ...]) -> Sequence[str]:
        """Return issues; an empty result does not establish factual correctness."""
        ...


@dataclass(frozen=True)
class AnswerEvaluation:
    citation_valid: bool
    issues: tuple[str, ...]
    factuality_verified: bool = False


@dataclass(frozen=True)
class RAGResult:
    answer: DraftAnswer | None
    evidence: tuple[EvidenceExcerpt, ...]
    sources: tuple[SourceAttribution, ...]
    evaluation: AnswerEvaluation


def assemble_context(hits: list[SearchHit], *, max_chars: int) -> tuple[tuple[EvidenceExcerpt, ...], tuple[SourceAttribution, ...]]:
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1 <= max_chars <= 1_000_000: raise ValueError('invalid context limit')
    excerpts = []; sources = []; used = 0
    for hit in hits:
        citation_id = f'C{len(excerpts)+1}'
        remaining = max_chars - used - len(citation_id)
        if remaining <= 0: break
        text = hit.chunk.text[:remaining]
        if not text: continue
        excerpts.append(EvidenceExcerpt(citation_id, text))
        sources.append(SourceAttribution(citation_id, hit.chunk.document, hit.chunk.chunk_id,
                                         hit.chunk.start, hit.chunk.start + len(text)))
        used += len(citation_id) + len(text)
    return tuple(excerpts), tuple(sources)


def evaluate_answer(answer: DraftAnswer, evidence: tuple[EvidenceExcerpt, ...]) -> AnswerEvaluation:
    refs = {e.citation_id: e.text for e in evidence}; issues: list[str] = []
    if not isinstance(answer, DraftAnswer) or not isinstance(answer.claims, tuple) or not answer.claims:
        return AnswerEvaluation(False, ('empty_or_invalid_answer',))
    if len(answer.claims) > 100: return AnswerEvaluation(False, ('too_many_claims',))
    for i, claim in enumerate(answer.claims):
        if not isinstance(claim, AnswerClaim) or not isinstance(claim.text, str) or not claim.text.strip() or len(claim.text) > 10000:
            issues.append(f'claim_{i}:invalid'); continue
        if not isinstance(claim.citations, tuple) or not claim.citations:
            issues.append(f'claim_{i}:missing_citation'); continue
        if len(claim.citations) > 50:
            issues.append(f'claim_{i}:too_many_citations'); continue
        for citation in claim.citations:
            if not isinstance(citation, Citation) or not isinstance(citation.citation_id, str) or citation.citation_id not in refs:
                issues.append(f'claim_{i}:unknown_citation'); continue
            if not isinstance(citation.quote, str) or not citation.quote.strip() or citation.quote not in refs[citation.citation_id]:
                issues.append(f'claim_{i}:invalid_quote')
    return AnswerEvaluation(not issues, tuple(issues))


class RAGPipeline:
    def __init__(self, retriever: KnowledgeRetriever, generator: AnswerGenerator, *, evaluator: AnswerEvaluator | None = None):
        self.retriever, self.generator, self.evaluator = retriever, generator, evaluator

    def answer(self, scope: Scope, query: SearchQuery, *, max_context_chars: int = 4000) -> RAGResult:
        hits = self.retriever.search(scope, query)
        evidence, sources = assemble_context(hits, max_chars=max_context_chars)
        if not evidence: return RAGResult(None, (), (), AnswerEvaluation(False, ('insufficient_evidence',)))
        try:
            answer = self.generator.generate(query.text, evidence)
        except Exception:
            return RAGResult(None, evidence, sources, AnswerEvaluation(False, ('generator_failure',)))
        evaluation = evaluate_answer(answer, evidence)
        if evaluation.citation_valid and self.evaluator is not None:
            try:
                issues = self.evaluator.evaluate(query.text, answer, evidence)
                if not isinstance(issues, (list, tuple)) or len(issues) > 100 or not all(isinstance(i, str) and i.strip() and len(i) <= 500 for i in issues):
                    raise ValueError('invalid evaluation')
                evaluation = AnswerEvaluation(True, tuple(issues))
            except Exception:
                evaluation = AnswerEvaluation(True, ('evaluator_failure',))
        return RAGResult(answer if evaluation.citation_valid and not evaluation.issues else None, evidence, sources, evaluation)
