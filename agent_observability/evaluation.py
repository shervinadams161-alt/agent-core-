"""Deterministic rubric-based evaluation; no model grader or hidden network calls."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from agent_tools import json_bytes


@dataclass(frozen=True)
class EvaluationCase:
    case_id: str
    category: str
    expected: Any
    observed: Any


@dataclass(frozen=True)
class EvaluationResult:
    case_id: str
    category: str
    passed: bool
    score: float
    reason: str


class Evaluator(Protocol):
    def evaluate(self, case: EvaluationCase) -> EvaluationResult: ...


def _strings(value: Any) -> list[str]:
    if not isinstance(value,list) or not all(isinstance(x,str) and x for x in value): raise ValueError('expected a string list')
    return value


def _edges(value: Any) -> set[tuple[str,str]]:
    if not isinstance(value,list) or not all(isinstance(x,list) and len(x)==2 and all(isinstance(v,str) and v for v in x) for x in value): raise ValueError('expected edge list')
    edges={tuple(x) for x in value}
    if len(edges)!=len(value): raise ValueError('duplicate edges')
    return edges


def _acyclic(edges: set[tuple[str,str]]) -> bool:
    children: dict[str,list[str]]={}
    for a,b in edges: children.setdefault(a,[]).append(b)
    done=set(); active=set()
    def visit(node):
        if node in active: return False
        if node in done: return True
        active.add(node)
        if not all(visit(x) for x in children.get(node,[])): return False
        active.remove(node); done.add(node); return True
    return all(visit(node) for node in list(children))


class DeterministicEvaluator:
    """Six explicit synthetic rubrics; scores do not imply real-world quality."""
    def evaluate(self,case: EvaluationCase) -> EvaluationResult:
        if not isinstance(case,EvaluationCase) or not isinstance(case.case_id,str) or not case.case_id or not isinstance(case.category,str): raise ValueError('invalid case')
        json_bytes(case.expected); json_bytes(case.observed)
        category=case.category; expected=case.expected; observed=case.observed
        if category=='task_completion':
            if not isinstance(expected,bool) or not isinstance(observed,bool): raise ValueError('completion must be boolean')
            score=float(expected == observed); reason='boolean_match'
        elif category=='output_quality':
            score=float(json_bytes(expected)==json_bytes(observed)); reason='exact_json_match'
        elif category=='tool_selection':
            allowed=_strings(expected)
            if not isinstance(observed,str): raise ValueError('tool must be a string')
            score=float(observed in allowed); reason='allowed_tool'
        elif category=='planning_quality':
            required,actual=_edges(expected),_edges(observed)
            score=(len(required & actual)/len(required) if required else 1.0) if _acyclic(actual) else 0.0
            reason='required_edges_acyclic'
        elif category=='memory_retrieval':
            if not isinstance(expected,dict) or set(expected)!={'relevant','k'}: raise ValueError('invalid retrieval rubric')
            relevant=set(_strings(expected['relevant'])); k=expected['k']; hits=_strings(observed)
            if not isinstance(k,int) or isinstance(k,bool) or k<1 or not relevant: raise ValueError('invalid retrieval rubric')
            score=len(relevant & set(hits[:k]))/len(relevant); reason='recall_at_k'
        elif category=='multi_agent_collaboration':
            roles=set(_strings(expected)); participants=set(_strings(observed))
            if not roles: raise ValueError('expected roles required')
            score=len(roles & participants)/len(roles); reason='required_role_coverage'
        else: raise ValueError('unknown evaluation category')
        return EvaluationResult(case.case_id,category,score==1.0,score,reason)
