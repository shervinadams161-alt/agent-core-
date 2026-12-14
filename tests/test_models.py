import concurrent.futures
import json
import tempfile
import threading
import time
import unittest
from decimal import Decimal
from pathlib import Path

from agent_models import (BudgetLimits, Capabilities, CircuitBreaker, InMemoryBudgetLedger, ModelInfo,
                          ModelRegistry, ModelRequest, ModelResponse, ModelRouter, ProviderInfo,
                          ProviderOutcome, RoutedAnswerGenerator, RoutingPolicy, SQLitePerformanceStore, Usage)
from agent_knowledge import HybridKnowledgeRetriever, RAGPipeline, SQLiteKnowledgeIndex, Scope, SearchQuery


class MockProvider:
    def __init__(self, outcomes): self.outcomes = list(outcomes); self.calls = []; self.lock = threading.Lock()
    def generate(self, model_id, request, *, timeout, cancel):
        with self.lock:
            self.calls.append((model_id,request)); result = self.outcomes[min(len(self.calls)-1,len(self.outcomes)-1)]
        if isinstance(result,Exception): raise result
        return result


def success(text='hello', usage=Usage(3,2), **kwargs):
    return ProviderOutcome('ok',ModelResponse(text=text,usage=usage,finish_reason='stop',**kwargs))


class Estimator:
    def estimate(self, model, input_tokens, output_tokens): return Decimal(input_tokens+output_tokens) / Decimal(1000)


class Clock:
    def __init__(self): self.now = 0.0
    def __call__(self): return self.now


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / 'metrics.db')
        self.metrics = SQLitePerformanceStore(self.path)
        self.registry = ModelRegistry()
        self.registry.register_provider(ProviderInfo('alpha','v1',True))
        self.registry.register_provider(ProviderInfo('beta',None,True))
        self.caps = Capabilities(text_generation=True,structured_output=True,tool_calling=True,vision=True,streaming=True)
        self.registry.register_model(ModelInfo('alpha','m1',self.caps,1000,True,quality=.9,latency_hint_ms=100))
        self.registry.register_model(ModelInfo('beta','m2',self.caps,1000,True,quality=.7,latency_hint_ms=10))
        self.ledger = InMemoryBudgetLedger(); self.ledger.configure('account',BudgetLimits(max_requests=20,max_tokens=1000))
        self.a = MockProvider([success('alpha')]); self.b = MockProvider([success('beta')])
        self.policy = RoutingPolicy(max_total_attempts=3,per_attempt_timeout=1,total_timeout=2)

    def router(self, *, policy=None, ledger=None, estimator=None, breaker=None, providers=None):
        return ModelRouter(self.registry, providers or {'alpha':self.a,'beta':self.b}, ledger or self.ledger, self.metrics,
                           {'research':policy or self.policy}, estimator=estimator, breaker=breaker)

    def request(self, **kwargs):
        args = dict(task_type='research',prompt='synthetic prompt',input_tokens_upper_bound=10,max_output_tokens=5)
        args.update(kwargs); return ModelRequest(**args)

    def test_registry_discovery_unknown_and_availability(self):
        self.registry.register_provider(ProviderInfo('unknown'))
        self.registry.register_model(ModelInfo('unknown','m',Capabilities(text_generation=True),None,True))
        self.assertEqual(len(self.registry.discover(required=frozenset({'text_generation'}))),2)
        all_models = self.registry.discover(available_only=False)
        self.assertEqual(len(all_models),3)
        self.assertIsNone(all_models[-1][0].version)
        self.registry.set_provider_availability('alpha',False)
        self.assertEqual(self.router().route('account','t',self.request()).provider_id,'beta')
        self.registry.set_model_availability('beta','m2',None)
        self.assertEqual(self.router().route('account','t2',self.request()).status,'no_eligible_model')
        with self.assertRaises(ValueError): self.registry.discover(required=frozenset({'imaginary'}))

    def test_capability_context_and_priority_routing(self):
        latency = self.router(policy=RoutingPolicy(priority='latency'))
        self.assertEqual(latency.route('account','t1',self.request()).provider_id,'beta')
        quality = self.router(policy=RoutingPolicy(priority='quality'))
        self.assertEqual(quality.route('account','t2',self.request()).provider_id,'alpha')
        preferred = self.router(policy=RoutingPolicy(priority='quality',preferred_providers=('beta',)))
        self.assertEqual(preferred.route('account','t3',self.request()).provider_id,'beta')
        self.assertEqual(quality.route('account','t4',self.request(input_tokens_upper_bound=1000)).status,'no_eligible_model')
        self.assertEqual(quality.route('account','t5',self.request(task_type='unknown')).status,'no_policy')
        self.registry.register_provider(ProviderInfo('plain','v1',True))
        self.registry.register_model(ModelInfo('plain','x',Capabilities(text_generation=True,vision=None),1000,True))
        discovered = self.registry.discover(required=frozenset({'text_generation','vision'}),min_context=15)
        self.assertEqual({p.provider_id for p,_ in discovered},{'alpha','beta'})

    def test_request_features_force_capabilities_and_structured_validation(self):
        reg = ModelRegistry()
        reg.register_provider(ProviderInfo('alpha','v1',True)); reg.register_provider(ProviderInfo('beta','v1',True))
        reg.register_model(ModelInfo('alpha','m1',Capabilities(text_generation=True, vision=None, structured_output=False),1000,True,quality=1))
        reg.register_model(ModelInfo('beta','m2',self.caps,1000,True,quality=.5))
        schema = {'type':'object','properties':{'value':{'type':'integer'}},'required':['value']}
        good = MockProvider([ProviderOutcome('ok',ModelResponse(structured={'value':7},usage=Usage(2,2)))])
        router = ModelRouter(reg,{'alpha':self.a,'beta':good},self.ledger,self.metrics,{'research':self.policy})
        result = router.route('account','features',self.request(images=(b'img',),output_schema=schema,stream=True))
        self.assertEqual(result.provider_id,'beta')
        self.assertEqual(result.response.structured,{'value':7})
        self.assertEqual(len(self.a.calls),0)
        bad = MockProvider([ProviderOutcome('ok',ModelResponse(structured={'value':'wrong'},usage=Usage(2,2)))])
        router = ModelRouter(reg,{'beta':bad},self.ledger,self.metrics,{'research':self.policy})
        self.assertEqual(router.route('account','invalid-structure',self.request(output_schema=schema)).status,'invalid_response')

    def test_fallback_retry_and_usage_accounting(self):
        self.a = MockProvider([ProviderOutcome('transient'),success('recovered')])
        policy = RoutingPolicy(max_attempts_per_model=2,max_total_attempts=3)
        result = self.router(policy=policy, estimator=Estimator()).route('account','retry',self.request())
        self.assertEqual(result.status,'ok'); self.assertEqual(len(result.attempts),2)
        self.assertEqual([a.status for a in result.attempts],['transient','ok'])
        snapshot = self.ledger.snapshot('account','retry')
        self.assertEqual((snapshot.requests,snapshot.spent_tokens,snapshot.pending_attempts),(2,20,0))
        self.assertEqual(snapshot.spent_cost,Decimal('.020'))  # 15 reserved + 5 reported synthetic tokens
        self.a = MockProvider([ProviderOutcome('permanent')])
        result = self.router(estimator=Estimator()).route('account','fallback',self.request())
        self.assertEqual(result.provider_id,'beta')
        self.assertEqual([a.fallback for a in result.attempts],[False,True])
        events = self.metrics.history('account')
        self.assertTrue(any(e.fallback and e.status == 'ok' for e in events))
        self.assertEqual(SQLitePerformanceStore(self.path).history('someone-else'),[])

    def test_budget_limits_unknown_cost_and_overrun(self):
        ledger = InMemoryBudgetLedger()
        ledger.configure('account',BudgetLimits(max_requests=3,max_tokens=50,max_cost=Decimal('.1')),
                         per_task=BudgetLimits(max_requests=1,max_tokens=20,max_cost=Decimal('.05')))
        r = self.router(ledger=ledger)
        self.assertEqual(r.route('account','x',self.request()).status,'budget_exceeded')  # unknown price, fail closed
        self.assertEqual(ledger.snapshot('account').requests,0)
        r = self.router(ledger=ledger,estimator=Estimator())
        self.assertEqual(r.route('account','x',self.request()).status,'ok')
        self.assertEqual(r.route('account','x',self.request()).status,'budget_exceeded')
        self.assertEqual(r.route('account','y',self.request()).status,'ok')
        self.assertEqual(ledger.snapshot('account').requests,2)
        self.a = MockProvider([success(usage=Usage(11,2))])
        result = self.router(ledger=ledger,estimator=Estimator()).route('account','z',self.request())
        self.assertEqual(result.status,'budget_overrun'); self.assertIsNone(result.response)
        self.assertEqual(ledger.snapshot('account','z').spent_tokens,13)

    def test_specific_task_budget(self):
        ledger = InMemoryBudgetLedger()
        ledger.configure('account', BudgetLimits(max_requests=10,max_tokens=100), per_task=BudgetLimits(max_requests=3))
        ledger.configure_task('account','restricted',BudgetLimits(max_requests=1,max_tokens=15))
        router = self.router(ledger=ledger)
        self.assertEqual(router.route('account','restricted',self.request()).status,'ok')
        self.assertEqual(router.route('account','restricted',self.request()).status,'budget_exceeded')
        with self.assertRaises(ValueError): ledger.configure_task('account','restricted',BudgetLimits(max_requests=10))
        self.assertEqual(router.route('account','other',self.request()).status,'ok')

    def test_concurrent_budget_reservation(self):
        class Waiting:
            def __init__(self): self.started = threading.Event(); self.release = threading.Event()
            def generate(self, model_id, request, *, timeout, cancel):
                self.started.set(); self.release.wait(2); return success()
        waiting = Waiting(); ledger = InMemoryBudgetLedger(); ledger.configure('account',BudgetLimits(max_requests=1,max_tokens=20))
        router = self.router(ledger=ledger,providers={'alpha':waiting})
        with concurrent.futures.ThreadPoolExecutor() as pool:
            first = pool.submit(router.route,'account','t1',self.request())
            self.assertTrue(waiting.started.wait(1))
            second = router.route('account','t2',self.request())
            self.assertEqual(second.status,'budget_exceeded')
            self.assertEqual(ledger.snapshot('account').reserved_tokens,15)
            waiting.release.set(); self.assertEqual(first.result(timeout=2).status,'ok')
        self.assertEqual(ledger.snapshot('account').reserved_tokens,0)

    def test_timeout_holds_reservation_prevents_fallback_and_reconciles(self):
        class Stuck:
            def __init__(self): self.started = threading.Event(); self.release = threading.Event()
            def generate(self, model_id, request, *, timeout, cancel):
                self.started.set(); self.release.wait(2); return success(usage=Usage(4,3))
        slow = Stuck()
        router = self.router(policy=RoutingPolicy(per_attempt_timeout=.03,total_timeout=.5), providers={'alpha':slow,'beta':self.b},estimator=Estimator())
        result = router.route('account','slow',self.request())
        self.assertEqual(result.status,'timeout_unconfirmed'); self.assertEqual(len(self.b.calls),0)
        self.assertEqual(self.ledger.snapshot('account').pending_attempts,1)
        slow.release.set(); deadline = time.monotonic()+2
        while self.ledger.snapshot('account').pending_attempts and time.monotonic()<deadline: time.sleep(.01)
        self.assertEqual(self.ledger.snapshot('account').spent_tokens,7)
        while self.metrics.history('account')[0].input_tokens is None and time.monotonic()<deadline: time.sleep(.01)
        self.assertEqual(self.metrics.history('account')[0].input_tokens,4)
        self.assertEqual(self.metrics.history('account')[0].status,'timeout_unconfirmed')

    def test_circuit_breaker_open_and_half_open(self):
        clock = Clock(); breaker = CircuitBreaker(threshold=1,cooldown=5,clock=clock)
        self.registry.set_provider_availability('beta',False)
        self.a = MockProvider([ProviderOutcome('transient'),success()])
        router = self.router(breaker=breaker)
        self.assertEqual(router.route('account','a',self.request()).status,'transient')
        self.assertEqual(router.route('account','b',self.request()).status,'circuit_open')
        self.assertEqual(len(self.a.calls),1)
        clock.now = 6
        self.assertEqual(breaker.state(('alpha','m1')),'half_open')
        self.assertEqual(router.route('account','c',self.request()).status,'ok')
        self.assertEqual(breaker.state(('alpha','m1')),'closed')
        key = ('alpha','m1'); first = breaker.acquire(key); old = breaker.acquire(key)
        breaker.finish(key,False,first); breaker.finish(key,True,old)
        self.assertEqual(breaker.state(key),'open')  # a stale success cannot close a newer failure
        clock.now = 12
        probe = breaker.acquire(key); self.assertTrue(probe); self.assertFalse(breaker.acquire(key))
        breaker.abandon(key,probe)

    def test_returned_timeout_fallback_requires_policy(self):
        self.a = MockProvider([ProviderOutcome('timeout')])
        default = self.router().route('account','timeout-1',self.request())
        self.assertEqual(default.status,'timeout')
        self.assertEqual(len(self.b.calls),0)
        enabled = self.router(policy=RoutingPolicy(retry_timeouts=True)).route('account','timeout-2',self.request())
        self.assertEqual(enabled.status,'ok')
        self.assertEqual(enabled.provider_id,'beta')
        self.assertTrue(enabled.attempts[-1].fallback)

    def test_health_and_unknown_usage_are_explicit(self):
        self.a = MockProvider([ProviderOutcome('ok',ModelResponse(text='done',usage=None))])
        router = self.router()
        self.assertEqual(router.route('account','unknown',self.request()).status,'ok')
        state = router.health('account')[0]
        self.assertEqual(state['attempts'],1)
        self.assertEqual(state['unknown_usage_attempts'],1)
        self.assertEqual(state['unknown_cost_attempts'],1)
        self.assertEqual(self.ledger.snapshot('account').spent_tokens,15)
        self.assertIsNone(self.metrics.history('account')[0].input_tokens)
        other = router.health('other-account')[0]
        self.assertIsNone(other['failure_rate'])

    def test_response_validation_and_no_sensitive_logging(self):
        self.a = MockProvider([RuntimeError('api_key=verysecret')])
        self.b = MockProvider([ModelResponse()])  # adapter returned the wrong type
        router = self.router()
        result = router.route('account','sensitive-task',self.request(prompt='private user content'))
        self.assertEqual(result.status,'provider_error')
        self.assertNotIn('private user content',str(self.metrics.history('account')))
        self.assertNotIn('verysecret',str(self.metrics.history('account')))
        self.a = MockProvider([ProviderOutcome('ok',ModelResponse(text='x',tool_calls=({'name':'unsafe'},),usage=Usage(3,2)))])
        self.registry.set_provider_availability('beta',False)
        self.assertEqual(self.router().route('account','tool',self.request()).status,'invalid_response')
        self.a = MockProvider([ProviderOutcome('ok',ModelResponse(text='ok',usage=Usage(1,1),finish_reason='api_key=secret'))])
        result = self.router().route('account','reason',self.request())
        self.assertIsNone(result.response.finish_reason)
        self.assertNotIn('api_key',str(self.metrics.history('account')))

    def test_rag_answer_generator_bridge(self):
        class AnswerProvider:
            def generate(self, model_id, request, *, timeout, cancel):
                item = json.loads(request.context[0])
                answer = {'claims':[{'text':'A synthetic finding.', 'citations':[{'citation_id':item['citation_id'], 'quote':item['text'][:8]}]}]}
                return ProviderOutcome('ok',ModelResponse(structured=answer,usage=Usage(8,4),finish_reason='stop'))
        index = SQLiteKnowledgeIndex(str(Path(self.tmp.name)/'index.db'))
        scope = Scope('user','project'); index.ingest(scope,'doc',b'Synthetic cat data is available.','text')
        router = self.router(providers={'alpha':AnswerProvider()})
        generator = RoutedAnswerGenerator(router,account='account',task_id='rag',task_type='research',input_tokens_upper_bound=50,max_output_tokens=20)
        result = RAGPipeline(HybridKnowledgeRetriever(index),generator).answer(scope,SearchQuery('cat'))
        self.assertTrue(result.evaluation.citation_valid); self.assertFalse(result.evaluation.factuality_verified)
        self.assertEqual(result.sources[0].document.source_id,'doc')


if __name__ == '__main__': unittest.main()
