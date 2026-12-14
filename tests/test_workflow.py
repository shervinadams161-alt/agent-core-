import concurrent.futures
import tempfile
import threading
import time
import unittest
from pathlib import Path

from agent_tools import InMemoryAuditSink, LocalProcessAdapter, PolicyGovernance, ToolEngine, ToolRegistry, ToolRule
from agent_workflow import (Compensation, Condition, RoutingExecutor, SQLiteWorkflowStore, Step, TaskResult,
                            ToolTaskExecutor, Workflow, WorkflowEngine, validate_workflow)
from examples.tools import example_spec

OBJ = {'type': 'object', 'properties': {'n': {'type': 'integer'}}, 'required': ['n']}
EMPTY = {'type': 'object'}
INT = {'type': 'integer'}
ARRAY = {'type': 'array', 'items': INT}
ITEM = {'type': 'object', 'properties': {'item': INT}, 'required': ['item']}
BOOL = {'type': 'object', 'properties': {'approved': {'type': 'boolean'}}, 'required': ['approved']}


def wf(steps, output=None, output_schema=OBJ):
    return Workflow('test', '1.0.0', OBJ, output_schema, tuple(steps), output if output is not None else {'n': {'$input': 'n'}})


class Executor:
    def __init__(self): self.calls = []; self.lock = threading.Lock(); self.barrier = None; self.counts = {}
    def execute(self, request):
        with self.lock:
            self.calls.append((request.step, request.target, request.idempotency_key))
            self.counts[request.step] = self.counts.get(request.step, 0) + 1
            count = self.counts[request.step]
        if request.target == 'agent:barrier':
            self.barrier.wait(timeout=1)
        if request.target == 'agent:flaky' and count == 1: return TaskResult('retryable')
        if request.target == 'agent:fail': return TaskResult('failed')
        if request.target == 'agent:exception': raise RuntimeError('sensitive exception')
        if request.target == 'agent:invalid': return TaskResult('succeeded', {'n': 'wrong'})
        if request.target in ('agent:wait', 'agent:finish_on_cancel'):
            while not request.cancel.wait(.01): pass
            if request.target == 'agent:finish_on_cancel': return TaskResult('succeeded', {'n': 5})
            return TaskResult('cancelled')
        if request.target == 'agent:slow':
            time.sleep(.15); return TaskResult('succeeded', {'n': 99})
        if request.target == 'agent:item': return TaskResult('succeeded', request.input['item'] * 2)
        if request.target == 'agent:undo': return TaskResult('succeeded', {})
        return TaskResult('succeeded', {'n': request.input['n'] + 1})


def task(name, **kwargs):
    return Step(name, target='agent:inc', input={'n': {'$input': 'n'}}, input_schema=OBJ, output_schema=OBJ, **kwargs)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / 'workflow.db')
        self.store = SQLiteWorkflowStore(self.path); self.executor = Executor()
        self.engine = WorkflowEngine(self.store, self.executor, max_parallel=4)

    def test_sequential_checkpoint_persistence_and_idempotency(self):
        first = task('first')
        second = Step('second', target='agent:inc', depends_on=('first',), input={'n': {'$step': 'first', 'path': 'n'}}, input_schema=OBJ, output_schema=OBJ)
        spec = wf([first, second], {'n': {'$step': 'second', 'path': 'n'}})
        run = self.engine.start('alice', spec, {'n': 1}, idempotency_key='request-1')
        self.assertEqual(run, self.engine.start('alice', spec, {'n': 1}, idempotency_key='request-1'))
        with self.assertRaises(ValueError): self.engine.start('alice', spec, {'n': 2}, idempotency_key='request-1')
        result = self.engine.run('alice', run)
        self.assertEqual((result['state'], result['output']), ('succeeded', {'n': 3}))
        reopened = SQLiteWorkflowStore(self.path)
        self.assertEqual([r['state'] for r in reopened.steps('alice', run)], ['succeeded', 'succeeded'])
        self.assertEqual(self.engine.run('alice', run)['state'], 'succeeded')
        self.assertEqual(len(self.executor.calls), 2)
        self.assertIsNone(reopened.get_run('bob', run))
        with self.assertRaises(LookupError): reopened.steps('bob', run)
        self.assertEqual([e['step'] for e in reopened.history('alice', run) if e['state'] == 'succeeded' and e['step']], ['first', 'second'])

    def test_parallel_execution(self):
        self.executor.barrier = threading.Barrier(2)
        steps = [Step(n, target='agent:barrier', input={'n': {'$input': 'n'}}, input_schema=OBJ, output_schema=OBJ) for n in ('a','b')]
        run = self.engine.start('alice', wf(steps), {'n': 0})
        self.assertEqual(self.engine.run('alice', run)['state'], 'succeeded')
        self.assertEqual(len(self.executor.calls), 2)

    def test_branch_and_join(self):
        a = task('a', when=Condition({'$input': 'n'}, 1))
        b = task('b', when=Condition({'$input': 'n'}, 2))
        join = task('join', depends_on=('a','b'), join='all_done')
        run = self.engine.start('alice', wf([a,b,join]), {'n': 1})
        self.assertEqual(self.engine.run('alice', run)['state'], 'succeeded')
        self.assertEqual({r['name']: r['state'] for r in self.store.steps('alice', run)}, {'a':'succeeded','b':'skipped','join':'succeeded'})

    def test_nested_workflow_approval_resume_reject(self):
        gate = Step('gate', kind='approval', input={}, input_schema=EMPTY, output_schema=BOOL)
        child = wf([gate], {'n': {'$input': 'n'}})
        nested = Step('child', kind='nested', input={'n': {'$input': 'n'}}, input_schema=OBJ, output_schema=OBJ, workflow=child)
        run = self.engine.start('alice', wf([nested]), {'n': 8})
        self.assertEqual(self.engine.run('alice', run)['state'], 'waiting')
        child_id = self.store.steps('alice', run)[0]['child_id']
        with self.assertRaises(LookupError): self.engine.approve('bob', child_id, 'gate', 'bob', True)
        resumed = WorkflowEngine(SQLiteWorkflowStore(self.path), self.executor)
        resumed.approve('alice', child_id, 'gate', 'reviewer', True)
        self.assertEqual(resumed.run('alice', run)['state'], 'succeeded')
        self.assertTrue(any(e['actor'] == 'reviewer' and e['action'] == 'approved' for e in self.store.history('alice', child_id)))
        run2 = self.engine.start('alice', wf([gate]), {'n': 1})
        self.engine.run('alice', run2); self.engine.approve('alice', run2, 'gate', 'reviewer', False)
        self.assertEqual(self.engine.run('alice', run2)['state'], 'failed')

    def test_fanout_expansion_and_checkpoint(self):
        schema = {'type':'object','properties':{'n':INT, 'items':ARRAY},'required':['n','items']}
        step = Step('fan', kind='fanout', target='agent:item', input={'$input':'items'}, input_schema=ITEM,
                    output_schema=ARRAY, item_output_schema=INT, max_items=3)
        spec = Workflow('fan', '1.0.0', schema, ARRAY, (step,), {'$step':'fan'})
        run = self.engine.start('alice', spec, {'n':1,'items':[1,2,3]})
        self.assertEqual(self.engine.run('alice', run)['output'], [2,4,6])
        self.assertEqual(len(self.store.steps('alice', run)), 4)
        self.assertEqual(self.engine.run('alice', run)['state'], 'succeeded')
        self.assertEqual(len(self.executor.calls), 3)

    def test_retries_failure_partial_and_rollback(self):
        comp = Compensation('agent:undo', {'type':'object','properties': {'input':OBJ,'output':OBJ}, 'required':['input','output']}, EMPTY)
        one = Step('one', target='agent:flaky', input={'n': {'$input':'n'}}, input_schema=OBJ, output_schema=OBJ,
                   retry_safe=True, max_attempts=2, compensation=comp)
        fail = Step('fail', target='agent:fail', depends_on=('one',), input={'n': {'$input':'n'}}, input_schema=OBJ, output_schema=OBJ, on_failure='continue')
        spec = wf([one, fail])
        run = self.engine.start('alice', spec, {'n': 0})
        self.assertEqual(self.engine.run('alice', run)['state'], 'partial')
        calls = [c for c in self.executor.calls if c[0] == 'one']
        self.assertEqual(len(calls), 2); self.assertEqual(calls[0][2], calls[1][2])
        self.engine.rollback('alice', run, actor='operator')
        self.engine.rollback('alice', run, actor='operator')
        self.assertEqual(len([c for c in self.executor.calls if c[1] == 'agent:undo']), 1)
        self.assertEqual(self.store.steps('alice', run)[0]['compensation_state'], 'succeeded')

    def test_cancellation_and_timeout_unknown(self):
        wait = Step('wait', target='agent:wait', input={'n':{'$input':'n'}}, input_schema=OBJ, output_schema=OBJ, timeout=2)
        run = self.engine.start('alice', wf([wait]), {'n':1})
        with concurrent.futures.ThreadPoolExecutor() as pool:
            future = pool.submit(self.engine.run, 'alice', run)
            deadline = time.monotonic() + 2
            while not self.executor.calls and time.monotonic() < deadline: time.sleep(.01)
            self.engine.request_cancel('alice', run)
            self.assertEqual(future.result(timeout=3)['state'], 'cancelled')
        slow = Step('slow', target='agent:slow', input={'n':{'$input':'n'}}, input_schema=OBJ, output_schema=OBJ, timeout=.02)
        run2 = self.engine.start('alice', wf([slow]), {'n':1})
        self.assertEqual(self.engine.run('alice', run2)['state'], 'blocked')
        self.assertEqual(self.store.steps('alice', run2)[0]['state'], 'interrupted')
        self.engine.resolve_interrupted('alice', run2, 'slow', retry=False, actor='operator')
        self.assertEqual(self.engine.run('alice', run2)['state'], 'failed')

    def test_successful_side_effect_during_cancellation_is_checkpointed(self):
        step = Step('race', target='agent:finish_on_cancel', input={'n': {'$input':'n'}}, input_schema=OBJ, output_schema=OBJ, timeout=2)
        run = self.engine.start('alice', wf([step]), {'n': 1})
        with concurrent.futures.ThreadPoolExecutor() as pool:
            future = pool.submit(self.engine.run, 'alice', run)
            deadline = time.monotonic() + 2
            while not self.executor.calls and time.monotonic() < deadline: time.sleep(.01)
            self.engine.request_cancel('alice', run)
            self.assertEqual(future.result(timeout=3)['state'], 'cancelled')
        row = self.store.steps('alice', run)[0]
        self.assertEqual((row['state'], row['output']), ('succeeded', {'n':5}))

    def test_crash_recovery_checkpoint(self):
        safe = task('safe', retry_safe=True)
        run = self.engine.start('alice', wf([safe]), {'n': 1})
        self.store.transition_run('alice', run, 'running')
        self.store.transition_step('alice', run, 'safe', 'running', input={'n':1}, increment_attempt=True)
        new_engine = WorkflowEngine(SQLiteWorkflowStore(self.path), self.executor)
        self.assertEqual(new_engine.run('alice', run, recover=True)['state'], 'succeeded')
        unsafe = self.engine.start('alice', wf([task('unsafe')]), {'n':1})
        self.store.transition_run('alice', unsafe, 'running')
        self.store.transition_step('alice', unsafe, 'unsafe', 'running', input={'n':1}, increment_attempt=True)
        self.assertEqual(new_engine.run('alice', unsafe, recover=True)['state'], 'blocked')
        self.assertEqual(self.store.steps('alice', unsafe)[0]['state'], 'interrupted')
        new_engine.resolve_interrupted('alice', unsafe, 'unsafe', retry=False, actor='operator')
        self.assertEqual(new_engine.run('alice', unsafe)['state'], 'failed')

    def test_real_process_crash_and_recovery(self):
        import subprocess
        import sys
        spec = wf([task('safe', retry_safe=True)])
        run = self.engine.start('alice', spec, {'n': 1})
        completed = subprocess.run([sys.executable, '-m', 'examples.workflow_crash_worker', self.path, run], timeout=5)
        self.assertEqual(completed.returncode, 23)
        self.assertEqual(self.store.steps('alice', run)[0]['state'], 'running')
        prior_key = Path(self.path + '.marker').read_text()
        recovered = WorkflowEngine(SQLiteWorkflowStore(self.path), self.executor).run('alice', run, recover=True)
        self.assertEqual(recovered['state'], 'succeeded')
        self.assertEqual(self.executor.calls[0][2], prior_key)

    def test_fanout_recovery_does_not_repeat_completed_children(self):
        schema = {'type':'object','properties':{'n':INT, 'items':ARRAY},'required':['n','items']}
        fan = Step('fan', kind='fanout', target='agent:item', input={'$input':'items'}, input_schema=ITEM,
                   output_schema=ARRAY, item_output_schema=INT)
        spec = Workflow('fan', '1.0.0', schema, ARRAY, (fan,), {'$step':'fan'})
        run = self.engine.start('alice', spec, {'n':1, 'items':[1,2]})
        self.store.transition_run('alice', run, 'running')
        self.store.expand_fanout('alice', run, 'fan', [1,2])
        self.store.transition_step('alice', run, 'fan#000000', 'running', increment_attempt=True)
        self.store.transition_step('alice', run, 'fan#000000', 'succeeded', output=2)
        self.assertEqual(self.engine.run('alice', run, recover=True)['output'], [2,4])
        self.assertEqual([c[0] for c in self.executor.calls], ['fan#000001'])

    def test_uncertain_adapter_errors_and_invalid_output_block(self):
        for target in ('agent:exception', 'agent:invalid'):
            step = Step('uncertain', target=target, input={'n': {'$input': 'n'}}, input_schema=OBJ, output_schema=OBJ)
            run = self.engine.start('alice', wf([step]), {'n':1})
            self.assertEqual(self.engine.run('alice', run)['state'], 'blocked')
            self.assertEqual(self.store.steps('alice', run)[0]['state'], 'interrupted')
            self.assertNotIn('sensitive exception', str(self.store.history('alice', run)))

    def test_validation_and_transitions(self):
        with self.assertRaises(ValueError): validate_workflow(wf([task('a', depends_on=('b',)), task('b', depends_on=('a',))]))
        with self.assertRaises(ValueError): validate_workflow(wf([task('a', max_attempts=2)]))
        with self.assertRaises(ValueError): validate_workflow(wf([Step('x', target='agent:x', input={'n': {'$step':'missing'}}, input_schema=OBJ, output_schema=OBJ)]))
        run = self.engine.start('alice', wf([task('a')]), {'n':1})
        with self.assertRaises(ValueError): self.store.transition_step('alice', run, 'a', 'succeeded')
        with self.assertRaises(ValueError): self.store.transition_run('alice', run, 'succeeded')

    def test_stop_policy_skips_descendants_and_lock(self):
        failure = Step('fail', target='agent:fail', input={'n': {'$input': 'n'}}, input_schema=OBJ, output_schema=OBJ)
        after = task('after', depends_on=('fail',))
        run = self.engine.start('alice', wf([failure, after]), {'n': 0})
        with self.store.coordinator():
            with self.assertRaises(RuntimeError): self.engine.run('alice', run)
        self.assertEqual(self.engine.run('alice', run)['state'], 'failed')
        self.assertEqual(self.store.steps('alice', run)[1]['state'], 'skipped')
        self.assertFalse(any(c[0] == 'after' for c in self.executor.calls))

    def test_reject_continue_is_partial_and_cannot_reapprove(self):
        gate = Step('gate', kind='approval', input={}, input_schema=EMPTY, output_schema=BOOL, on_failure='continue')
        run = self.engine.start('alice', wf([gate]), {'n': 1})
        self.engine.run('alice', run)
        self.engine.approve('alice', run, 'gate', 'reviewer', False)
        with self.assertRaises(ValueError): self.engine.approve('alice', run, 'gate', 'reviewer', True)
        self.assertEqual(self.engine.run('alice', run)['state'], 'partial')

    def test_governed_tool_integration(self):
        import sys
        spec = example_spec(); reg = ToolRegistry(); reg.register(spec)
        rule = ToolRule(spec.fingerprint(), frozenset({'math.add'}), require_isolation=False)
        policy = PolicyGovernance({'alice': frozenset({'math.add'})}, {('add','1.0.0'): rule})
        worker = str(Path(__file__).resolve().parents[1] / 'examples' / 'tool_worker.py')
        adapter = LocalProcessAdapter({('add','1.0.0'): (sys.executable, '-I', worker)}, allow_unsafe_local=True)
        tools = ToolEngine(reg, policy, {'local': adapter}, InMemoryAuditSink())
        task_spec = Step('tool', target='tool:add@1.0.0', input={'a':1,'b':2}, input_schema=spec.input_schema, output_schema=spec.output_schema)
        workflow = Workflow('tools', '1.0.0', EMPTY, spec.output_schema, (task_spec,), {'$step':'tool'})
        engine = WorkflowEngine(self.store, RoutingExecutor({'tool':ToolTaskExecutor(tools, lambda owner: owner)}))
        run = engine.start('alice', workflow, {})
        self.assertEqual(engine.run('alice', run)['output'], {'value':3})
        other = engine.start('bob', workflow, {})
        self.assertEqual(engine.run('bob', other)['state'], 'failed')


if __name__ == '__main__': unittest.main()
