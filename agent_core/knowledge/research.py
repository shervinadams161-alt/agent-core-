"""Research plans, exact source evidence, structured claims and conflict reports."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from ..errors import NotFoundError, ValidationError
from ._json import dump_json
from .models import KnowledgeRetriever, KnowledgeScope, SearchQuery
from .store import SqliteKnowledgeIndex


class QuestionDecomposer(Protocol):
    def decompose(self, objective: str) -> Sequence[str]: ...


class RuleBasedDecomposer:
    """Simple deterministic segmentation; not semantic research planning."""

    def decompose(self, objective: str) -> list[str]:
        return [part.strip() for part in re.split(r"(?<=\?)\s+|[;\n]+", objective) if part.strip()]


class ResearchStore(Protocol):
    def create_plan(
        self, scope: KnowledgeScope, objective: str, questions: Sequence[str]
    ) -> str: ...

    def get_plan(self, scope: KnowledgeScope, plan_id: str) -> dict[str, Any] | None: ...

    def questions(self, scope: KnowledgeScope, plan_id: str) -> list[dict[str, Any]]: ...

    def add_evidence(
        self,
        scope: KnowledgeScope,
        plan_id: str,
        question_id: str,
        chunk_id: str,
        quote: str,
        *,
        quality: Mapping[str, Any] | None = None,
    ) -> str: ...

    def set_question_status(
        self, scope: KnowledgeScope, plan_id: str, question_id: str, status: str
    ) -> None: ...

    def evidence(self, scope: KnowledgeScope, plan_id: str) -> list[dict[str, Any]]: ...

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
    ) -> str: ...

    def claims(self, scope: KnowledgeScope, plan_id: str) -> list[dict[str, Any]]: ...


def _required_text(value: object, name: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
        raise ValidationError(f"{name} must be a non-empty string of at most {maximum} characters")
    return value


def _plan(conn: Any, scope: KnowledgeScope, plan_id: str) -> Any:
    if not isinstance(scope, KnowledgeScope):
        raise ValidationError("a trusted KnowledgeScope is required")
    row = conn.execute(
        "SELECT * FROM knowledge_research_plans WHERE owner=? AND project=? AND id=?",
        (scope.owner, scope.project, plan_id),
    ).fetchone()
    if row is None:
        raise NotFoundError("research plan not found", details={"plan_id": plan_id})
    return row


def _question(conn: Any, plan_id: str, question_id: str) -> Any:
    row = conn.execute(
        "SELECT * FROM knowledge_research_questions WHERE plan_id=? AND id=?",
        (plan_id, question_id),
    ).fetchone()
    if row is None:
        raise NotFoundError(
            "research question not found",
            details={"plan_id": plan_id, "question_id": question_id},
        )
    return row


class SqliteResearchStore:
    """Research records share the knowledge index's transaction and scope checks."""

    def __init__(self, index: SqliteKnowledgeIndex) -> None:
        if not isinstance(index, SqliteKnowledgeIndex):
            raise TypeError("a SqliteKnowledgeIndex is required")
        self.index = index

    @property
    def _db(self) -> Any:
        return self.index.database

    def create_plan(self, scope: KnowledgeScope, objective: str, questions: Sequence[str]) -> str:
        _required_text(objective, "objective", 10_000)
        if not isinstance(questions, list | tuple) or not 1 <= len(questions) <= 50:
            raise ValidationError("questions must contain 1..50 entries")
        checked: list[str] = []
        for question in questions:
            checked.append(_required_text(question, "question", 5000))
        plan_id = str(uuid.uuid4())
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO knowledge_research_plans "
                "(id,owner,project,objective,created_at) VALUES (?,?,?,?,?)",
                (plan_id, scope.owner, scope.project, objective, self.index.now()),
            )
            conn.executemany(
                "INSERT INTO knowledge_research_questions "
                "(id,plan_id,ordinal,question,status) VALUES (?,?,?,?,?)",
                [
                    (str(uuid.uuid4()), plan_id, ordinal, question, "open")
                    for ordinal, question in enumerate(checked)
                ],
            )
        return plan_id

    def get_plan(self, scope: KnowledgeScope, plan_id: str) -> dict[str, Any] | None:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT id,objective,created_at FROM knowledge_research_plans "
                "WHERE owner=? AND project=? AND id=?",
                (scope.owner, scope.project, plan_id),
            ).fetchone()
            return dict(row) if row is not None else None

    def questions(self, scope: KnowledgeScope, plan_id: str) -> list[dict[str, Any]]:
        with self._db.transaction() as conn:
            _plan(conn, scope, plan_id)
            rows = conn.execute(
                "SELECT q.id,q.ordinal,q.question,q.status,"
                "(SELECT COUNT(*) FROM knowledge_research_evidence e "
                " WHERE e.question_id=q.id AND e.plan_id=q.plan_id) AS evidence_count "
                "FROM knowledge_research_questions q WHERE q.plan_id=? ORDER BY q.ordinal",
                (plan_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def set_question_status(
        self, scope: KnowledgeScope, plan_id: str, question_id: str, status: str
    ) -> None:
        if status not in {"open", "answered"}:
            raise ValidationError("question status must be open or answered")
        with self._db.transaction() as conn:
            _plan(conn, scope, plan_id)
            _question(conn, plan_id, question_id)
            if (
                status == "answered"
                and not conn.execute(
                    "SELECT 1 FROM knowledge_research_evidence "
                    "WHERE plan_id=? AND question_id=? LIMIT 1",
                    (plan_id, question_id),
                ).fetchone()
            ):
                raise ValidationError("evidence is required before marking a question answered")
            conn.execute(
                "UPDATE knowledge_research_questions SET status=? WHERE plan_id=? AND id=?",
                (status, plan_id, question_id),
            )

    def add_evidence(
        self,
        scope: KnowledgeScope,
        plan_id: str,
        question_id: str,
        chunk_id: str,
        quote: str,
        *,
        quality: Mapping[str, Any] | None = None,
    ) -> str:
        _required_text(quote, "quote", 5000)
        if quality is None:
            quality = {}
        if not isinstance(quality, dict):
            raise ValidationError("quality must be an object")
        try:
            quality_json = dump_json(quality)
        except ValueError as exc:
            raise ValidationError("quality must be strict JSON") from exc
        if len(quality_json) > 10_000:
            raise ValidationError("quality metadata is too large")
        evidence_id = str(uuid.uuid4())
        with self._db.transaction() as conn:
            _plan(conn, scope, plan_id)
            _question(conn, plan_id, question_id)
            chunk = conn.execute(
                "SELECT c.text FROM knowledge_chunks c "
                "JOIN knowledge_documents d ON d.id=c.doc_id "
                "WHERE d.owner=? AND d.project=? AND c.id=?",
                (scope.owner, scope.project, chunk_id),
            ).fetchone()
            if chunk is None:
                raise NotFoundError("knowledge chunk not found", details={"chunk_id": chunk_id})
            if quote not in chunk["text"]:
                raise ValidationError("quote is not present in the source chunk")
            conn.execute(
                "INSERT INTO knowledge_research_evidence "
                "(id,plan_id,question_id,chunk_id,quote,quality,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    evidence_id,
                    plan_id,
                    question_id,
                    chunk_id,
                    quote,
                    quality_json,
                    self.index.now(),
                ),
            )
        return evidence_id

    def evidence(self, scope: KnowledgeScope, plan_id: str) -> list[dict[str, Any]]:
        with self._db.transaction() as conn:
            _plan(conn, scope, plan_id)
            rows = conn.execute(
                "SELECT e.id,e.question_id,e.chunk_id,e.quote,e.quality,e.created_at,"
                "d.id AS document_id,d.source_id,v.source_uri,v.version,"
                "v.raw_sha256,v.content_sha256,c.start_offset,c.end_offset "
                "FROM knowledge_research_evidence e "
                "JOIN knowledge_chunks c ON c.id=e.chunk_id "
                "JOIN knowledge_documents d ON d.id=c.doc_id "
                "JOIN knowledge_versions v ON v.doc_id=c.doc_id AND v.version=c.version "
                "WHERE e.plan_id=? AND d.owner=? AND d.project=? ORDER BY e.rowid",
                (plan_id, scope.owner, scope.project),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                item["quality"] = json.loads(item["quality"])
                result.append(item)
            return result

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
    ) -> str:
        for name, item in (
            ("subject", subject),
            ("predicate", predicate),
            ("value", value),
            ("uncertainty", uncertainty),
        ):
            _required_text(item, name, 5000)
        if (
            not isinstance(evidence_ids, list | tuple)
            or not 1 <= len(evidence_ids) <= 50
            or not all(isinstance(item, str) and item for item in evidence_ids)
            or len(set(evidence_ids)) != len(evidence_ids)
        ):
            raise ValidationError("evidence_ids must contain 1..50 unique identifiers")
        claim_id = str(uuid.uuid4())
        with self._db.transaction() as conn:
            _plan(conn, scope, plan_id)
            _question(conn, plan_id, question_id)
            for evidence_id in evidence_ids:
                if not conn.execute(
                    "SELECT 1 FROM knowledge_research_evidence "
                    "WHERE id=? AND plan_id=? AND question_id=?",
                    (evidence_id, plan_id, question_id),
                ).fetchone():
                    raise NotFoundError(
                        "evidence not found for this question", details={"evidence_id": evidence_id}
                    )
            conn.execute(
                "INSERT INTO knowledge_research_claims "
                "(id,plan_id,question_id,subject,predicate,value,uncertainty,created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    claim_id,
                    plan_id,
                    question_id,
                    subject,
                    predicate,
                    value,
                    uncertainty,
                    self.index.now(),
                ),
            )
            conn.executemany(
                "INSERT INTO knowledge_research_claim_evidence (claim_id,evidence_id) VALUES (?,?)",
                [(claim_id, evidence_id) for evidence_id in evidence_ids],
            )
        return claim_id

    def claims(self, scope: KnowledgeScope, plan_id: str) -> list[dict[str, Any]]:
        with self._db.transaction() as conn:
            _plan(conn, scope, plan_id)
            rows = conn.execute(
                "SELECT id,question_id,subject,predicate,value,uncertainty,created_at "
                "FROM knowledge_research_claims WHERE plan_id=? ORDER BY rowid",
                (plan_id,),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                item["evidence_ids"] = [
                    evidence[0]
                    for evidence in conn.execute(
                        "SELECT evidence_id FROM knowledge_research_claim_evidence "
                        "WHERE claim_id=? ORDER BY evidence_id",
                        (row["id"],),
                    ).fetchall()
                ]
                result.append(item)
            return result


# Compatibility spelling used by the prototype.
SQLiteResearchStore = SqliteResearchStore


def _norm(value: str) -> str:
    return " ".join(value.casefold().split())


def find_contradictions(claims: Sequence[Mapping[str, Any]]) -> list[list[dict[str, Any]]]:
    """Report differing values for exactly matching normalized subject/predicate."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for claim in claims:
        if not isinstance(claim, Mapping):
            raise ValueError("claims must be mappings")
        try:
            key = (_norm(claim["subject"]), _norm(claim["predicate"]))
            _norm(claim["value"])
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError("invalid claim") from exc
        groups.setdefault(key, []).append(dict(claim))
    result = [
        group for group in groups.values() if len({_norm(claim["value"]) for claim in group}) > 1
    ]
    result.sort(key=lambda group: (_norm(group[0]["subject"]), _norm(group[0]["predicate"])))
    return result


class ResearchOrchestrator:
    def __init__(
        self,
        store: ResearchStore,
        retriever: KnowledgeRetriever,
        decomposer: QuestionDecomposer | None = None,
    ) -> None:
        self.store = store
        self.retriever = retriever
        self.decomposer = decomposer or RuleBasedDecomposer()

    def plan(self, scope: KnowledgeScope, objective: str) -> str:
        _required_text(objective, "objective", 10_000)
        questions = self.decomposer.decompose(objective)
        return self.store.create_plan(scope, objective, questions)

    def gaps(self, scope: KnowledgeScope, plan_id: str) -> list[dict[str, Any]]:
        return [
            question
            for question in self.store.questions(scope, plan_id)
            if question["status"] != "answered" or question["evidence_count"] == 0
        ]

    def progress(self, scope: KnowledgeScope, plan_id: str) -> dict[str, int]:
        questions = self.store.questions(scope, plan_id)
        return {
            "total": len(questions),
            "answered": sum(question["status"] == "answered" for question in questions),
            "with_evidence": sum(question["evidence_count"] > 0 for question in questions),
            "gaps": sum(
                question["status"] != "answered" or question["evidence_count"] == 0
                for question in questions
            ),
        }

    def evidence_plan(
        self, scope: KnowledgeScope, plan_id: str, *, limit: int = 5
    ) -> list[dict[str, Any]]:
        """Return local search candidates; never collect evidence automatically."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValidationError("limit must be an integer in 1..100")
        return [
            {
                "question_id": question["id"],
                "query": question["question"],
                "candidates": self.retriever.search(
                    scope, SearchQuery(question["question"], limit=limit)
                ),
            }
            for question in self.gaps(scope, plan_id)
        ]

    def contradictions(self, scope: KnowledgeScope, plan_id: str) -> list[list[dict[str, Any]]]:
        return find_contradictions(self.store.claims(scope, plan_id))
