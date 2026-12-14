"""Demonstrate an agent task followed by a durable approval gate."""
from pathlib import Path
from tempfile import TemporaryDirectory
from agent_workflow import SQLiteWorkflowStore, Step, TaskResult, Workflow, WorkflowEngine

NUMBER = {'type': 'object', 'properties': {'value': {'type': 'integer'}}, 'required': ['value']}
EMPTY = {'type': 'object'}
APPROVAL = {'type': 'object', 'properties': {'approved': {'type': 'boolean'}}, 'required': ['approved']}


class ExampleAgent:
    # Trusted host adapter, not user-supplied code. Production adapters should
    # enforce authentication, cancellation, deadlines and idempotency.
    def execute(self, request):
        if request.target != 'agent:double': return TaskResult('failed')
        return TaskResult('succeeded', {'value': request.input['value'] * 2})


def main():
    definition = Workflow('review', '1.0.0', NUMBER, NUMBER, (
        Step('compute', target='agent:double', input={'value': {'$input': 'value'}}, input_schema=NUMBER, output_schema=NUMBER),
        Step('review', kind='approval', depends_on=('compute',), input={}, input_schema=EMPTY, output_schema=APPROVAL),
    ), output={'$step': 'compute'})
    with TemporaryDirectory() as directory:
        store = SQLiteWorkflowStore(str(Path(directory) / 'workflows.db'))
        engine = WorkflowEngine(store, ExampleAgent())
        run_id = engine.start('agent-owner', definition, {'value': 5}, idempotency_key='demo-1')
        print('Before approval:', engine.run('agent-owner', run_id)['state'])
        # In an application this decision must come from an authenticated, authorized human.
        engine.approve('agent-owner', run_id, 'review', actor='reviewer', approved=True)
        result = engine.run('agent-owner', run_id)
        print('After approval:', result['state'], result['output'])


if __name__ == '__main__': main()
