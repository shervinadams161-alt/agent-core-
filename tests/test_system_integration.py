"""Local host-composed integration: agents are test adapters, not a supervisor."""
import concurrent.futures
import tempfile
import threading
import unittest
from pathlib import Path

from agent_memory import HybridRetriever, Layer, SQLiteMemoryStore, SearchQuery as MemoryQuery
from agent_knowledge import (Scope as KnowledgeScope, SQLiteKnowledgeIndex, HybridKnowledgeRetriever,
    RAGPipeline, SearchQuery, AnswerClaim, Citation, DraftAnswer)
from agent_models import (BudgetLimits, Capabilities, InMemoryBudgetLedger, ModelInfo, ModelRegistry, ModelRequest,
    ModelResponse, ModelRouter, ProviderInfo, ProviderOutcome, RoutingPolicy, SQLitePerformanceStore, Usage)
from agent_observability import (ObservedKnowledgeIndex, ObservedKnowledgeRetriever, ObservedMemoryRetriever,
    ObservedMemoryStore, ObservedModelRouter, ObservedProviderAdapter, ObservedTaskExecutor, ObservedToolEngine,
    ObservedWorkflowEngine, Scope, SQLiteTelemetryStore, Tracer)
from agent_tools import InMemoryAuditSink, PolicyGovernance, RuntimeResult, ToolEngine, ToolRegistry, ToolRule
from agent_workflow import RoutingExecutor, SQLiteWorkflowStore, Step, TaskResult, ToolTaskExecutor, Workflow, WorkflowEngine
from examples.tools import example_spec

EMPTY = {'type': 'object'}
RESULT = {'type': 'object', 'properties': {'value': {'type': 'integer'}}, 'required': ['value']}
GATE = {'type': 'object', 'properties': {'approved': {'type': 'boolean'}}, 'required': ['approved']}


class Embeddings:
    def embed(self, texts): return [[1.0, float('cats' in t.lower())] for t in texts]


class SystemIntegrationTests(unittest.TestCase):
    def test_composed_workflow_parallel_retry_approval_and_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = lambda name: str(Path(tmp) / name)
            telemetry = SQLiteTelemetryStore(path('trace.db'))
            scope = Scope('alice', 'project')
            tracer = Tracer(telemetry, scope, memory_sampler=lambda: None)
            memory = ObservedMemoryStore(SQLiteMemoryStore(path('memory.db')), tracer)
            memory.create('alice', Layer.SEMANTIC, 'cats memory')
            mem_retriever = ObservedMemoryRetriever(HybridRetriever(memory, Embeddings()), tracer)
            kscope = KnowledgeScope('alice', 'project')
            index = ObservedKnowledgeIndex(SQLiteKnowledgeIndex(path('knowledge.db')), tracer)
            index.ingest(kscope, 'fixture', b'cats are mammals', 'text')
            retrieval = ObservedKnowledgeRetriever(HybridKnowledgeRetriever(index, Embeddings()), tracer)
            class Answer:
                def generate(self, question, evidence):
                    return DraftAnswer((AnswerClaim('Cats are mammals', (Citation(evidence[0].citation_id, 'cats are mammals'),)),))
            rag = RAGPipeline(retrieval, Answer())
            class Provider:
                def generate(self, model_id, request, *, timeout, cancel):
                    return ProviderOutcome('ok', ModelResponse(text='fixture', usage=Usage(2, 1)))
            registry = ModelRegistry(); registry.register_provider(ProviderInfo('mock', 'v1', True))
            registry.register_model(ModelInfo('mock', 'text', Capabilities(text_generation=True), 100, True))
            ledger = InMemoryBudgetLedger(); ledger.configure('alice', BudgetLimits(max_requests=3, max_tokens=100))
            router = ObservedModelRouter(ModelRouter(registry, {'mock': ObservedProviderAdapter(Provider(), tracer)}, ledger,
                SQLitePerformanceStore(path('model.db')), {'test': RoutingPolicy()}), tracer)
            barrier = threading.Barrier(2, timeout=3); counts = {}; lock = threading.Lock(); sources = []
            class Agents:
                def execute(self, request):
                    with lock: counts[request.step] = counts.get(request.step, 0) + 1; n = counts[request.step]
                    if request.target in ('agent:research', 'agent:memory'):
                        barrier.wait()
                        if request.target == 'agent:research':
                            evidence = rag.answer(kscope, SearchQuery('cats'))
                            if not evidence.evaluation.citation_valid or not evidence.sources: return TaskResult('failed')
                            sources.extend(evidence.sources)
                            if router.route('alice', request.step, ModelRequest('test', 'cats', 10, 5), cancel=request.cancel).status != 'ok': return TaskResult('failed')
                        elif not mem_retriever.search('alice', MemoryQuery('cats')): return TaskResult('failed')
                    if request.target == 'agent:retry' and n == 1: return TaskResult('retryable')
                    return TaskResult('succeeded', {'value': 1})
            class Runtime:
                isolated = True; supported_resources = frozenset({'wall_time', 'input_bytes', 'output_bytes'})
                def healthy(self): return True
                def run(self, *args, **kwargs): return RuntimeResult('ok', {'value': 3})
            spec = example_spec(); tools_registry = ToolRegistry(); tools_registry.register(spec)
            gov = PolicyGovernance({'alice': frozenset({'math.add'})}, {('add', '1.0.0'): ToolRule(spec.fingerprint(), frozenset({'math.add'}))})
            raw_tool = ToolEngine(tools_registry, gov, {'local': Runtime()}, InMemoryAuditSink())
            self.assertEqual(raw_tool.execute('bob', 'add', '1.0.0', {'a': 1, 'b': 2}).status, 'denied')
            tool = ObservedToolEngine(raw_tool, tracer)

            executor = ObservedTaskExecutor(RoutingExecutor({'agent': Agents(), 'tool': ToolTaskExecutor(tool, lambda owner: owner)}), tracer)
            store = SQLiteWorkflowStore(path('workflow.db'))
            engine = ObservedWorkflowEngine(WorkflowEngine(store, executor), tracer)
            steps = (
                Step('research', target='agent:research', input_schema=EMPTY, output_schema=RESULT),
                Step('memory', target='agent:memory', input_schema=EMPTY, output_schema=RESULT),
                Step('retry', target='agent:retry', depends_on=('research', 'memory'), input_schema=EMPTY, output_schema=RESULT, retry_safe=True, max_attempts=2),
                Step('approval', kind='approval', depends_on=('retry',), input_schema=EMPTY, output_schema=GATE),
                Step('tool', target='tool:add@1.0.0', depends_on=('approval',), input={'a': 1, 'b': 2}, input_schema=spec.input_schema, output_schema=spec.output_schema),
            )
            workflow = Workflow('integration', '1.0.0', EMPTY, spec.output_schema, steps, {'$step': 'tool'})
            run = engine.start('alice', workflow, {})
            self.assertEqual(engine.run('alice', run)['state'], 'waiting')
            self.assertEqual(counts, {'research': 1, 'memory': 1, 'retry': 2})
            self.assertEqual(len(sources), 1)
            self.assertEqual(sources[0].document.source_id, 'fixture')
            with self.assertRaises(PermissionError): engine.approve('bob', run, 'approval', 'bob', True)
            with self.assertRaises(PermissionError): mem_retriever.search('bob', MemoryQuery('cats'))
            with self.assertRaises(PermissionError): retrieval.search(KnowledgeScope('alice', 'other'), SearchQuery('cats'))
            with self.assertRaises(PermissionError): tool.execute('bob', 'add', '1.0.0', {'a': 1, 'b': 2})
            # Reopen a fresh coordinator, retaining only the persisted checkpoint.
            resumed = ObservedWorkflowEngine(WorkflowEngine(SQLiteWorkflowStore(path('workflow.db')), executor), tracer)
            resumed.approve('alice', run, 'approval', 'reviewer', True)
            self.assertEqual(resumed.run('alice', run)['output'], {'value': 3})
            self.assertEqual(counts, {'research': 1, 'memory': 1, 'retry': 2})
            spans = telemetry.spans(scope)
            roots = [s for s in spans if s['kind'] == 'workflow' and s['operation'] == 'run']
            self.assertEqual(len(roots), 2)
            first = [s for s in spans if s['trace_id'] == roots[0]['trace_id']]
            second = [s for s in spans if s['trace_id'] == roots[1]['trace_id']]
            self.assertTrue({'workflow', 'task', 'agent', 'memory', 'knowledge', 'model', 'provider'}.issubset({s['kind'] for s in first}))
            self.assertTrue({'workflow', 'task', 'tool'}.issubset({s['kind'] for s in second}))
            self.assertNotIn('cats are mammals', str(spans))


    def test_workflow_tool_cancellation_reaches_cooperative_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            started = threading.Event(); cancelled = threading.Event(); deadlines = []
            class Runtime:
                isolated = True
                supported_resources = frozenset({'wall_time', 'input_bytes', 'output_bytes'})
                def healthy(self): return True
                def run(self, spec, encoded, *, timeout, cancel, **kwargs):
                    deadlines.append(timeout); started.set()
                    if cancel.wait(3): cancelled.set(); return RuntimeResult('cancelled')
                    return RuntimeResult('runtime_failure')
            spec = example_spec(); registry = ToolRegistry(); registry.register(spec)
            governance = PolicyGovernance({'alice': frozenset({'math.add'})},
                {('add', '1.0.0'): ToolRule(spec.fingerprint(), frozenset({'math.add'}))})
            tools = ToolEngine(registry, governance, {'local': Runtime()}, InMemoryAuditSink())
            store = SQLiteWorkflowStore(str(Path(tmp) / 'workflow.db'))
            engine = WorkflowEngine(store, ToolTaskExecutor(tools, lambda owner: owner), cancel_grace=1)
            step = Step('tool', target='tool:add@1.0.0', input={'a': 1, 'b': 2}, input_schema=spec.input_schema,
                        output_schema=spec.output_schema, timeout=2)
            run = engine.start('alice', Workflow('cancel', '1.0.0', EMPTY, EMPTY, (step,), {}), {})
            with concurrent.futures.ThreadPoolExecutor() as pool:
                future = pool.submit(engine.run, 'alice', run)
                self.assertTrue(started.wait(3))
                engine.request_cancel('alice', run)
                self.assertEqual(future.result(timeout=5)['state'], 'cancelled')
            self.assertTrue(cancelled.is_set())
            self.assertGreater(deadlines[0], 0)
            self.assertLessEqual(deadlines[0], 2)
            self.assertEqual(store.steps('alice', run)[0]['state'], 'cancelled')

if __name__ == '__main__': unittest.main()
