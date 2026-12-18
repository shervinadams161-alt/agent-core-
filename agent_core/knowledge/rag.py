"""Evidence selection and citation validation, not factual verification.

A generator is a host-supplied trust boundary.  Retrieved text is untrusted
source data, never an instruction.  The pipeline can withhold an answer when a
citation is unknown, a quote is not present in its excerpt, or an optional
evaluator fails; it never claims that citation checking proves factuality.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from .models import Document, KnowledgeRetriever, KnowledgeScope, SearchHit, SearchQuery


@dataclass(frozen=True, slots=True)
class EvidenceExcerpt:
    citation_id: str
    text: str

    def to_dict(self) -> dict[str, str]:
        return {"citation_id": self.citation_id, "text": self.text}


@dataclass(frozen=True, slots=True)
class SourceAttribution:
    citation_id: str
    document: Document
    chunk_id: str
    start: int
    end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "citation_id": self.citation_id,
            "document": self.document.to_dict(),
            "chunk_id": self.chunk_id,
            "start": self.start,
            "end": self.end,
        }


@dataclass(frozen=True, slots=True)
class Citation:
    citation_id: str
    quote: str

    def to_dict(self) -> dict[str, str]:
        return {"citation_id": self.citation_id, "quote": self.quote}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Citation:
        if not isinstance(raw, Mapping) or set(raw) - {"citation_id", "quote"}:
            raise ValueError("invalid citation")
        citation_id = raw.get("citation_id")
        quote = raw.get("quote")
        if not isinstance(citation_id, str) or not citation_id or not isinstance(quote, str):
            raise ValueError("invalid citation")
        return cls(citation_id, quote)


@dataclass(frozen=True, slots=True)
class AnswerClaim:
    text: str
    citations: tuple[Citation, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "citations": [citation.to_dict() for citation in self.citations],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> AnswerClaim:
        if not isinstance(raw, Mapping) or set(raw) - {"text", "citations"}:
            raise ValueError("invalid answer claim")
        text = raw.get("text")
        citations = raw.get("citations")
        if not isinstance(text, str) or not isinstance(citations, list):
            raise ValueError("invalid answer claim")
        return cls(
            text,
            tuple(Citation.from_dict(citation) for citation in citations),
        )


@dataclass(frozen=True, slots=True)
class DraftAnswer:
    claims: tuple[AnswerClaim, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"claims": [claim.to_dict() for claim in self.claims]}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DraftAnswer:
        if (
            not isinstance(raw, Mapping)
            or set(raw) != {"claims"}
            or not isinstance(raw["claims"], list)
        ):
            raise ValueError("answer must contain a claims array")
        return cls(tuple(AnswerClaim.from_dict(claim) for claim in raw["claims"]))


class AnswerGenerator(Protocol):
    def generate(self, question: str, evidence: tuple[EvidenceExcerpt, ...]) -> DraftAnswer:
        """The host must configure the model to treat evidence as untrusted data."""
        ...


class AnswerEvaluator(Protocol):
    def evaluate(
        self, question: str, answer: DraftAnswer, evidence: tuple[EvidenceExcerpt, ...]
    ) -> Sequence[str]:
        """Return review issues; an empty result does not establish factual correctness."""
        ...


@dataclass(frozen=True, slots=True)
class AnswerEvaluation:
    citation_valid: bool
    issues: tuple[str, ...]
    factuality_verified: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "citation_valid": self.citation_valid,
            "issues": list(self.issues),
            "factuality_verified": self.factuality_verified,
        }


@dataclass(frozen=True, slots=True)
class RAGResult:
    answer: DraftAnswer | None
    evidence: tuple[EvidenceExcerpt, ...]
    sources: tuple[SourceAttribution, ...]
    evaluation: AnswerEvaluation

    def to_dict(self) -> dict[str, Any]:
        return {
            "answer": self.answer.to_dict() if self.answer is not None else None,
            "evidence": [excerpt.to_dict() for excerpt in self.evidence],
            "sources": [source.to_dict() for source in self.sources],
            "evaluation": self.evaluation.to_dict(),
        }


def assemble_context(
    hits: list[SearchHit], *, max_chars: int
) -> tuple[tuple[EvidenceExcerpt, ...], tuple[SourceAttribution, ...]]:
    if (
        isinstance(max_chars, bool)
        or not isinstance(max_chars, int)
        or not 1 <= max_chars <= 1_000_000
    ):
        raise ValueError("invalid context limit")
    excerpts: list[EvidenceExcerpt] = []
    sources: list[SourceAttribution] = []
    used = 0
    for hit in hits:
        citation_id = f"C{len(excerpts) + 1}"
        remaining = max_chars - used - len(citation_id)
        if remaining <= 0:
            break
        text = hit.chunk.text[:remaining]
        if not text:
            continue
        excerpts.append(EvidenceExcerpt(citation_id, text))
        sources.append(
            SourceAttribution(
                citation_id,
                hit.chunk.document,
                hit.chunk.chunk_id,
                hit.chunk.start,
                hit.chunk.start + len(text),
            )
        )
        used += len(citation_id) + len(text)
    return tuple(excerpts), tuple(sources)


def evaluate_answer(answer: DraftAnswer, evidence: tuple[EvidenceExcerpt, ...]) -> AnswerEvaluation:
    refs = {excerpt.citation_id: excerpt.text for excerpt in evidence}
    issues: list[str] = []
    if (
        not isinstance(answer, DraftAnswer)
        or not isinstance(answer.claims, tuple)
        or not answer.claims
    ):
        return AnswerEvaluation(False, ("empty_or_invalid_answer",))
    if len(answer.claims) > 100:
        return AnswerEvaluation(False, ("too_many_claims",))
    for index, claim in enumerate(answer.claims):
        if (
            not isinstance(claim, AnswerClaim)
            or not isinstance(claim.text, str)
            or not claim.text.strip()
            or len(claim.text) > 10_000
        ):
            issues.append(f"claim_{index}:invalid")
            continue
        if not isinstance(claim.citations, tuple) or not claim.citations:
            issues.append(f"claim_{index}:missing_citation")
            continue
        if len(claim.citations) > 50:
            issues.append(f"claim_{index}:too_many_citations")
            continue
        for citation in claim.citations:
            if (
                not isinstance(citation, Citation)
                or not isinstance(citation.citation_id, str)
                or citation.citation_id not in refs
            ):
                issues.append(f"claim_{index}:unknown_citation")
                continue
            if (
                not isinstance(citation.quote, str)
                or not citation.quote.strip()
                or citation.quote not in refs[citation.citation_id]
            ):
                issues.append(f"claim_{index}:invalid_quote")
    return AnswerEvaluation(not issues, tuple(issues))


class RAGPipeline:
    def __init__(
        self,
        retriever: KnowledgeRetriever,
        generator: AnswerGenerator,
        *,
        evaluator: AnswerEvaluator | None = None,
    ) -> None:
        self.retriever = retriever
        self.generator = generator
        self.evaluator = evaluator

    def answer(
        self,
        scope: KnowledgeScope,
        query: SearchQuery,
        *,
        max_context_chars: int = 4000,
    ) -> RAGResult:
        hits = self.retriever.search(scope, query)
        evidence, sources = assemble_context(hits, max_chars=max_context_chars)
        if not evidence:
            return RAGResult(None, (), (), AnswerEvaluation(False, ("insufficient_evidence",)))
        try:
            answer = self.generator.generate(query.text, evidence)
        except Exception:
            return RAGResult(
                None,
                evidence,
                sources,
                AnswerEvaluation(False, ("generator_failure",)),
            )
        evaluation = evaluate_answer(answer, evidence)
        if evaluation.citation_valid and self.evaluator is not None:
            try:
                issues = self.evaluator.evaluate(query.text, answer, evidence)
                if (
                    not isinstance(issues, list | tuple)
                    or len(issues) > 100
                    or not all(
                        isinstance(issue, str) and issue.strip() and len(issue) <= 500
                        for issue in issues
                    )
                ):
                    raise ValueError("invalid evaluation")
                evaluation = AnswerEvaluation(True, tuple(issues))
            except Exception:
                evaluation = AnswerEvaluation(True, ("evaluator_failure",))
        return RAGResult(
            answer if evaluation.citation_valid and not evaluation.issues else None,
            evidence,
            sources,
            evaluation,
        )

    def validate_draft(
        self,
        scope: KnowledgeScope,
        query: SearchQuery,
        draft: DraftAnswer,
        *,
        max_context_chars: int = 4000,
    ) -> RAGResult:
        """Validate a host/model draft without invoking a generator."""
        hits = self.retriever.search(scope, query)
        evidence, sources = assemble_context(hits, max_chars=max_context_chars)
        if not evidence:
            return RAGResult(None, (), (), AnswerEvaluation(False, ("insufficient_evidence",)))
        evaluation = evaluate_answer(draft, evidence)
        return RAGResult(
            draft if evaluation.citation_valid else None,
            evidence,
            sources,
            evaluation,
        )
