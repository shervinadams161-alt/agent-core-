"""Explicit opt-in adapters for every Agent Core subsystem."""
from __future__ import annotations

import time
from typing import Any, Callable

from .core import Scope, Tracer


def _first(args: tuple[Any,...], kwargs: dict[str,Any], name: str) -> Any:
    return args[0] if args else kwargs.get(name)


class _Adapter:
    def __init__(self, inner: Any, tracer: Tracer): self.inner,self.tracer=inner,tracer
    def _owner(self,args,kwargs,name='owner'):
        if _first(args,kwargs,name) != self.tracer.scope.owner: raise PermissionError('telemetry scope mismatch')
    def _scope(self,args,kwargs):
        value=_first(args,kwargs,'scope')
        if getattr(value,'owner',None) != self.tracer.scope.owner or getattr(value,'project',None) != self.tracer.scope.project: raise PermissionError('telemetry scope mismatch')
    def _invoke(self,kind: str,operation: str,method: Callable,*args: Any, result_status: Callable[[Any],str | None] | None = None, **kwargs: Any):
        with self.tracer.span(kind,operation) as span:
            result=method(*args,**kwargs)
            if result_status:
                status=result_status(result)
                if status is not None: span.outcome(status)
            return result


def _status(value: Any) -> str | None: return getattr(value,'status',None)
def _run_state(value: Any) -> str | None: return value.get('state') if isinstance(value,dict) else None


class ObservedMemoryStore(_Adapter):
    def _call(self,name,*args,**kwargs):
        self._owner(args,kwargs); return self._invoke('memory',name,getattr(self.inner,name),*args,**kwargs)
    def create(self,*a,**k): return self._call('create',*a,**k)
    def get(self,*a,**k): return self._call('get',*a,**k)
    def list(self,*a,**k): return self._call('list',*a,**k)
    def update(self,*a,**k): return self._call('update',*a,**k)
    def delete(self,*a,**k): return self._call('delete',*a,**k)
    def promote(self,*a,**k): return self._call('promote',*a,**k)
    def purge_expired(self,*a,**k): return self._call('purge_expired',*a,**k)
    def audit_log(self,*a,**k):
        self._owner(a,k); return self.inner.audit_log(*a,**k)


class ObservedMemoryRetriever(_Adapter):
    def search(self,*a,**k):
        self._owner(a,k); return self._invoke('memory','search',self.inner.search,*a,**k)


class ObservedToolEngine(_Adapter):
    def execute(self,*a,**k):
        self._owner(a,k,'principal')
        with self.tracer.span('tool','execute') as span:
            result=self.inner.execute(*a,**k); span.outcome(result.status)
            attempts=getattr(result,'attempts',0)
            if isinstance(attempts,int) and not isinstance(attempts,bool) and attempts>1: self.tracer.metric('execution.retries',attempts-1,{'kind':'tool','operation':'execute'})
            return result
    def health(self): return self.inner.health()


class ObservedWorkflowEngine(_Adapter):
    def _call(self,name,*a,**k):
        self._owner(a,k)
        return self._invoke('workflow',name,getattr(self.inner,name),*a,result_status=_run_state if name=='run' else None,**k)
    def start(self,*a,**k): return self._call('start',*a,**k)
    def run(self,*a,**k): return self._call('run',*a,**k)
    def approve(self,*a,**k): return self._call('approve',*a,**k)
    def request_cancel(self,*a,**k): return self._call('request_cancel',*a,**k)
    def resolve_interrupted(self,*a,**k): return self._call('resolve_interrupted',*a,**k)
    def rollback(self,*a,**k): return self._call('rollback',*a,**k)


class ObservedTaskExecutor(_Adapter):
    def execute(self,request):
        if getattr(request,'owner',None)!=self.tracer.scope.owner: raise PermissionError('telemetry scope mismatch')
        with self.tracer.span('task','execute') as span:
            queued=getattr(request,'queued_at',None)
            if isinstance(queued,(int,float)) and not isinstance(queued,bool):
                self.tracer.metric('queue.latency_ms',max(0.0,(time.monotonic()-queued)*1000),{'kind':'task','operation':'execute'})
            attempt=getattr(request,'attempt',1)
            if isinstance(attempt,int) and not isinstance(attempt,bool) and attempt>1: self.tracer.metric('execution.retries',1,{'kind':'task','operation':'execute'})
            if isinstance(getattr(request,'target',None),str) and request.target.startswith('agent:'):
                with self.tracer.span('agent','execute') as agent:
                    result=self.inner.execute(request); agent.outcome(result.status)
            else: result=self.inner.execute(request)
            span.outcome(result.status); return result


class ObservedKnowledgeIndex(_Adapter):
    def _call(self,name,*a,**k):
        self._scope(a,k); operation={'get_document':'get','get_chunk':'get','candidates':'retrieve'}.get(name,name)
        return self._invoke('knowledge',operation,getattr(self.inner,name),*a,**k)
    def ingest(self,*a,**k): return self._call('ingest',*a,**k)
    def get_document(self,*a,**k): return self._call('get_document',*a,**k)
    def get_chunk(self,*a,**k): return self._call('get_chunk',*a,**k)
    def candidates(self,*a,**k): return self._call('candidates',*a,**k)


class ObservedKnowledgeRetriever(_Adapter):
    def search(self,*a,**k):
        self._scope(a,k); return self._invoke('knowledge','search',self.inner.search,*a,**k)


class ObservedResearchStore(_Adapter):
    def _call(self,name,*a,**k):
        self._scope(a,k)
        op={'create_plan':'create','get_plan':'get','questions':'list','set_question_status':'update','evidence':'list','claims':'list'}.get(name,name)
        return self._invoke('knowledge',op,getattr(self.inner,name),*a,**k)
    def create_plan(self,*a,**k): return self._call('create_plan',*a,**k)
    def get_plan(self,*a,**k): return self._call('get_plan',*a,**k)
    def questions(self,*a,**k): return self._call('questions',*a,**k)
    def set_question_status(self,*a,**k): return self._call('set_question_status',*a,**k)
    def add_evidence(self,*a,**k): return self._call('add_evidence',*a,**k)
    def evidence(self,*a,**k): return self._call('evidence',*a,**k)
    def add_claim(self,*a,**k): return self._call('add_claim',*a,**k)
    def claims(self,*a,**k): return self._call('claims',*a,**k)


class ObservedResearchOrchestrator(_Adapter):
    def _call(self,name,*a,**k):
        self._scope(a,k); operation='search' if name=='contradictions' else name
        return self._invoke('knowledge',operation,getattr(self.inner,name),*a,**k)
    def plan(self,*a,**k): return self._call('plan',*a,**k)
    def gaps(self,*a,**k): return self._call('gaps',*a,**k)
    def progress(self,*a,**k): return self._call('progress',*a,**k)
    def evidence_plan(self,*a,**k): return self._call('evidence_plan',*a,**k)
    def contradictions(self,*a,**k): return self._call('contradictions',*a,**k)


class ObservedRAGPipeline(_Adapter):
    def answer(self,*a,**k):
        self._scope(a,k)
        with self.tracer.span('knowledge','answer') as span:
            result=self.inner.answer(*a,**k)
            if not result.evaluation.citation_valid or result.evaluation.issues: span.outcome('invalid_output')
            return result


def _tokens(tracer: Tracer,usage: Any,kind: str,operation: str):
    for attr,name in (('input_tokens','model.input_tokens'),('output_tokens','model.output_tokens')):
        value=getattr(usage,attr,None)
        if isinstance(value,int) and not isinstance(value,bool) and 0 <= value <= 10**12: tracer.metric(name,value,{'kind':kind,'operation':operation})


class ObservedModelRouter(_Adapter):
    def __init__(self,inner: Any,tracer: Tracer,*,capture_usage: bool=True):
        super().__init__(inner,tracer); self.capture_usage=capture_usage
    def route(self,*a,**k):
        self._owner(a,k,'account')
        with self.tracer.span('model','execute') as span:
            result=self.inner.route(*a,**k); span.outcome(result.status)
            if len(result.attempts)>1: self.tracer.metric('execution.retries',len(result.attempts)-1,{'kind':'model','operation':'execute'})
            if self.capture_usage and result.response is not None: _tokens(self.tracer,result.response.usage,'model','execute')
            return result
    def health(self,*a,**k):
        self._owner(a,k,'account'); return self.inner.health(*a,**k)


class ObservedProviderAdapter(_Adapter):
    def __init__(self,inner: Any,tracer: Tracer,*,capture_usage: bool=False):
        super().__init__(inner,tracer); self.capture_usage=capture_usage
    def generate(self,*a,**k):
        with self.tracer.span('provider','generate') as span:
            result=self.inner.generate(*a,**k); span.outcome(result.status)
            if self.capture_usage:
                response=getattr(result,'response',None)
                usage=getattr(response,'usage',None) or getattr(result,'usage',None)
                _tokens(self.tracer,usage,'provider','generate')
            return result
