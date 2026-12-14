"""Single-host durable workflow coordinator and task execution interfaces."""
from __future__ import annotations

import concurrent.futures
import contextvars
import hashlib
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from agent_tools import ContractError, json_bytes, validate
from .spec import Step, Workflow, workflow_from_dict
from .store import CancellationRequested, WorkflowStore


@dataclass(frozen=True)
class TaskRequest:
    owner: str
    run_id: str
    step: str
    target: str
    input: Any
    timeout: float
    idempotency_key: str
    cancel: threading.Event
    queued_at: float | None = None
    attempt: int = 1


@dataclass(frozen=True)
class TaskResult:
    status: str  # succeeded, retryable, failed, cancelled, unknown
    output: Any = None


class TaskExecutor(Protocol):
    """Trusted host adapter; must honor cancellation, deadline and idempotency contract."""
    def execute(self, request: TaskRequest) -> TaskResult: ...


class ToolTaskExecutor:
    """Route tool:<name>@<version> tasks through the existing governed ToolEngine."""
    def __init__(self, engine: Any, principal_for_owner: Callable[[str], str], *, approval_for_request: Callable[[TaskRequest], str | None] | None = None):
        self.engine, self.principal_for_owner, self.approval_for_request = engine, principal_for_owner, approval_for_request

    def execute(self, request: TaskRequest) -> TaskResult:
        try:
            prefix, target = request.target.split(':', 1)
            name, tool_version = target.rsplit('@', 1)
            if prefix != 'tool' or not name or not tool_version: return TaskResult('failed')
            approval = self.approval_for_request(request) if self.approval_for_request else None
            result = self.engine.execute(self.principal_for_owner(request.owner), name, tool_version, request.input,
                                         timeout=request.timeout, cancel=request.cancel,
                                         idempotency_key=request.idempotency_key, approval=approval)
            if result.status == 'ok': return TaskResult('succeeded', result.output)
            if result.status == 'cancelled' and request.cancel.is_set(): return TaskResult('cancelled')
            if result.status in {'invalid_request', 'invalid_input', 'denied', 'unavailable', 'idempotency_conflict'}: return TaskResult('failed')
            return TaskResult('unknown')
        except Exception:
            return TaskResult('unknown')


class RoutingExecutor:
    """Route target prefixes (e.g. agent:, tool:) to trusted host adapters."""
    def __init__(self, routes: dict[str, TaskExecutor]): self.routes = dict(routes)
    def execute(self, request: TaskRequest) -> TaskResult:
        executor = self.routes.get(request.target.partition(':')[0])
        return executor.execute(request) if executor else TaskResult('failed')


def _resolve(value: Any, inputs: Any, steps: dict[str, dict[str, Any]]) -> Any:
    if isinstance(value, dict):
        if '$input' in value:
            key = value['$input']
            return inputs if key == '' else inputs[key]
        if '$step' in value:
            row = steps[value['$step']]
            if row['state'] != 'succeeded': raise ValueError('referenced step not successful')
            output = row['output']
            return output[value['path']] if 'path' in value else output
        return {k: _resolve(v, inputs, steps) for k, v in value.items()}
    if isinstance(value, list): return [_resolve(v, inputs, steps) for v in value]
    return value


def _key(run_id: str, step: str, prefix: str = 'execute') -> str:
    return hashlib.sha256(f'{prefix}:{run_id}:{step}'.encode()).hexdigest()


class WorkflowEngine:
    def __init__(self, store: WorkflowStore, executor: TaskExecutor, *, max_parallel: int = 4, cancel_grace: float = 0.2):
        if not isinstance(max_parallel, int) or isinstance(max_parallel, bool) or not 1 <= max_parallel <= 64: raise ValueError('invalid parallel limit')
        if cancel_grace <= 0: raise ValueError('invalid cancellation grace')
        self.store, self.executor, self.max_parallel, self.cancel_grace = store, executor, max_parallel, cancel_grace

    def start(self, owner: str, workflow: Workflow, inputs: Any, *, idempotency_key: str | None = None) -> str:
        return self.store.create(owner, workflow, inputs, idempotency_key=idempotency_key)

    def run(self, owner: str, run_id: str, *, recover: bool = False) -> dict[str, Any]:
        with self.store.coordinator(): return self._drive(owner, run_id, recover=recover)

    def request_cancel(self, owner: str, run_id: str) -> None: self.store.request_cancel(owner, run_id)
    def approve(self, owner: str, run_id: str, step: str, actor: str, approved: bool) -> None: self.store.approve(owner, run_id, step, actor, approved)

    def resolve_interrupted(self, owner: str, run_id: str, step: str, *, retry: bool, actor: str) -> None:
        """Operator decision after checking the prior side effect; never automatic for unsafe tasks."""
        if not isinstance(actor, str) or not actor.strip() or not isinstance(retry, bool): raise ValueError('operator decision required')
        with self.store.coordinator():
            rows = {r['name']: r for r in self.store.steps(owner, run_id)}
            if step not in rows or rows[step]['state'] != 'interrupted': raise ValueError('step not interrupted')
            self.store.transition_step(owner, run_id, step, 'pending' if retry else 'failed', error='operator_decision', actor=actor)

    def rollback(self, owner: str, run_id: str, *, retry_uncertain: bool = False, actor: str) -> list[dict[str, Any]]:
        """Explicitly compensate completed task steps, in reverse completion order."""
        if not isinstance(actor, str) or not actor.strip(): raise ValueError('operator required')
        with self.store.coordinator():
            run = self.store.get_run(owner, run_id)
            if not run: raise LookupError('workflow run not found')
            if run['state'] not in {'succeeded', 'partial', 'failed', 'cancelled'}: raise ValueError('workflow is not terminal')
            specs = {s.name: s for s in workflow_from_dict(run['definition']).steps}
            rows = {r['name']: r for r in self.store.steps(owner, run_id)}
            done = [e['step'] for e in self.store.history(owner, run_id)
                    if e['action'] == 'transition' and e['state'] == 'succeeded' and e['step'] in specs]
            for name in reversed(done):
                spec, row = specs[name], rows[name]
                if spec.compensation is None or row['state'] != 'succeeded' or row['compensation_state'] == 'succeeded': continue
                state = row['compensation_state']
                if state == 'running':
                    self.store.compensation_transition(owner, run_id, name, 'running', 'interrupted', actor=actor)
                    break
                if state in {'failed', 'interrupted'} and not retry_uncertain: break
                c = spec.compensation
                payload = {'input': row['input'], 'output': row['output']}
                self.store.compensation_transition(owner, run_id, name, state, 'running', actor=actor)
                started = False
                try:
                    validate(payload, c.input_schema)
                    cancel = threading.Event()
                    request = TaskRequest(owner, run_id, name + ':compensate', c.target, payload, c.timeout, _key(run_id, name, 'compensate'), cancel)
                    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                    started = True
                    context = contextvars.copy_context()
                    future = pool.submit(context.run, self.executor.execute, request)
                    try:
                        result = future.result(timeout=c.timeout)
                    except concurrent.futures.TimeoutError:
                        cancel.set()
                        self.store.compensation_transition(owner, run_id, name, 'running', 'interrupted', actor=actor)
                        break
                    finally:
                        pool.shutdown(wait=False, cancel_futures=True)
                    if not isinstance(result, TaskResult) or result.status != 'succeeded': raise ValueError('compensation failed')
                    validate(result.output, c.output_schema)
                    self.store.compensation_transition(owner, run_id, name, 'running', 'succeeded', actor=actor)
                except Exception:
                    self.store.compensation_transition(owner, run_id, name, 'running', 'interrupted' if started else 'failed', actor=actor)
                    break
            return self.store.steps(owner, run_id)

    def _drive(self, owner: str, run_id: str, *, recover: bool, parent_cancel: Callable[[], bool] | None = None) -> dict[str, Any]:
        run = self.store.get_run(owner, run_id)
        if run is None: raise LookupError('workflow run not found')
        if run['state'] in {'succeeded','partial','failed','cancelled'}: return run
        workflow = workflow_from_dict(run['definition']); specs = {s.name: s for s in workflow.steps}
        # Running checkpoints on entry belong to a previous coordinator; result is unknown.
        for row in self.store.steps(owner, run_id):
            if row['state'] == 'running':
                spec = specs[row['parent_step'] or row['name']]
                if recover and spec.retry_safe:
                    self.store.transition_step(owner, run_id, row['name'], 'pending', error='recovered_retry')
                else:
                    self.store.transition_step(owner, run_id, row['name'], 'interrupted', error='unknown_outcome')
        if run['state'] != 'running': self.store.transition_run(owner, run_id, 'running')
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=self.max_parallel)
        active: dict[str, tuple[Any, threading.Event, float, Step]] = {}
        cancellation_started: float | None = None
        child_driven: set[str] = set()
        try:
            while True:
                run = self.store.get_run(owner, run_id)
                if parent_cancel and parent_cancel() and not run['cancel_requested']:
                    self.store.request_cancel(owner, run_id); run = self.store.get_run(owner, run_id)
                cancelling = bool(run['cancel_requested'])
                if cancelling and cancellation_started is None: cancellation_started = time.monotonic()
                rows = {r['name']: r for r in self.store.steps(owner, run_id)}
                # Harvest finished tasks or conservatively block when completion is unknown.
                for name, (future, cancel, deadline, spec) in list(active.items()):
                    if cancelling: cancel.set()
                    timed_out = time.monotonic() >= deadline
                    abandoned = cancelling and cancellation_started is not None and time.monotonic() - cancellation_started >= self.cancel_grace
                    if not future.done() and (timed_out or abandoned):
                        cancel.set(); self.store.transition_step(owner, run_id, name, 'interrupted', error='timeout_unknown' if timed_out else 'cancel_unknown')
                        del active[name]; continue
                    if not future.done(): continue
                    try: result = future.result()
                    except Exception: result = TaskResult('unknown')
                    if cancelling:
                        if isinstance(result, TaskResult) and result.status == 'succeeded':
                            try:
                                schema = spec.item_output_schema if rows[name]['parent_step'] else spec.output_schema
                                validate(result.output, schema)
                                self.store.transition_step(owner, run_id, name, 'succeeded', output=result.output)
                            except (ContractError, ValueError, TypeError):
                                self.store.transition_step(owner, run_id, name, 'interrupted', error='cancel_unknown')
                        elif isinstance(result, TaskResult) and result.status == 'cancelled':
                            self.store.transition_step(owner, run_id, name, 'cancelled')
                        else:
                            self.store.transition_step(owner, run_id, name, 'interrupted', error='cancel_unknown')
                        del active[name]; continue
                    if timed_out:
                        self.store.transition_step(owner, run_id, name, 'interrupted', error='timeout_unknown'); del active[name]; continue
                    if not isinstance(result, TaskResult): result = TaskResult('unknown')
                    if result.status == 'succeeded':
                        try:
                            schema = spec.item_output_schema if rows[name]['parent_step'] else spec.output_schema
                            validate(result.output, schema)
                            self.store.transition_step(owner, run_id, name, 'succeeded', output=result.output)
                        except (ContractError, ValueError, TypeError):
                            self.store.transition_step(owner, run_id, name, 'interrupted', error='invalid_output_unknown')
                    elif result.status == 'retryable' and spec.retry_safe and rows[name]['attempt'] < spec.max_attempts:
                        self.store.transition_step(owner, run_id, name, 'pending', error='retryable')
                    elif result.status in {'failed', 'retryable'}:
                        self.store.transition_step(owner, run_id, name, 'failed', error='task_failed')
                    else:
                        self.store.transition_step(owner, run_id, name, 'interrupted', error='unknown_outcome')
                    del active[name]
                rows = {r['name']: r for r in self.store.steps(owner, run_id)}
                if any(r['state'] == 'interrupted' for r in rows.values()) and not active:
                    self.store.transition_run(owner, run_id, 'blocked'); return self.store.get_run(owner, run_id)
                if any(r['state'] == 'interrupted' for r in rows.values()) and active:
                    time.sleep(.01); continue
                if cancelling:
                    child_blocked = False
                    for row in rows.values():
                        if row['state'] in {'pending','waiting'}:
                            if row['child_id']:
                                child = self.store.get_run(owner, row['child_id'])
                                if child and child['state'] not in {'succeeded','partial','failed','cancelled'}:
                                    if not child['cancel_requested']: self.store.request_cancel(owner, row['child_id'])
                                    child = self._drive(owner, row['child_id'], recover=recover)
                                    if child['state'] == 'blocked': child_blocked = True; continue
                            self.store.transition_step(owner, run_id, row['name'], 'cancelled')
                    if not active:
                        self.store.transition_run(owner, run_id, 'blocked' if child_blocked else 'cancelled'); return self.store.get_run(owner, run_id)
                    time.sleep(.01); continue
                stop = any(r['state'] == 'failed' and r['parent_step'] is None and specs[r['name']].on_failure == 'stop' for r in rows.values())
                if stop:
                    child_blocked = False
                    for row in rows.values():
                        if row['state'] == 'pending': self.store.transition_step(owner, run_id, row['name'], 'skipped')
                        elif row['state'] == 'waiting':
                            if row['child_id']:
                                child = self.store.get_run(owner, row['child_id'])
                                if child and child['state'] not in {'succeeded','partial','failed','cancelled'}:
                                    if not child['cancel_requested']: self.store.request_cancel(owner, row['child_id'])
                                    child = self._drive(owner, row['child_id'], recover=recover)
                                    if child['state'] == 'blocked': child_blocked = True; continue
                            self.store.transition_step(owner, run_id, row['name'], 'cancelled')
                    if not active:
                        try:
                            self.store.transition_run(owner, run_id, 'blocked' if child_blocked else 'failed'); return self.store.get_run(owner, run_id)
                        except CancellationRequested:
                            continue
                    time.sleep(.01); continue
                progressed = False
                # Complete fanout barriers and reconcile child workflows.
                for name, row in list(rows.items()):
                    if row['state'] != 'waiting' or row['parent_step'] is not None: continue
                    spec = specs[name]
                    if spec.kind == 'fanout':
                        children = sorted((r for r in rows.values() if r['parent_step'] == name), key=lambda r: r['ordinal'])
                        if all(c['state'] in {'succeeded','failed','skipped','cancelled'} for c in children):
                            output = [c['output'] for c in children]
                            try:
                                if not all(c['state'] == 'succeeded' for c in children): raise ValueError('fanout failed')
                                validate(output, spec.output_schema)
                                self.store.transition_step(owner, run_id, name, 'succeeded', output=output)
                            except (ContractError, ValueError): self.store.transition_step(owner, run_id, name, 'failed', error='fanout_failed')
                            progressed = True
                    elif spec.kind == 'nested' and row['child_id'] and not active and name not in child_driven:
                        child_driven.add(name)
                        child = self._drive(owner, row['child_id'], recover=recover,
                                            parent_cancel=lambda: bool(self.store.get_run(owner, run_id)['cancel_requested']))
                        if child['state'] == 'succeeded':
                            try:
                                validate(child['output'], spec.output_schema)
                                self.store.transition_step(owner, run_id, name, 'succeeded', output=child['output'])
                            except ContractError: self.store.transition_step(owner, run_id, name, 'failed', error='invalid_output')
                            progressed = True
                        elif child['state'] in {'failed','partial','cancelled'}:
                            self.store.transition_step(owner, run_id, name, 'failed', error='nested_failed'); progressed = True
                        elif child['state'] == 'blocked':
                            self.store.transition_run(owner, run_id, 'blocked'); return self.store.get_run(owner, run_id)
                if progressed: continue
                rows = {r['name']: r for r in self.store.steps(owner, run_id)}
                for name, row in list(rows.items()):
                    if row['state'] != 'pending': continue
                    spec = specs[row['parent_step'] or name]
                    if row['parent_step'] is None:
                        deps = [rows[d]['state'] for d in spec.depends_on]
                        if any(s not in {'succeeded','failed','skipped','cancelled'} for s in deps): continue
                        if spec.join == 'all_success' and any(s != 'succeeded' for s in deps):
                            self.store.transition_step(owner, run_id, name, 'skipped'); progressed = True; continue
                    try:
                        if row['parent_step'] is None and spec.when is not None and json_bytes(_resolve(spec.when.value, run['inputs'], rows)) != json_bytes(spec.when.equals):
                            self.store.transition_step(owner, run_id, name, 'skipped'); progressed = True; continue
                        payload = row['input'] if row['parent_step'] else _resolve(spec.input, run['inputs'], rows)
                        if spec.kind != 'fanout' or row['parent_step']: validate(payload, spec.input_schema)
                        if row['parent_step'] is None and spec.kind == 'approval':
                            self.store.transition_step(owner, run_id, name, 'waiting', input=payload); progressed = True; continue
                        if row['parent_step'] is None and spec.kind == 'nested':
                            self.store.create_child(owner, run_id, name, spec.workflow, payload); progressed = True; continue
                        if row['parent_step'] is None and spec.kind == 'fanout':
                            if not isinstance(payload, list) or len(payload) > spec.max_items: raise ValueError('invalid fanout')
                            for item in payload: validate({'item': item}, spec.input_schema)
                            self.store.expand_fanout(owner, run_id, name, payload); progressed = True; continue
                        if len(active) >= self.max_parallel: continue
                        self.store.transition_step(owner, run_id, name, 'running', input=payload, increment_attempt=True)
                        event = threading.Event()
                        request = TaskRequest(owner, run_id, name, spec.target, payload, spec.timeout, _key(run_id, name), event, time.monotonic(), row['attempt'] + 1)
                        context = contextvars.copy_context()
                        future = pool.submit(context.run, self.executor.execute, request)
                        active[name] = (future, event, time.monotonic() + spec.timeout, spec); progressed = True
                    except CancellationRequested:
                        progressed = True; break
                    except (ContractError, ValueError, KeyError, TypeError, IndexError):
                        self.store.transition_step(owner, run_id, name, 'failed', error='invalid_input'); progressed = True
                if progressed: continue
                if active:
                    concurrent.futures.wait([x[0] for x in active.values()], timeout=.02, return_when=concurrent.futures.FIRST_COMPLETED)
                    continue
                rows = {r['name']: r for r in self.store.steps(owner, run_id)}
                if any(r['state'] == 'waiting' for r in rows.values()):
                    self.store.transition_run(owner, run_id, 'waiting'); return self.store.get_run(owner, run_id)
                if any(r['state'] == 'pending' for r in rows.values()):
                    self.store.transition_run(owner, run_id, 'blocked'); return self.store.get_run(owner, run_id)
                try:
                    output = _resolve(workflow.output, run['inputs'], rows); validate(output, workflow.output_schema)
                    state = 'partial' if any(r['state'] == 'failed' and r['parent_step'] is None for r in rows.values()) else 'succeeded'
                    self.store.transition_run(owner, run_id, state, output=output)
                except CancellationRequested:
                    continue
                except (ContractError, ValueError, KeyError, TypeError, IndexError):
                    try:
                        self.store.transition_run(owner, run_id, 'failed')
                    except CancellationRequested:
                        continue
                return self.store.get_run(owner, run_id)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
