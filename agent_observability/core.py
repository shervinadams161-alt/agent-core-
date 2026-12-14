"""Content-minimizing tracing, structured events and metrics."""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Protocol


@dataclass(frozen=True)
class Scope:
    owner: str
    project: str
    def __post_init__(self):
        if not isinstance(self.owner,str) or not self.owner.strip() or not isinstance(self.project,str) or not self.project.strip() or len(self.owner)>200 or len(self.project)>200:
            raise ValueError('trusted owner and project required')


KINDS = frozenset({'task','agent','tool','workflow','memory','knowledge','model','provider'})
OPERATIONS = frozenset({'create','get','list','update','delete','promote','purge_expired','search','execute','generate',
                        'start','run','approve','request_cancel','rollback','ingest','add_evidence','add_claim','plan',
                        'gaps','progress','evidence_plan','answer','retrieve','resolve_interrupted','health'})
STATUSES = frozenset({'ok','error','pending','cancelled'})
FAILURES = frozenset({'none','timeout','authorization','validation','unavailable','budget','provider','conflict','cancelled','unknown'})
LEVELS = {'DEBUG':10,'INFO':20,'WARNING':30,'ERROR':40}
EVENTS = frozenset({'started','completed','failed','retry','diagnostic','approval'})
METRICS = frozenset({'execution.count','execution.duration_ms','queue.latency_ms','process.peak_memory_bytes',
                     'model.input_tokens','model.output_tokens','provider.latency_ms','execution.retries'})

_SECRET_KEY = re.compile(r'(?i)(?:password|passwd|secret|token|authorization|api.?key|credential|cookie|private.?key|email|phone|address|prompt|content|text|header|body|query)')
_SECRET_VALUE = re.compile(r'(?i)(?:bearer\s+\S+|(?:api[_-]?key|password|secret|access[_-]?token)\s*[:=]\s*[^\s,;]+|\bsk-[a-z0-9_-]{8,}|[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}|-----BEGIN [^-]*PRIVATE KEY-----)')


def redact(value: Any) -> Any:
    """Best-effort helper for external callers, not the telemetry storage boundary."""
    if isinstance(value,dict):
        return {str(k): '[REDACTED]' if _SECRET_KEY.search(str(k)) else redact(v) for k,v in value.items()}
    if isinstance(value,(list,tuple)): return [redact(x) for x in value]
    if isinstance(value,str): return _SECRET_VALUE.sub('[REDACTED]',value)
    if isinstance(value,(int,float,bool)) or value is None: return value
    return '[FILTERED]'


def safe_attributes(attributes: Mapping[str,Any] | None) -> dict[str,Any]:
    """Only fixed enums and bounded counters survive. Arbitrary strings are never stored."""
    if not isinstance(attributes,Mapping): return {}
    allowed = {'kind':KINDS,'operation':OPERATIONS,'status':STATUSES,'failure_class':FAILURES}
    result: dict[str,Any] = {}
    for key,value in attributes.items():
        if key in allowed and isinstance(value,str) and value in allowed[key]: result[key] = value
        elif key in {'attempt','retry_count'} and isinstance(value,int) and not isinstance(value,bool) and 0 <= value <= 1_000_000: result[key] = value
    return result


def classify_failure(value: Any) -> str:
    """Classify by exception type or fixed status code, never exception text."""
    if isinstance(value,TimeoutError): return 'timeout'
    if isinstance(value,PermissionError): return 'authorization'
    if isinstance(value,(ConnectionError,)): return 'unavailable'
    if isinstance(value,BaseException) and type(value).__name__ in {'ConflictError','DuplicateError'}: return 'conflict'
    if isinstance(value,(ValueError,TypeError)): return 'validation'
    if isinstance(value,BaseException): return 'unknown'
    if not isinstance(value,str): return 'unknown'
    statuses = {
        'timeout':'timeout','timeout_unconfirmed':'timeout','cancelled_unconfirmed':'cancelled','cancelled':'cancelled',
        'denied':'authorization','governance_failure':'authorization','invalid_input':'validation','invalid_output':'validation',
        'invalid_response':'validation','invalid_request':'validation','budget_exceeded':'budget','budget_overrun':'budget','budget_failure':'budget',
        'unavailable':'unavailable','no_eligible_model':'unavailable','circuit_open':'unavailable','no_policy':'authorization',
        'conflict':'conflict','idempotency_conflict':'conflict','transient':'provider','provider_error':'provider','permanent':'provider',
        'tool_failure':'provider','runtime_failure':'provider','task_failed':'unknown','failed':'unknown','partial':'unknown','blocked':'unknown',
        'tracking_failure':'unknown','audit_failure':'unknown','resource_limit':'budget'}
    return statuses.get(value,'unknown')


def _peak_memory() -> float | None:
    try:
        import resource, sys
        size = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return float(size if sys.platform == 'darwin' else size * 1024)
    except (ImportError, OSError, ValueError): return None


@dataclass(frozen=True)
class TraceContext:
    scope: Scope
    trace_id: str
    span_id: str


_current: contextvars.ContextVar[TraceContext | None] = contextvars.ContextVar('agent_observability_context',default=None)


class TelemetryStore(Protocol):
    def begin_span(self, scope: Scope, span: Mapping[str,Any]) -> None: ...
    def finish_span(self, scope: Scope, span_id: str, data: Mapping[str,Any], metrics: list[Mapping[str,Any]]) -> None: ...
    def write_event(self, scope: Scope, event: Mapping[str,Any]) -> None: ...
    def write_metric(self, scope: Scope, metric: Mapping[str,Any]) -> None: ...
    def spans(self, scope: Scope, trace_id: str | None = None) -> list[dict[str,Any]]: ...
    def events(self, scope: Scope) -> list[dict[str,Any]]: ...
    def metrics(self, scope: Scope) -> list[dict[str,Any]]: ...
    def purge_before(self, scope: Scope, cutoff: datetime) -> dict[str,int]: ...


class Span:
    def __init__(self, tracer: Tracer, kind: str, operation: str):
        self.tracer,self.kind,self.operation = tracer,kind,operation
        self.status,self.failure_class = 'ok','none'
        self.start_mono = 0.0; self.trace_id = self.span_id = ''; self.parent_id: str | None = None
        self._token = None

    def __enter__(self):
        parent = _current.get()
        if parent and parent.scope != self.tracer.scope: parent = None
        self.trace_id = parent.trace_id if parent else uuid.uuid4().hex
        self.span_id = uuid.uuid4().hex; self.parent_id = parent.span_id if parent else None
        self.start_mono = self.tracer.tick()
        self._token = _current.set(TraceContext(self.tracer.scope,self.trace_id,self.span_id))
        self.tracer._call('begin_span',{'trace_id':self.trace_id,'span_id':self.span_id,'parent_id':self.parent_id,
                                         'kind':self.kind,'operation':self.operation,'started_at':self.tracer.now()})
        self.tracer.log('DEBUG','started',{'kind':self.kind,'operation':self.operation})
        return self

    def outcome(self, status: str) -> None:
        if status in {'ok','succeeded'}: self.status,self.failure_class = 'ok','none'
        elif status in {'created','running','waiting'}: self.status,self.failure_class = 'pending','none'
        elif status in {'cancelled','cancelled_unconfirmed'}: self.status,self.failure_class = 'cancelled','cancelled'
        else: self.status,self.failure_class = 'error',classify_failure(status)

    def __exit__(self, exc_type, exc, tb):
        if exc is not None: self.status,self.failure_class = 'error',classify_failure(exc)
        duration = max(0.0,(self.tracer.tick()-self.start_mono)*1000)
        attrs = {'kind':self.kind,'operation':self.operation,'status':self.status}
        metrics = [self.tracer._metric_data('execution.count',1,attrs),
                   self.tracer._metric_data('execution.duration_ms',duration,attrs)]
        if self.kind == 'provider': metrics.append(self.tracer._metric_data('provider.latency_ms',duration,attrs))
        try: peak = self.tracer.memory_sampler()
        except Exception: peak = None
        if isinstance(peak,(int,float)) and not isinstance(peak,bool) and math.isfinite(peak) and peak >= 0:
            metrics.append(self.tracer._metric_data('process.peak_memory_bytes',float(peak),attrs))
        self.tracer._call('finish_span',self.span_id,{'ended_at':self.tracer.now(),'duration_ms':duration,
                          'status':self.status,'failure_class':self.failure_class},metrics)
        self.tracer.log('ERROR' if self.status == 'error' else 'INFO','failed' if self.status == 'error' else 'completed',
                        {'kind':self.kind,'operation':self.operation,'status':self.status,'failure_class':self.failure_class})
        if self._token is not None: _current.reset(self._token)
        return False


class Tracer:
    def __init__(self, store: TelemetryStore, scope: Scope, *, min_level: str = 'INFO',
                 monotonic: Callable[[],float] = time.monotonic, now: Callable[[],datetime] | None = None,
                 memory_sampler: Callable[[],float | None] = _peak_memory):
        if not isinstance(scope,Scope) or min_level not in LEVELS: raise ValueError('invalid telemetry configuration')
        self.store,self.scope,self.min_level,self.monotonic,self.memory_sampler = store,scope,min_level,monotonic,memory_sampler
        self._now = now or (lambda: datetime.now(timezone.utc)); self._lock = threading.Lock(); self._dropped = 0

    def now(self) -> str:
        try:
            value = self._now()
            if value.tzinfo is None or value.utcoffset() is None: raise ValueError('timezone-aware clock required')
            return value.astimezone(timezone.utc).isoformat(timespec='microseconds')
        except Exception:
            with self._lock: self._dropped += 1
            return datetime.now(timezone.utc).isoformat(timespec='microseconds')

    def tick(self) -> float:
        try:
            value = self.monotonic()
            if not isinstance(value,(float,int)) or isinstance(value,bool) or not math.isfinite(value): raise ValueError('invalid monotonic clock')
            return float(value)
        except Exception:
            with self._lock: self._dropped += 1
            return time.monotonic()

    @property
    def dropped(self) -> int:
        with self._lock: return self._dropped

    def _call(self, method: str, *args: Any) -> None:
        try: getattr(self.store,method)(self.scope,*args)
        except Exception:
            with self._lock: self._dropped += 1

    def current_context(self) -> TraceContext | None:
        context = _current.get()
        return context if context and context.scope == self.scope else None

    @contextmanager
    def attach(self, context: TraceContext):
        """Attach a previously recorded, same-scope parent in another execution context."""
        if not isinstance(context,TraceContext) or context.scope != self.scope: raise ValueError('invalid trace scope')
        parents = self.store.spans(self.scope,context.trace_id)
        if not any(row['span_id'] == context.span_id for row in parents): raise ValueError('trace parent not found')
        token = _current.set(context)
        try: yield
        finally: _current.reset(token)

    def span(self, kind: str, operation: str) -> Span:
        if kind not in KINDS or operation not in OPERATIONS: raise ValueError('unknown telemetry operation')
        return Span(self,kind,operation)

    def _metric_data(self,name: str,value: float,attributes: Mapping[str,Any] | None) -> dict[str,Any]:
        context = _current.get()
        if context and context.scope != self.scope: context = None
        return {'name':name,'value':float(value),'attributes':safe_attributes(attributes),
                'trace_id':context.trace_id if context else None,'span_id':context.span_id if context else None,'at':self.now()}

    def metric(self,name: str,value: float,attributes: Mapping[str,Any] | None = None) -> None:
        if name not in METRICS or not isinstance(value,(float,int)) or isinstance(value,bool) or not math.isfinite(value) or value < 0: raise ValueError('invalid metric')
        self._call('write_metric',self._metric_data(name,value,attributes))

    def log(self,level: str,event: str,attributes: Mapping[str,Any] | None = None) -> None:
        if level not in LEVELS or event not in EVENTS: raise ValueError('invalid structured event')
        if LEVELS[level] < LEVELS[self.min_level]: return
        context = _current.get()
        if context and context.scope != self.scope: context = None
        self._call('write_event',{'level':level,'event':event,'attributes':safe_attributes(attributes),'at':self.now(),
                                  'trace_id':context.trace_id if context else None,'span_id':context.span_id if context else None})
