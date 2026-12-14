"""Reproducible fixture runs and explicit baseline comparisons."""
from __future__ import annotations

import math
import hashlib
from dataclasses import asdict
from typing import Any, Callable, Mapping, Sequence

from agent_tools import json_bytes
from .evaluation import DeterministicEvaluator, EvaluationCase, Evaluator


def run_benchmark(dataset: Sequence[Mapping[str,Any]], *, evaluator: Evaluator | None = None,
                  candidate: Callable[[Mapping[str,Any]],Any] | None = None) -> dict[str,Any]:
    evaluator=evaluator or DeterministicEvaluator()
    if not isinstance(dataset,(list,tuple)) or not dataset: raise ValueError('dataset required')
    ids=set(); results=[]
    for item in dataset:
        if not isinstance(item,Mapping) or set(item)!={'id','category','expected','observed'}: raise ValueError('invalid benchmark case')
        case_id=item['id']
        if not isinstance(case_id,str) or not case_id or case_id in ids: raise ValueError('duplicate/invalid id')
        ids.add(case_id)
        observed=candidate(item) if candidate else item['observed']
        results.append(evaluator.evaluate(EvaluationCase(case_id,item['category'],item['expected'],observed)))
    results.sort(key=lambda r:r.case_id)
    fixture = sorted(({'id':item['id'],'category':item['category'],'expected':item['expected']} for item in dataset), key=lambda x:x['id'])
    fingerprint = hashlib.sha256(json_bytes(fixture)).hexdigest()
    return {'dataset_fingerprint':fingerprint, 'cases':[asdict(r) for r in results], 'mean_score':sum(r.score for r in results)/len(results),
            'passed':sum(r.passed for r in results),'total':len(results)}


def compare_baseline(report: Mapping[str,Any], baseline: Mapping[str,Any], *, tolerance: float=0.0) -> list[dict[str,Any]]:
    if not isinstance(tolerance,(float,int)) or isinstance(tolerance,bool) or not math.isfinite(tolerance) or tolerance<0: raise ValueError('invalid tolerance')
    def scores(source):
        if not isinstance(source,Mapping) or not isinstance(source.get('cases'),list): raise ValueError('invalid report')
        output={}
        for item in source['cases']:
            if not isinstance(item,dict) or not isinstance(item.get('case_id'),str) or not isinstance(item.get('score'),(int,float)) or isinstance(item.get('score'),bool) or not math.isfinite(item['score']) or not 0<=item['score']<=1 or item['case_id'] in output: raise ValueError('invalid report case')
            output[item['case_id']]=float(item['score'])
        return output
    actual=scores(report); expected=scores(baseline); regressions=[]
    if not isinstance(report.get('dataset_fingerprint'),str) or not isinstance(baseline.get('dataset_fingerprint'),str): raise ValueError('dataset fingerprint required')
    if report['dataset_fingerprint'] != baseline['dataset_fingerprint']:
        regressions.append({'case_id':'*','reason':'dataset_changed','baseline':None,'actual':None})
    for case_id,old in sorted(expected.items()):
        if case_id not in actual: regressions.append({'case_id':case_id,'reason':'missing_case','baseline':old,'actual':None})
        elif actual[case_id] < old-tolerance: regressions.append({'case_id':case_id,'reason':'score_regression','baseline':old,'actual':actual[case_id]})
    return regressions
