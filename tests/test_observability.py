import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_observability import (DeterministicEvaluator, EvaluationCase, ObservedKnowledgeIndex, ObservedKnowledgeRetriever,
    ObservedMemoryStore, ObservedModelRouter, ObservedProviderAdapter, ObservedTaskExecutor, ObservedToolEngine,
    ObservedWorkflowEngine, Scope, SQLiteTelemetryStore, Tracer, classify_failure, compare_baseline,
    failure_analytics, redact, run_benchmark, summarize)


class FakeClock:
    def __init__(self): self.value=0.0
    def __call__(self): return self.value


class ObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path=str(Path(self.tmp.name)/'telemetry.db')
        self.store=SQLiteTelemetryStore(self.path,retention_days=30); self.scope=Scope('alice','project')
        self.clock=FakeClock(); self.now=datetime(2025,1,1,tzinfo=timezone.utc)
        self.tracer=Tracer(self.store,self.scope,monotonic=self.clock,now=lambda:self.now,memory_sampler=lambda:1024)

    def test_trace_metrics_parent_relationship_and_retention(self):
        with self.tracer.span('workflow','run') as parent:
            self.clock.value+=.2
            with self.tracer.span('task','execute'):
                self.clock.value+=.3
            self.clock.value+=.5
        spans=self.store.spans(self.scope,parent.trace_id)
        self.assertEqual(len(spans),2); self.assertEqual(spans[1]['parent_id'],spans[0]['span_id'])
        self.assertEqual(spans[0]['trace_id'],spans[1]['trace_id'])
        self.assertAlmostEqual(spans[0]['duration_ms'],1000); self.assertAlmostEqual(spans[1]['duration_ms'],300)
        metrics=self.store.metrics(self.scope)
        self.assertEqual(sum(m['value'] for m in metrics if m['name']=='execution.count'),2)
        self.assertEqual(sum(m['value'] for m in metrics if m['name']=='process.peak_memory_bytes'),2048)
        self.assertEqual(summarize(self.store,self.scope)['success_rate'],1)
        other=Scope('alice','another-project'); t=Tracer(self.store,other,now=lambda:self.now,memory_sampler=lambda:None)
        with t.span('memory','get'): pass
        self.assertEqual(len(self.store.spans(Scope('bob','project'))),0)
        self.assertEqual(len(self.store.spans(other)),1)
        self.store.purge_expired(self.scope,now=self.now+timedelta(days=31))
        self.assertEqual(self.store.spans(self.scope),[]); self.assertEqual(len(self.store.spans(other)),1)

    def test_log_levels_redaction_and_untrusted_values_never_persisted(self):
        self.tracer.log('DEBUG','started',{'kind':'tool'})
        self.tracer.log('INFO','diagnostic',{'kind':'tool','operation':'execute','prompt':'private input',
                                             'authorization':'Bearer hidden-token','status':'api_key=supersecret',
                                             'random':'alice@example.com'})
        events=self.store.events(self.scope)
        self.assertEqual(len(events),1); self.assertEqual(events[0]['attributes'],{'kind':'tool','operation':'execute'})
        self.assertNotIn('supersecret',str(events)); self.assertNotIn('private input',str(events)); self.assertNotIn('example.com',str(events))
        masked=redact({'password':'hello','nested':['Bearer abcdef123456','api_key=secret123','hello@example.com']})
        self.assertNotIn('secret123',str(masked)); self.assertNotIn('hello@example.com',str(masked)); self.assertEqual(masked['password'],'[REDACTED]')
        with self.assertRaises(ValueError): self.tracer.log('INFO','password=secret')
        with self.assertRaises(ValueError): self.tracer.metric('private content',1)

    def test_failure_classification_and_repeated_diagnostics(self):
        for _ in range(2):
            try:
                with self.tracer.span('provider','generate'):
                    raise TimeoutError('password=do-not-store')
            except TimeoutError: pass
        report=failure_analytics(self.store,self.scope)
        self.assertEqual((report[0]['failure_class'],report[0]['count'],report[0]['repeated']),('timeout',2,True))
        self.assertEqual(report[0]['root_cause'],'unconfirmed')
        self.assertEqual(classify_failure(PermissionError('secret')),'authorization')
        self.assertEqual(classify_failure('invalid_input'),'validation')
        self.assertNotIn('do-not-store',str(self.store.spans(self.scope)))
        self.assertEqual(summarize(self.store,self.scope)['failure_rate'],1)

    def test_cross_scope_context_is_not_linked(self):
        other=Scope('bob','project'); tracer=Tracer(self.store,other,now=lambda:self.now,memory_sampler=lambda:None)
        with self.tracer.span('workflow','run') as first:
            with tracer.span('memory','get') as second: pass
        self.assertNotEqual(first.trace_id,second.trace_id)
        self.assertIsNone(self.store.spans(other)[0]['parent_id'])

    def test_explicit_context_transfer_and_scope_pseudonymization(self):
        import concurrent.futures
        import sqlite3
        sensitive_scope=Scope('person@example.test','sensitive-project-id')
        tracer=Tracer(self.store,sensitive_scope,memory_sampler=lambda:None)
        with tracer.span('workflow','run') as parent:
            context=tracer.current_context()
            def work():
                with tracer.attach(context):
                    with tracer.span('task','execute'): pass
            with concurrent.futures.ThreadPoolExecutor() as pool: pool.submit(work).result()
        rows=self.store.spans(sensitive_scope,parent.trace_id)
        self.assertEqual(rows[1]['parent_id'],rows[0]['span_id'])
        with self.assertRaises(ValueError):
            with self.tracer.attach(context): pass
        with sqlite3.connect(self.path) as db:
            stored=db.execute('SELECT owner,project FROM ob_spans').fetchall()
        self.assertNotIn('person@example.test',str(stored)); self.assertNotIn('sensitive-project-id',str(stored))

    def test_telemetry_backend_failure_is_best_effort(self):
        class Broken:
            def begin_span(self,*a): raise RuntimeError('private secret')
            def finish_span(self,*a): raise RuntimeError('private secret')
            def write_event(self,*a): raise RuntimeError('private secret')
        tracer=Tracer(Broken(),self.scope,memory_sampler=lambda:None)
        with tracer.span('task','execute'): value=2+2
        self.assertEqual(value,4); self.assertGreater(tracer.dropped,0)

    def test_evaluation_and_reproducible_benchmark(self):
        path=Path(__file__).resolve().parents[1]/'benchmarks'/'datasets'/'observability.json'
        baseline_path=path.with_name('observability-baseline.json')
        dataset=json.loads(path.read_text()); baseline=json.loads(baseline_path.read_text())
        one=run_benchmark(dataset); two=run_benchmark(list(reversed(dataset)))
        self.assertEqual(one,two); self.assertEqual(compare_baseline(one,baseline),[])
        def candidate(item): return False if item['id']=='completion-01' else item['observed']
        degraded=run_benchmark(dataset,candidate=candidate)
        self.assertEqual(compare_baseline(degraded,baseline)[0]['reason'],'score_regression')
        changed=[dict(x) for x in dataset]; changed[0]['expected']=False
        self.assertEqual(compare_baseline(run_benchmark(changed),baseline)[0]['reason'],'dataset_changed')
        evaluator=DeterministicEvaluator()
        cycle=evaluator.evaluate(EvaluationCase('p','planning_quality', [['a','b']], [['a','b'],['b','a']]))
        self.assertFalse(cycle.passed)
        recall=evaluator.evaluate(EvaluationCase('m','memory_retrieval',{'relevant':['a','b'],'k':2},['a','z','b']))
        self.assertEqual(recall.score,.5)

    def test_retry_metrics_and_remaining_knowledge_adapters(self):
        import time
        from agent_tools import ExecutionResult
        from agent_workflow import TaskRequest, TaskResult
        from agent_memory import HybridRetriever, Layer, SearchQuery as MQuery, SQLiteMemoryStore
        from agent_knowledge import (Scope as KScope, SQLiteKnowledgeIndex, SQLiteResearchStore, HybridKnowledgeRetriever,
                                     ResearchOrchestrator, RAGPipeline, SearchQuery, AnswerClaim, Citation, DraftAnswer)
        from agent_observability import (ObservedMemoryRetriever, ObservedResearchStore, ObservedResearchOrchestrator,
                                         ObservedRAGPipeline)
        class FakeTool:
            def execute(self,principal): return ExecutionResult('ok',attempts=3)
        ObservedToolEngine(FakeTool(),self.tracer).execute('alice')
        class Task:
            def execute(self,request): return TaskResult('succeeded',{})
        request=TaskRequest('alice','run','step','agent:synthetic',{},2,'key',threading.Event(),time.monotonic()-.01,2)
        ObservedTaskExecutor(Task(),self.tracer).execute(request)
        retries=[m['value'] for m in self.store.metrics(self.scope) if m['name']=='execution.retries']
        self.assertEqual(sum(retries),3)
        memory=ObservedMemoryStore(SQLiteMemoryStore(str(Path(self.tmp.name)/'m2.db')),self.tracer)
        memory.create('alice',Layer.SEMANTIC,'synthetic memory')
        self.assertTrue(ObservedMemoryRetriever(HybridRetriever(memory),self.tracer).search('alice',MQuery('synthetic')))
        index=SQLiteKnowledgeIndex(str(Path(self.tmp.name)/'k2.db')); kscope=KScope('alice','project')
        index.ingest(kscope,'source',b'synthetic research data','text')
        retriever=ObservedKnowledgeRetriever(HybridKnowledgeRetriever(index),self.tracer)
        research=ObservedResearchStore(SQLiteResearchStore(index),self.tracer)
        orchestration=ObservedResearchOrchestrator(ResearchOrchestrator(research,retriever),self.tracer)
        plan=orchestration.plan(kscope,'What is synthetic?')
        self.assertEqual(orchestration.progress(kscope,plan)['gaps'],1)
        class Answer:
            def generate(self,question,evidence):
                return DraftAnswer((AnswerClaim('Example',(Citation(evidence[0].citation_id,evidence[0].text[:5]),)),))
        result=ObservedRAGPipeline(RAGPipeline(retriever,Answer()),self.tracer).answer(kscope,SearchQuery('synthetic'))
        self.assertTrue(result.evaluation.citation_valid)
        kinds={s['kind'] for s in self.store.spans(self.scope)}
        self.assertTrue({'memory','knowledge','tool','task','agent'}.issubset(kinds))

    def test_end_to_end_all_subsystems_and_thread_propagation(self):
        from agent_memory import Layer, SQLiteMemoryStore
        from agent_knowledge import Scope as KScope, SQLiteKnowledgeIndex, HybridKnowledgeRetriever, SearchQuery
        from agent_models import (BudgetLimits, Capabilities, InMemoryBudgetLedger, ModelInfo, ModelRegistry, ModelRequest,
                                  ModelResponse, ModelRouter, ProviderInfo, ProviderOutcome, RoutingPolicy, SQLitePerformanceStore, Usage)
        from agent_tools import (InMemoryAuditSink, PolicyGovernance, RuntimeResult, ToolEngine, ToolRegistry, ToolRule)
        from agent_workflow import RoutingExecutor, SQLiteWorkflowStore, Step, TaskResult, ToolTaskExecutor, Workflow, WorkflowEngine
        from examples.tools import example_spec

        scope=KScope('alice','project')
        memory=ObservedMemoryStore(SQLiteMemoryStore(str(Path(self.tmp.name)/'memory.db')),self.tracer)
        index=ObservedKnowledgeIndex(SQLiteKnowledgeIndex(str(Path(self.tmp.name)/'knowledge.db')),self.tracer)
        retriever=ObservedKnowledgeRetriever(HybridKnowledgeRetriever(index),self.tracer)
        class Provider:
            def generate(self,model_id,request,*,timeout,cancel):
                return ProviderOutcome('ok',ModelResponse(text='safe',usage=Usage(2,1)))
        registry=ModelRegistry(); registry.register_provider(ProviderInfo('p','v1',True))
        registry.register_model(ModelInfo('p','m',Capabilities(text_generation=True),100,True))
        ledger=InMemoryBudgetLedger(); ledger.configure('alice',BudgetLimits(max_requests=3,max_tokens=100))
        metrics=SQLitePerformanceStore(str(Path(self.tmp.name)/'models.db'))
        router=ObservedModelRouter(ModelRouter(registry,{'p':ObservedProviderAdapter(Provider(),self.tracer)},ledger,metrics,
                                            {'test':RoutingPolicy()}),self.tracer)
        class Agent:
            def execute(inner,request):
                memory.create('alice',Layer.EPISODIC,'private memory sample')
                index.ingest(scope,'doc',b'private knowledge sample cats','text')
                retriever.search(scope,SearchQuery('cats'))
                router.route('alice','task',ModelRequest('test','private prompt',10,5))
                return TaskResult('succeeded',{'n':1})
        class Runtime:
            isolated=True; supported_resources=frozenset({'wall_time','input_bytes','output_bytes'})
            def healthy(self): return True
            def run(self,*a,**k): return RuntimeResult('ok',{'value':3})
        spec=example_spec(); reg=ToolRegistry(); reg.register(spec)
        gov=PolicyGovernance({'alice':frozenset({'math.add'})},{('add','1.0.0'):ToolRule(spec.fingerprint(),frozenset({'math.add'}))})
        tools=ObservedToolEngine(ToolEngine(reg,gov,{'local':Runtime()},InMemoryAuditSink()),self.tracer)
        executor=ObservedTaskExecutor(RoutingExecutor({'agent':Agent(),'tool':ToolTaskExecutor(tools,lambda owner:owner)}),self.tracer)
        inner=WorkflowEngine(SQLiteWorkflowStore(str(Path(self.tmp.name)/'workflow.db')),executor)
        engine=ObservedWorkflowEngine(inner,self.tracer)
        empty={'type':'object'}; number={'type':'object','properties':{'n':{'type':'integer'}},'required':['n']}
        steps=(Step('agent',target='agent:act',input={},input_schema=empty,output_schema=number),
               Step('tool',target='tool:add@1.0.0',depends_on=('agent',),input={'a':1,'b':2},input_schema=spec.input_schema,output_schema=spec.output_schema))
        workflow=Workflow('trace','1.0.0',empty,number,steps,{'$step':'agent'})
        run=engine.start('alice',workflow,{})
        self.assertEqual(engine.run('alice',run)['state'],'succeeded')
        spans=self.store.spans(self.scope); root=next(s for s in spans if s['kind']=='workflow' and s['operation']=='run')
        tree=[s for s in spans if s['trace_id']==root['trace_id']]
        self.assertTrue({'workflow','task','agent','memory','knowledge','model','provider','tool'}.issubset({s['kind'] for s in tree}))
        by_id={s['span_id']:s for s in tree}; provider=next(s for s in tree if s['kind']=='provider')
        self.assertEqual(by_id[provider['parent_id']]['kind'],'model')
        agent=next(s for s in tree if s['kind']=='agent'); self.assertEqual(by_id[agent['parent_id']]['kind'],'task')
        self.assertTrue(any(m['name']=='queue.latency_ms' for m in self.store.metrics(self.scope)))
        self.assertTrue(any(m['name']=='model.input_tokens' and m['value']==2 for m in self.store.metrics(self.scope)))
        self.assertTrue(any(m['name']=='provider.latency_ms' for m in self.store.metrics(self.scope)))
        evidence=str(self.store.spans(self.scope))+str(self.store.events(self.scope))+str(self.store.metrics(self.scope))
        self.assertNotIn('private memory sample',evidence); self.assertNotIn('private prompt',evidence); self.assertNotIn('private knowledge',evidence)
        with self.assertRaises(PermissionError): memory.list('bob')
        with self.assertRaises(PermissionError): index.ingest(KScope('alice','other'),'x',b'secret','text')


if __name__=='__main__': unittest.main()
