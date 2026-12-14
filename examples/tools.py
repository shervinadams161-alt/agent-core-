"""Run: python -m examples.tools. The local adapter is for tests only."""
import sys
from pathlib import Path
from agent_tools import InMemoryAuditSink, LocalProcessAdapter, PolicyGovernance, ToolEngine, ToolRegistry, ToolRule, ToolSpec


def example_spec():
    return ToolSpec(name='add', version='1.0.0', description='Add two numbers', category='math',
        capabilities=('math.add',), adapter='local',
        input_schema={'type': 'object', 'properties': {
            'a': {'type': 'number'}, 'b': {'type': 'number'},
            'delay': {'type': 'number', 'minimum': 0, 'maximum': 10}, 'fail': {'type': 'boolean'},
            'mode': {'type': 'string', 'enum': ['duplicate', 'large']}},
            'required': ['a', 'b']},
        output_schema={'type': 'object', 'properties': {'value': {'type': 'number'}}, 'required': ['value']})


def main():
    spec = example_spec(); registry = ToolRegistry(); registry.register(spec)
    policy = PolicyGovernance({'agent-1': frozenset({'math.add'})},
                              {('add', '1.0.0'): ToolRule(spec.fingerprint(), frozenset({'math.add'}), require_isolation=False)})
    worker = str(Path(__file__).with_name('tool_worker.py').resolve())
    runtime = LocalProcessAdapter({('add', '1.0.0'): (sys.executable, '-I', worker)}, allow_unsafe_local=True)
    engine = ToolEngine(registry, policy, {'local': runtime}, InMemoryAuditSink())
    print(engine.execute('agent-1', 'add', '1.0.0', {'a': 2, 'b': 3}, timeout=2))


if __name__ == '__main__': main()
