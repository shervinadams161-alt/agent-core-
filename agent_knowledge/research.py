"""Research plans, evidence, structured claims and conservative conflict reports."""
from __future__ import annotations

import json
import re
import uuid
from typing import Any, Mapping, Protocol, Sequence

from agent_tools import json_bytes
from .index import SQLiteKnowledgeIndex, _dump, _now, _scope
from .models import KnowledgeRetriever, Scope, SearchQuery


class QuestionDecomposer(Protocol):
    def decompose(self, objective: str) -> Sequence[str]: ...


class RuleBasedDecomposer:
    """Simple deterministic segmentation; not semantic research planning."""
    def decompose(self, objective: str) -> list[str]:
        return [part.strip() for part in re.split(r'(?<=\?)\s+|[;\n]+', objective) if part.strip()]


class ResearchStore(Protocol):
    def create_plan(self, scope: Scope, objective: str, questions: Sequence[str]) -> str: ...
    def get_plan(self, scope: Scope, plan_id: str) -> dict[str, Any] | None: ...
    def questions(self, scope: Scope, plan_id: str) -> list[dict[str, Any]]: ...
    def add_evidence(self, scope: Scope, plan_id: str, question_id: str, chunk_id: str, quote: str, **kwargs: Any) -> str: ...
    def set_question_status(self, scope: Scope, plan_id: str, question_id: str, status: str) -> None: ...
    def evidence(self, scope: Scope, plan_id: str) -> list[dict[str, Any]]: ...
    def add_claim(self, scope: Scope, plan_id: str, question_id: str, **kwargs: Any) -> str: ...
    def claims(self, scope: Scope, plan_id: str) -> list[dict[str, Any]]: ...


class SQLiteResearchStore:
    """Research records live alongside the index for transactional scope checks."""
    def __init__(self, index: SQLiteKnowledgeIndex):
        self.index = index
        with index._connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS kr_schema(version INTEGER NOT NULL);
                INSERT INTO kr_schema SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM kr_schema);
                CREATE TABLE IF NOT EXISTS kr_plans(
                  id TEXT PRIMARY KEY, owner TEXT NOT NULL, project TEXT NOT NULL, objective TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS kr_scope ON kr_plans(owner,project);
                CREATE TABLE IF NOT EXISTS kr_questions(
                  id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, ordinal INTEGER NOT NULL, question TEXT NOT NULL, status TEXT NOT NULL,
                  FOREIGN KEY(plan_id) REFERENCES kr_plans(id));
                CREATE TABLE IF NOT EXISTS kr_evidence(
                  id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, question_id TEXT NOT NULL, chunk_id TEXT NOT NULL,
                  quote TEXT NOT NULL, quality TEXT NOT NULL, created_at TEXT NOT NULL,
                  FOREIGN KEY(plan_id) REFERENCES kr_plans(id), FOREIGN KEY(question_id) REFERENCES kr_questions(id),
                  FOREIGN KEY(chunk_id) REFERENCES ki_chunks(id));
                CREATE TABLE IF NOT EXISTS kr_claims(
                  id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, question_id TEXT NOT NULL, subject TEXT NOT NULL,
                  predicate TEXT NOT NULL, value TEXT NOT NULL, uncertainty TEXT NOT NULL, created_at TEXT NOT NULL,
                  FOREIGN KEY(plan_id) REFERENCES kr_plans(id), FOREIGN KEY(question_id) REFERENCES kr_questions(id));
                CREATE TABLE IF NOT EXISTS kr_claim_evidence(
                  claim_id TEXT NOT NULL, evidence_id TEXT NOT NULL, PRIMARY KEY(claim_id,evidence_id),
                  FOREIGN KEY(claim_id) REFERENCES kr_claims(id), FOREIGN KEY(evidence_id) REFERENCES kr_evidence(id));
            ''')
            if db.execute('SELECT version FROM kr_schema').fetchone()[0] != 1: raise RuntimeError('unsupported research schema')

    @staticmethod
    def _plan(db, scope: Scope, plan_id: str):
        scope = _scope(scope)
        row = db.execute('SELECT * FROM kr_plans WHERE owner=? AND project=? AND id=?', (scope.owner,scope.project,plan_id)).fetchone()
        if not row: raise LookupError('research plan not found')
        return row

    @staticmethod
    def _question(db, plan_id: str, question_id: str):
        row = db.execute('SELECT * FROM kr_questions WHERE plan_id=? AND id=?', (plan_id,question_id)).fetchone()
        if not row: raise LookupError('research question not found')
        return row

    def create_plan(self, scope: Scope, objective: str, questions: Sequence[str]) -> str:
        scope = _scope(scope)
        if not isinstance(objective, str) or not objective.strip() or len(objective) > 10000: raise ValueError('invalid objective')
        if not isinstance(questions, (list,tuple)) or not 1 <= len(questions) <= 50 or not all(isinstance(q,str) and q.strip() and len(q) <= 5000 for q in questions): raise ValueError('invalid questions')
        plan = str(uuid.uuid4())
        with self.index._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO kr_plans VALUES (?,?,?,?,?)', (plan,scope.owner,scope.project,objective,_now()))
            db.executemany('INSERT INTO kr_questions VALUES (?,?,?,?,?)', [(str(uuid.uuid4()),plan,i,q,'open') for i,q in enumerate(questions)])
        return plan

    def get_plan(self, scope: Scope, plan_id: str) -> dict[str, Any] | None:
        scope = _scope(scope)
        with self.index._connect() as db:
            row = db.execute('SELECT id,objective,created_at FROM kr_plans WHERE owner=? AND project=? AND id=?', (scope.owner,scope.project,plan_id)).fetchone()
            return dict(row) if row else None

    def questions(self, scope: Scope, plan_id: str) -> list[dict[str, Any]]:
        with self.index._connect() as db:
            self._plan(db,scope,plan_id)
            rows = db.execute('SELECT q.id,q.ordinal,q.question,q.status,(SELECT COUNT(*) FROM kr_evidence e WHERE e.question_id=q.id AND e.plan_id=q.plan_id) AS evidence_count FROM kr_questions q WHERE q.plan_id=? ORDER BY q.ordinal', (plan_id,)).fetchall()
            return [dict(row) for row in rows]

    def set_question_status(self, scope: Scope, plan_id: str, question_id: str, status: str) -> None:
        if status not in {'open','answered'}: raise ValueError('invalid question status')
        with self.index._connect() as db:
            db.execute('BEGIN IMMEDIATE'); self._plan(db,scope,plan_id); self._question(db,plan_id,question_id)
            if status == 'answered' and not db.execute('SELECT 1 FROM kr_evidence WHERE plan_id=? AND question_id=? LIMIT 1', (plan_id,question_id)).fetchone(): raise ValueError('evidence required before marking answered')
            db.execute('UPDATE kr_questions SET status=? WHERE plan_id=? AND id=?', (status,plan_id,question_id))

    def add_evidence(self, scope: Scope, plan_id: str, question_id: str, chunk_id: str, quote: str, *, quality: Mapping[str, Any] | None = None) -> str:
        scope = _scope(scope)
        if not isinstance(quote,str) or not quote.strip() or len(quote)>5000: raise ValueError('invalid quote')
        if quality is None: quality = {}
        if not isinstance(quality,dict) or len(json_bytes(quality)) > 10000: raise ValueError('invalid quality metadata')
        evidence_id = str(uuid.uuid4())
        with self.index._connect() as db:
            db.execute('BEGIN IMMEDIATE'); self._plan(db,scope,plan_id); self._question(db,plan_id,question_id)
            chunk = db.execute('SELECT c.text FROM ki_chunks c JOIN ki_documents d ON d.id=c.doc_id WHERE d.owner=? AND d.project=? AND c.id=?', (scope.owner,scope.project,chunk_id)).fetchone()
            if chunk is None: raise LookupError('chunk not found')
            if quote not in chunk['text']: raise ValueError('quote is not present in source')
            db.execute('INSERT INTO kr_evidence VALUES (?,?,?,?,?,?,?)', (evidence_id,plan_id,question_id,chunk_id,quote,_dump(quality),_now()))
        return evidence_id

    def evidence(self, scope: Scope, plan_id: str) -> list[dict[str, Any]]:
        with self.index._connect() as db:
            self._plan(db,scope,plan_id)
            rows = db.execute('''SELECT e.id,e.question_id,e.chunk_id,e.quote,e.quality,e.created_at,
                                        d.id AS document_id,d.source_id,v.source_uri,v.version,v.raw_sha256,v.content_sha256,c.start_offset,c.end_offset
                                 FROM kr_evidence e JOIN ki_chunks c ON c.id=e.chunk_id
                                 JOIN ki_documents d ON d.id=c.doc_id JOIN ki_versions v ON v.doc_id=c.doc_id AND v.version=c.version
                                 WHERE e.plan_id=? AND d.owner=? AND d.project=? ORDER BY e.rowid''', (plan_id,scope.owner,scope.project)).fetchall()
            result = [dict(row) for row in rows]
            for row in result: row['quality'] = json.loads(row['quality'])
            return result

    def add_claim(self, scope: Scope, plan_id: str, question_id: str, *, subject: str, predicate: str,
                  value: str, evidence_ids: Sequence[str], uncertainty: str = 'unassessed') -> str:
        if any(not isinstance(s,str) or not s.strip() or len(s)>5000 for s in (subject,predicate,value,uncertainty)): raise ValueError('invalid claim')
        if not isinstance(evidence_ids,(tuple,list)) or not 1 <= len(evidence_ids) <= 50 or not all(isinstance(e,str) and e for e in evidence_ids) or len(set(evidence_ids)) != len(evidence_ids): raise ValueError('evidence required')
        claim = str(uuid.uuid4())
        with self.index._connect() as db:
            db.execute('BEGIN IMMEDIATE'); self._plan(db,scope,plan_id); self._question(db,plan_id,question_id)
            for evidence_id in evidence_ids:
                if not db.execute('SELECT 1 FROM kr_evidence WHERE id=? AND plan_id=? AND question_id=?', (evidence_id,plan_id,question_id)).fetchone(): raise LookupError('evidence not found')
            db.execute('INSERT INTO kr_claims VALUES (?,?,?,?,?,?,?,?)', (claim,plan_id,question_id,subject,predicate,value,uncertainty,_now()))
            db.executemany('INSERT INTO kr_claim_evidence VALUES (?,?)', [(claim,eid) for eid in evidence_ids])
        return claim

    def claims(self, scope: Scope, plan_id: str) -> list[dict[str, Any]]:
        with self.index._connect() as db:
            self._plan(db,scope,plan_id)
            rows = db.execute('SELECT id,question_id,subject,predicate,value,uncertainty,created_at FROM kr_claims WHERE plan_id=? ORDER BY rowid', (plan_id,)).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item['evidence_ids'] = [r[0] for r in db.execute('SELECT evidence_id FROM kr_claim_evidence WHERE claim_id=? ORDER BY evidence_id', (row['id'],))]
                result.append(item)
            return result


def _norm(value: str) -> str: return ' '.join(value.casefold().split())


def find_contradictions(claims: Sequence[Mapping[str, Any]]) -> list[list[dict[str, Any]]]:
    """Report differing values for exactly matching normalized subject/predicate."""
    groups: dict[tuple[str,str], list[dict[str, Any]]] = {}
    for claim in claims:
        key = (_norm(claim['subject']), _norm(claim['predicate']))
        groups.setdefault(key,[]).append(dict(claim))
    return [group for group in groups.values() if len({_norm(c['value']) for c in group}) > 1]


class ResearchOrchestrator:
    def __init__(self, store: ResearchStore, retriever: KnowledgeRetriever, decomposer: QuestionDecomposer | None = None):
        self.store, self.retriever, self.decomposer = store, retriever, decomposer or RuleBasedDecomposer()

    def plan(self, scope: Scope, objective: str) -> str:
        if not isinstance(objective,str) or not objective.strip() or len(objective) > 10000: raise ValueError('invalid objective')
        questions = self.decomposer.decompose(objective)
        return self.store.create_plan(scope,objective,questions)

    def gaps(self, scope: Scope, plan_id: str) -> list[dict[str, Any]]:
        return [q for q in self.store.questions(scope,plan_id) if q['status'] != 'answered' or q['evidence_count'] == 0]

    def progress(self, scope: Scope, plan_id: str) -> dict[str, int]:
        questions = self.store.questions(scope,plan_id)
        return {'total': len(questions), 'answered': sum(q['status'] == 'answered' for q in questions),
                'with_evidence': sum(q['evidence_count'] > 0 for q in questions),
                'gaps': sum(q['status'] != 'answered' or q['evidence_count'] == 0 for q in questions)}

    def evidence_plan(self, scope: Scope, plan_id: str, *, limit: int = 5) -> list[dict[str, Any]]:
        """Return local search queries and candidate hits; does not collect evidence automatically."""
        return [{'question_id': q['id'], 'query': q['question'],
                 'candidates': self.retriever.search(scope, SearchQuery(q['question'], limit=limit))} for q in self.gaps(scope,plan_id)]

    def contradictions(self, scope: Scope, plan_id: str) -> list[list[dict[str, Any]]]:
        return find_contradictions(self.store.claims(scope,plan_id))
