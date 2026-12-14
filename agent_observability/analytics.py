"""Aggregate allowlisted telemetry into deterministic diagnostics."""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from .core import Scope, TelemetryStore

_ACTIONS={
    'timeout': 'Inspect deadlines, queueing and downstream latency; verify cancellation behavior.',
    'authorization': 'Review the authenticated identity, policy and approval configuration.',
    'validation': 'Check the declared input/output contracts and sanitized validation counters.',
    'unavailable': 'Check service availability and connectivity using approved diagnostics.',
    'budget': 'Review configured budget limits and reported or reserved usage.',
    'provider': 'Review provider health and retry/fallback policy without logging request data.',
    'conflict': 'Review optimistic concurrency, duplicate detection and idempotency policy.',
    'cancelled': 'Review cancellation requests and any uncertain side effects.',
    'unknown': 'Inspect authorized component diagnostics; the root cause is not established.',
    'none': 'No failure classification is available.',
}


def failure_analytics(store: TelemetryStore, scope: Scope, *, repeated_threshold: int = 2) -> list[dict[str,Any]]:
    if not isinstance(repeated_threshold,int) or isinstance(repeated_threshold,bool) or repeated_threshold < 1: raise ValueError('invalid threshold')
    groups: dict[tuple[str,str],list[dict[str,Any]]] = defaultdict(list)
    for span in store.spans(scope):
        if span['status']=='error': groups[(span['kind'],span['failure_class'] or 'unknown')].append(span)
    return [{'kind':kind,'failure_class':failure,'count':len(rows),'repeated':len(rows)>=repeated_threshold,
             'last_at':max(r['ended_at'] for r in rows if r['ended_at'] is not None),
             'root_cause':'unconfirmed','diagnostic':_ACTIONS.get(failure,_ACTIONS['unknown'])}
            for (kind,failure),rows in sorted(groups.items())]


def summarize(store: TelemetryStore, scope: Scope) -> dict[str,Any]:
    spans=store.spans(scope); completed=[s for s in spans if s['status'] is not None]
    result: dict[str,Any] = {'spans':len(spans),'completed':len(completed),
                            'success_rate':sum(s['status']=='ok' for s in completed)/len(completed) if completed else None,
                            'failure_rate':sum(s['status']=='error' for s in completed)/len(completed) if completed else None,
                            'metrics':{}}
    groups: dict[str,list[float]] = defaultdict(list)
    for metric in store.metrics(scope): groups[metric['name']].append(metric['value'])
    for name,values in sorted(groups.items()):
        result['metrics'][name]={'count':len(values),'sum':sum(values),'mean':sum(values)/len(values),'max':max(values)}
    return result
