"""Capability-aware model routing with conservative budget reservations."""
from __future__ import annotations

import copy
import contextvars
import hashlib
import math
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Mapping

from agent_tools import json_bytes, validate
from .budget import BudgetExceeded, BudgetLedger, Reservation, _money
from .contracts import CostEstimator, ModelInfo, ModelRequest, ModelResponse, ProviderAdapter, ProviderInfo, ProviderOutcome, Usage
from .health import AttemptRecord, CircuitBreaker, CircuitPermit, PerformanceStore
from .registry import ModelRegistry


@dataclass(frozen=True)
class RoutingPolicy:
    priority: str = 'quality'  # quality, latency, balanced
    preferred_providers: tuple[str, ...] = ()
    max_total_attempts: int = 3
    max_attempts_per_model: int = 1
    per_attempt_timeout: float = 10.0
    total_timeout: float = 30.0
    max_input_tokens: int = 100000
    max_output_tokens: int = 4096
    max_cost_per_attempt: Decimal | None = None
    allow_fallback: bool = True
    retry_timeouts: bool = False
    quality_weight: float = 0.5
    latency_weight: float = 0.5

    def __post_init__(self):
        from .contracts import identifier
        if self.priority not in {'quality','latency','balanced'} or not isinstance(self.preferred_providers,tuple) or not all(identifier(p) for p in self.preferred_providers) or len(set(self.preferred_providers)) != len(self.preferred_providers): raise ValueError('invalid routing priority')
        if any(not isinstance(v,int) or isinstance(v,bool) or v < 1 for v in (self.max_total_attempts,self.max_attempts_per_model,self.max_input_tokens,self.max_output_tokens)) or self.max_total_attempts > 20 or self.max_attempts_per_model > 10: raise ValueError('invalid policy limits')
        if any(not isinstance(v,(int,float)) or isinstance(v,bool) or not math.isfinite(v) or v <= 0 for v in (self.per_attempt_timeout,self.total_timeout)): raise ValueError('invalid timeout')
        if not _money(self.max_cost_per_attempt) or not isinstance(self.allow_fallback,bool) or not isinstance(self.retry_timeouts,bool): raise ValueError('invalid policy')
        if any(not isinstance(v,(int,float)) or isinstance(v,bool) or not math.isfinite(v) or v < 0 for v in (self.quality_weight,self.latency_weight)) or self.quality_weight + self.latency_weight <= 0: raise ValueError('invalid weights')


@dataclass(frozen=True)
class AttemptSummary:
    provider_id: str
    model_id: str
    status: str
    fallback: bool


@dataclass(frozen=True)
class RoutingResult:
    status: str
    response: ModelResponse | None = None
    provider_id: str | None = None
    model_id: str | None = None
    attempts: tuple[AttemptSummary, ...] = ()


_ALLOWED_FINISH = {'stop','length','tool_calls','content_filter'}


def _validated_response(outcome: Any, request: ModelRequest) -> ModelResponse | None:
    try:
        if not isinstance(outcome,ProviderOutcome) or outcome.status != 'ok' or not isinstance(outcome.response,ModelResponse): return None
        r = outcome.response
        if r.text is not None and (not isinstance(r.text,str) or len(r.text) > 2_000_000): return None
        if r.usage is not None and not isinstance(r.usage,Usage): return None
        if not isinstance(r.tool_calls,tuple) or len(r.tool_calls) > 100 or not all(isinstance(x,dict) for x in r.tool_calls): return None
        if r.tool_calls and not request.tools: return None
        if len(json_bytes(list(r.tool_calls))) > 200000: return None
        if r.structured is not None and len(json_bytes(r.structured)) > 1_000_000: return None
        if request.output_schema is not None: validate(r.structured,request.output_schema)
        if r.text is None and r.structured is None and not r.tool_calls: return None
        reason = r.finish_reason if isinstance(r.finish_reason,str) and r.finish_reason in _ALLOWED_FINISH else None
        return ModelResponse(r.text,copy.deepcopy(r.structured),copy.deepcopy(r.tool_calls),r.usage,reason)
    except Exception:
        return None


def _usage(outcome: Any) -> Usage | None:
    if not isinstance(outcome,ProviderOutcome): return None
    if isinstance(outcome.response,ModelResponse) and isinstance(outcome.response.usage,Usage): return outcome.response.usage
    return outcome.usage if isinstance(outcome.usage,Usage) else None


class ModelRouter:
    def __init__(self, registry: ModelRegistry, adapters: Mapping[str,ProviderAdapter], ledger: BudgetLedger,
                 performance: PerformanceStore, policies: Mapping[str,RoutingPolicy], *,
                 estimator: CostEstimator | None = None, breaker: CircuitBreaker | None = None):
        from .contracts import identifier
        if not all(identifier(k) and isinstance(v,RoutingPolicy) for k,v in policies.items()): raise ValueError('invalid policies')
        self.registry,self.adapters,self.ledger,self.performance = registry,dict(adapters),ledger,performance
        self.policies,self.estimator,self.breaker = dict(policies),estimator,breaker or CircuitBreaker()

    def _estimate(self, model: ModelInfo, input_tokens: int, output_tokens: int) -> Decimal | None:
        if self.estimator is None: return None
        try:
            cost = self.estimator.estimate(model,input_tokens,output_tokens)
            return cost if _money(cost) else None
        except Exception: return None

    def _rank(self, account: str, policy: RoutingPolicy, rows: list[tuple[ProviderInfo,ModelInfo]]) -> list[tuple[ProviderInfo,ModelInfo]]:
        scored = []
        for p,m in rows:
            latency = self.performance.mean_success_latency(account,p.provider_id,m.model_id)
            if latency is None: latency = m.latency_hint_ms
            quality = m.quality
            pref = policy.preferred_providers.index(p.provider_id) if p.provider_id in policy.preferred_providers else len(policy.preferred_providers)
            qkey = (quality is None, -(quality if quality is not None else 0))
            lkey = (latency is None, latency if latency is not None else 0)
            if policy.priority == 'quality': order = qkey+lkey
            elif policy.priority == 'latency': order = lkey+qkey
            else:
                # Unknown values sort after known; quality and latency remain host/observed data.
                missing = int(quality is None) + int(latency is None)
                score = policy.quality_weight * (quality or 0) + policy.latency_weight * (1/(1+latency/1000) if latency is not None else 0)
                order = (missing,-score)
            scored.append(((pref,)+order+(p.provider_id,m.model_id),p,m))
        scored.sort(key=lambda x:x[0]); return [(p,m) for _,p,m in scored]

    def route(self, account: str, task_id: str, request: ModelRequest, *, cancel: threading.Event | None = None) -> RoutingResult:
        if not isinstance(account,str) or not account.strip() or len(account)>200 or not isinstance(task_id,str) or not task_id.strip() or len(task_id)>500: raise ValueError('trusted account and task id required')
        if not isinstance(request,ModelRequest): raise ValueError('invalid request')
        # Defensive copy and revalidation of nested mutable schemas/tools before provider calls.
        request = copy.deepcopy(request)
        request.__post_init__()
        policy = self.policies.get(request.task_type)
        if policy is None: return RoutingResult('no_policy')
        if request.input_tokens_upper_bound > policy.max_input_tokens or request.max_output_tokens > policy.max_output_tokens: return RoutingResult('budget_exceeded')
        cancel = cancel or threading.Event(); start = time.monotonic(); deadline = start + policy.total_timeout
        try:
            rows = self.registry.discover(required=request.requirements(),min_context=request.input_tokens_upper_bound + request.max_output_tokens)
            rows = [(p,m) for p,m in rows if p.provider_id in self.adapters]
            rows = self._rank(account,policy,rows)
        except Exception: return RoutingResult('tracking_failure')
        attempts: list[AttemptSummary] = []; last_status = 'no_eligible_model'; attempted_models = 0
        for provider,model in rows:
            if attempted_models and not policy.allow_fallback: break
            if len(attempts) >= policy.max_total_attempts: break
            attempted_models += 1
            fallback = attempted_models > 1
            for _ in range(policy.max_attempts_per_model):
                if len(attempts) >= policy.max_total_attempts: break
                if cancel.is_set(): return RoutingResult('cancelled',attempts=tuple(attempts))
                remaining = deadline - time.monotonic()
                if remaining <= 0: return RoutingResult('timeout',attempts=tuple(attempts))
                key = (provider.provider_id,model.model_id)
                permit = self.breaker.acquire(key)
                if permit is None: last_status = 'circuit_open'; break
                estimate = self._estimate(model,request.input_tokens_upper_bound,request.max_output_tokens)
                if policy.max_cost_per_attempt is not None and (estimate is None or estimate > policy.max_cost_per_attempt):
                    self.breaker.abandon(key,permit); last_status = 'budget_exceeded'; break
                try:
                    reservation = self.ledger.reserve(account,task_id,request.input_tokens_upper_bound + request.max_output_tokens,estimate)
                except BudgetExceeded:
                    self.breaker.abandon(key,permit); last_status = 'budget_exceeded'; break
                except Exception:
                    self.breaker.abandon(key,permit); return RoutingResult('budget_failure',attempts=tuple(attempts))
                status,response = self._attempt(account,task_id,provider,model,request,reservation,
                                                min(policy.per_attempt_timeout,remaining),cancel,fallback,permit)
                attempts.append(AttemptSummary(provider.provider_id,model.model_id,status,fallback)); last_status = status
                if status == 'ok': return RoutingResult('ok',response,provider.provider_id,model.model_id,tuple(attempts))
                if status in {'timeout_unconfirmed','cancelled_unconfirmed','tracking_failure','budget_failure','budget_overrun'}:
                    return RoutingResult(status,attempts=tuple(attempts))
                if status == 'timeout' and not policy.retry_timeouts: return RoutingResult('timeout',attempts=tuple(attempts))
                if status not in {'transient','provider_error','timeout'}: break
        if last_status == 'ok': last_status = 'provider_failure'
        return RoutingResult(last_status,attempts=tuple(attempts))

    def _attempt(self, account: str, task_id: str, provider: ProviderInfo, model: ModelInfo, request: ModelRequest,
                 reservation: Reservation, timeout: float, outer_cancel: threading.Event, fallback: bool, permit: CircuitPermit) -> tuple[str,ModelResponse | None]:
        key = (provider.provider_id,model.model_id); event_id = str(uuid.uuid4()); task_hash = hashlib.sha256(task_id.encode()).hexdigest()
        cancel = threading.Event(); signal = threading.Event(); lock = threading.Lock(); state: dict[str,Any] = {'done':False,'orphan':False,'outcome':None}
        started = time.monotonic()
        def actual_cost(usage: Usage | None) -> Decimal | None:
            return self._estimate(model,usage.input_tokens,usage.output_tokens) if usage is not None else None
        def record(status: str, usage: Usage | None, cost: Decimal | None, reason: str | None):
            self.performance.record(AttemptRecord(event_id,account,task_hash,provider.provider_id,provider.version,model.model_id,
                status,(time.monotonic()-started)*1000,usage.input_tokens if usage else None,usage.output_tokens if usage else None,
                cost,reason,fallback,datetime.now(timezone.utc).isoformat(timespec='microseconds')))
        def worker():
            try: outcome = self.adapters[provider.provider_id].generate(model.model_id,copy.deepcopy(request),timeout=timeout,cancel=cancel)
            except BaseException: outcome = None
            with lock:
                if not state['orphan']:
                    state['outcome'] = outcome; state['done'] = True; signal.set(); return
            # The caller already returned a timeout/cancellation. Keep its reservation
            # until the adapter actually finishes, then reconcile reported usage.
            usage = _usage(outcome); cost = actual_cost(usage)
            try:
                self.ledger.settle(reservation,usage,cost)
                self.performance.reconcile(account,event_id,usage.input_tokens if usage else None,usage.output_tokens if usage else None,cost)
            except Exception:
                # No secrets or provider exceptions are logged here. Operational monitoring
                # must detect stuck reservations / missing reconciliation.
                pass
        context = contextvars.copy_context()
        thread = threading.Thread(target=context.run,args=(worker,),daemon=True)
        try:
            thread.start()
        except Exception:
            self.breaker.abandon(key,permit)
            try:
                self.ledger.settle(reservation,None,None)
                record('provider_error',None,None,None)
            except Exception:
                return 'tracking_failure',None
            return 'provider_error',None
        deadline = started + timeout
        while not signal.is_set() and not outer_cancel.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0: break
            signal.wait(min(.01,remaining))
        with lock:
            if not state['done']:
                state['orphan'] = True; cancel.set()
                status = 'cancelled_unconfirmed' if outer_cancel.is_set() else 'timeout_unconfirmed'
                if status == 'cancelled_unconfirmed': self.breaker.abandon(key,permit)
                else: self.breaker.finish(key,False,permit)
                try: record(status,None,None,None)
                except Exception: return 'tracking_failure',None
                return status,None
            outcome = state['outcome']
        elapsed = time.monotonic()-started
        response = _validated_response(outcome,request)
        usage = _usage(outcome); cost = actual_cost(usage)
        if outer_cancel.is_set(): status = 'cancelled'
        elif elapsed >= timeout: status = 'timeout'
        elif not isinstance(outcome,ProviderOutcome): status = 'provider_error'
        elif outcome.status == 'ok': status = 'ok' if response is not None else 'invalid_response'
        elif outcome.status in {'transient','permanent','timeout'}: status = outcome.status
        else: status = 'provider_error'
        try:
            overrun = self.ledger.settle(reservation,usage,cost)
            if usage is not None and (usage.input_tokens > request.input_tokens_upper_bound or usage.output_tokens > request.max_output_tokens): overrun = True
            if overrun: status = 'budget_overrun'; response = None
        except Exception:
            self.breaker.abandon(key,permit); return 'budget_failure',None
        if status == 'cancelled': self.breaker.abandon(key,permit)
        else: self.breaker.finish(key,status == 'ok',permit)
        try: record(status,usage,cost,response.finish_reason if status == 'ok' and response else None)
        except Exception: return 'tracking_failure',None
        return status, response if status == 'ok' else None

    def health(self, account: str) -> list[dict[str,Any]]:
        history = self.performance.history(account)
        result = []
        for provider, model in self.registry.discover(available_only=False):
            records = [e for e in history if e.provider_id == provider.provider_id and e.model_id == model.model_id]
            result.append({'provider_id':provider.provider_id,'model_id':model.model_id,'provider_available':provider.available,
                           'model_available':model.available,'provider_version':provider.version,
                           'circuit':self.breaker.state((provider.provider_id,model.model_id)),
                           'attempts':len(records),'failure_rate':sum(e.status != 'ok' for e in records)/len(records) if records else None,
                           'mean_success_latency_ms':self.performance.mean_success_latency(account,provider.provider_id,model.model_id),
                           'reported_input_tokens':sum(e.input_tokens for e in records if e.input_tokens is not None),
                           'reported_output_tokens':sum(e.output_tokens for e in records if e.output_tokens is not None),
                           'unknown_usage_attempts':sum(e.input_tokens is None or e.output_tokens is None for e in records),
                           'unknown_cost_attempts':sum(e.estimated_cost is None for e in records),
                           'fallback_attempts':sum(e.fallback for e in records)})
        return result
