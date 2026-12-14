"""Portable, declarative workflow definitions; no executor code is embedded."""
from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping

from agent_tools import ContractError, json_bytes, validate_schema

_NAME = re.compile(r'^[a-zA-Z][a-zA-Z0-9_-]{0,63}$')


@dataclass(frozen=True)
class Condition:
    value: Any
    equals: Any


@dataclass(frozen=True)
class Compensation:
    target: str
    input_schema: Mapping[str, Any]
    output_schema: Mapping[str, Any]
    timeout: float = 30.0


@dataclass(frozen=True)
class Step:
    name: str
    kind: str = 'task'  # task, approval, nested, fanout
    depends_on: tuple[str, ...] = ()
    input: Any = field(default_factory=dict)
    input_schema: Mapping[str, Any] = field(default_factory=lambda: {'type': 'object'})
    output_schema: Mapping[str, Any] = field(default_factory=lambda: {'type': 'object'})
    target: str | None = None
    when: Condition | None = None
    timeout: float = 30.0
    max_attempts: int = 1
    retry_safe: bool = False
    on_failure: str = 'stop'  # stop or continue
    join: str = 'all_success'  # or all_done
    workflow: Workflow | None = None
    item_output_schema: Mapping[str, Any] | None = None
    max_items: int = 100
    compensation: Compensation | None = None


@dataclass(frozen=True)
class Workflow:
    name: str
    version: str
    input_schema: Mapping[str, Any]
    output_schema: Mapping[str, Any]
    steps: tuple[Step, ...]
    output: Any = field(default_factory=dict)


def _refs(value: Any, *, item_allowed: bool = False) -> set[str]:
    refs: set[str] = set()
    if isinstance(value, dict):
        if '$step' in value:
            if set(value) not in ({'$step'}, {'$step', 'path'}) or not isinstance(value['$step'], str) or ('path' in value and not isinstance(value['path'], str)): raise ValueError('invalid step reference')
            refs.add(value['$step'])
        elif '$input' in value:
            if set(value) != {'$input'} or not isinstance(value['$input'], str): raise ValueError('invalid input reference')
        elif '$item' in value:
            if not item_allowed or value != {'$item': True}: raise ValueError('invalid item reference')
        else:
            for v in value.values(): refs |= _refs(v, item_allowed=item_allowed)
    elif isinstance(value, list):
        for v in value: refs |= _refs(v, item_allowed=item_allowed)
    return refs


def validate_workflow(workflow: Workflow, *, depth: int = 0) -> None:
    if not isinstance(workflow, Workflow) or depth > 8: raise ValueError('invalid workflow or nesting depth')
    if not isinstance(workflow.name, str) or not _NAME.fullmatch(workflow.name): raise ValueError('invalid workflow name')
    from agent_tools.contracts import version
    version(workflow.version)
    validate_schema(workflow.input_schema); validate_schema(workflow.output_schema)
    if not isinstance(workflow.steps, tuple) or len(workflow.steps) > 500: raise ValueError('invalid steps')
    names = [s.name for s in workflow.steps if isinstance(s, Step)]
    if len(names) != len(workflow.steps) or len(set(names)) != len(names) or any(not isinstance(n, str) or not _NAME.fullmatch(n) for n in names): raise ValueError('invalid step names')
    by_name = {s.name: s for s in workflow.steps}
    for step in workflow.steps:
        if step.kind not in {'task', 'approval', 'nested', 'fanout'} or step.on_failure not in {'stop', 'continue'} or step.join not in {'all_success', 'all_done'}: raise ValueError('invalid step mode')
        if not isinstance(step.depends_on, tuple) or len(set(step.depends_on)) != len(step.depends_on) or any(d not in by_name or d == step.name for d in step.depends_on): raise ValueError('invalid dependencies')
        if not isinstance(step.timeout, (int, float)) or isinstance(step.timeout, bool) or not math.isfinite(step.timeout) or step.timeout <= 0: raise ValueError('invalid timeout')
        if not isinstance(step.max_attempts, int) or isinstance(step.max_attempts, bool) or not 1 <= step.max_attempts <= 10 or not isinstance(step.retry_safe, bool): raise ValueError('invalid retry policy')
        if step.max_attempts > 1 and not step.retry_safe: raise ValueError('retries require retry_safe')
        validate_schema(step.input_schema); validate_schema(step.output_schema)
        if step.kind in {'task', 'fanout'}:
            if not isinstance(step.target, str) or not step.target or len(step.target) > 200: raise ValueError('task target required')
        elif step.target is not None: raise ValueError('target not allowed')
        if step.kind == 'nested':
            if step.workflow is None: raise ValueError('nested workflow required')
            validate_workflow(step.workflow, depth=depth + 1)
        elif step.workflow is not None: raise ValueError('unexpected nested workflow')
        if step.kind == 'fanout':
            if step.item_output_schema is None or not isinstance(step.max_items, int) or isinstance(step.max_items, bool) or not 0 <= step.max_items <= 1000: raise ValueError('invalid fanout')
            validate_schema(step.item_output_schema)
        elif step.item_output_schema is not None: raise ValueError('unexpected item schema')
        if step.when is not None and not isinstance(step.when, Condition): raise ValueError('invalid condition')
        refs = _refs(step.input)
        if step.when is not None: refs |= _refs(step.when.value); json_bytes(step.when.equals)
        if not refs.issubset(set(step.depends_on)): raise ValueError('references require direct dependencies')
        if step.compensation:
            c = step.compensation
            if step.kind != 'task' or not isinstance(c, Compensation) or not isinstance(c.target, str) or not c.target or not isinstance(c.timeout, (float, int)) or isinstance(c.timeout, bool) or not math.isfinite(c.timeout) or c.timeout <= 0: raise ValueError('invalid compensation')
            validate_schema(c.input_schema); validate_schema(c.output_schema)
    if not _refs(workflow.output).issubset(set(names)): raise ValueError('unknown output reference')
    visited: set[str] = set()
    def visit(name: str, path: frozenset[str]):
        if name in path: raise ValueError('dependency cycle')
        if name in visited: return
        for dep in by_name[name].depends_on: visit(dep, path | {name})
        visited.add(name)
    for name in names: visit(name, frozenset())
    json_bytes(asdict_workflow(workflow))


def asdict_workflow(workflow: Workflow) -> dict[str, Any]:
    def convert(obj: Any) -> Any:
        if isinstance(obj, tuple): return [convert(x) for x in obj]
        if isinstance(obj, list): return [convert(x) for x in obj]
        if isinstance(obj, dict): return {k: convert(v) for k, v in obj.items()}
        return obj
    return convert(asdict(workflow))


def workflow_from_dict(data: Mapping[str, Any]) -> Workflow:
    def step(raw: dict[str, Any]) -> Step:
        raw = dict(raw); raw['depends_on'] = tuple(raw['depends_on'])
        if raw['workflow'] is not None: raw['workflow'] = workflow_from_dict(raw['workflow'])
        if raw['when'] is not None: raw['when'] = Condition(**raw['when'])
        if raw['compensation'] is not None: raw['compensation'] = Compensation(**raw['compensation'])
        return Step(**raw)
    result = Workflow(name=data['name'], version=data['version'], input_schema=data['input_schema'],
                      output_schema=data['output_schema'], steps=tuple(step(s) for s in data['steps']), output=data['output'])
    validate_workflow(result)
    return result
