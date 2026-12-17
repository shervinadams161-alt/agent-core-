"""Supervisor Agent for role-based delegation, verification, and failure recovery."""

from __future__ import annotations

import concurrent.futures
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..errors import DelegationError
from ..events.bus import EventBus
from .bus import AgentMessageBus
from .contracts import (
    AgentMessage,
    AgentProfile,
    DelegationPolicy,
    DelegationResult,
    MessageType,
)
from .registry import CapabilityRegistry

WorkerExecutor = Callable[[AgentProfile, str, Mapping[str, Any]], str]
ResultVerifier = Callable[[str, str], bool]


class TerminalDelegationError(DelegationError):
    """The selected worker reached a terminal outcome; do not fail over.

    Once a worker has started a task (and potentially caused external effects)
    the supervisor must not repeat it on another agent.  The executor keeps
    the captured outcome and the DAG scheduler surfaces that failure.
    """


@dataclass(frozen=True, slots=True)
class DelegatedStep:
    step_id: str
    required_capability: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    #: Optional tool grant a worker must hold in addition to the capability.
    #: The capability registry models both as capabilities, so filtering here
    #: prevents a supervisor from choosing an agent that will fail preflight.
    required_tool: str | None = None


@dataclass(frozen=True, slots=True)
class CoordinationReport:
    supervisor_id: str
    succeeded: bool
    results: Mapping[str, DelegationResult]
    failed_steps: tuple[str, ...]


def _default_verifier(step_id: str, output: str) -> bool:
    return bool(output and output.strip())


class SupervisorAgent:
    """Coordinates specialized agents with isolation, verification, and re-delegation."""

    def __init__(
        self,
        supervisor_id: str,
        registry: CapabilityRegistry,
        bus: AgentMessageBus,
        *,
        policy: DelegationPolicy | None = None,
        verifier: ResultVerifier | None = None,
        max_workers: int = 4,
        events: EventBus | None = None,
    ) -> None:
        self.supervisor_id = supervisor_id
        self.registry = registry
        self.bus = bus
        self.policy = policy or DelegationPolicy()
        self.verifier = verifier or _default_verifier
        self._max_workers = max(1, max_workers)
        self._events = events

    def coordinate(
        self,
        steps: Sequence[DelegatedStep],
        executor: WorkerExecutor,
        *,
        depth: int = 1,
    ) -> CoordinationReport:
        """Delegate independent steps in parallel with automatic failover to backup agents."""
        results: dict[str, DelegationResult] = {}
        failed_steps: list[str] = []

        def _run_step(step: DelegatedStep) -> DelegationResult:
            candidates = self.registry.discover(required_capability=step.required_capability)
            if step.required_tool:
                candidates = [
                    candidate
                    for candidate in candidates
                    if step.required_tool in candidate.capabilities
                ]
            if not candidates:
                return DelegationResult(
                    step_id=step.step_id,
                    agent_id="none",
                    succeeded=False,
                    error=f"No healthy agent found for capability {step.required_capability!r}",
                    attempts=0,
                )
            last_error = "delegation failed"
            attempts = 0
            attempted_agent_id = candidates[0].agent_id
            for attempt_idx, candidate in enumerate(candidates, start=1):
                attempts = attempt_idx
                attempted_agent_id = candidate.agent_id
                try:
                    self.policy.validate_delegation(candidate, depth=depth)
                    req_msg = AgentMessage(
                        sender_id=self.supervisor_id,
                        recipient_id=candidate.agent_id,
                        message_type=MessageType.DELEGATION,
                        payload={
                            "step_id": step.step_id,
                            "capability": step.required_capability,
                            **dict(step.payload),
                        },
                    )
                    self.bus.send(req_msg)
                    output = executor(candidate, step.step_id, step.payload)
                    verified = self.verifier(step.step_id, output)
                    if self.policy.require_result_verification and not verified:
                        raise DelegationError(f"Verification failed for step {step.step_id!r}")
                    res_msg = AgentMessage(
                        sender_id=candidate.agent_id,
                        recipient_id=self.supervisor_id,
                        message_type=MessageType.TASK_RESULT,
                        payload={"step_id": step.step_id, "verified": verified},
                    )
                    self.bus.send(res_msg)
                    self.registry.record_success(candidate.agent_id)
                    return DelegationResult(
                        step_id=step.step_id,
                        agent_id=candidate.agent_id,
                        succeeded=True,
                        output=output,
                        verified=verified,
                        attempts=attempt_idx,
                    )
                except Exception as exc:
                    last_error = str(exc) or type(exc).__name__
                    self.registry.record_failure(candidate.agent_id)
                    if isinstance(exc, TerminalDelegationError):
                        break
            return DelegationResult(
                step_id=step.step_id,
                agent_id=attempted_agent_id,
                succeeded=False,
                error=last_error,
                attempts=attempts,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=self._max_workers) as pool:
            futs = {pool.submit(_run_step, s): s for s in steps}
            for fut, step in futs.items():
                res = fut.result()
                results[step.step_id] = res
                if not res.succeeded:
                    failed_steps.append(step.step_id)

        return CoordinationReport(
            supervisor_id=self.supervisor_id,
            succeeded=len(failed_steps) == 0,
            results=results,
            failed_steps=tuple(failed_steps),
        )

    def coordinate_runtime(
        self,
        steps: Sequence[DelegatedStep],
        *,
        agent_service: Any,
        session_service: Any,
        task_service: Any,
        runtime: Any,
        depth: int = 1,
    ) -> CoordinationReport:
        """Delegate steps through canonical AgentService, TaskService, and SequentialRuntime."""
        from ..models import TaskStatus

        self.registry.sync_from_agent_service(agent_service)

        def _runtime_executor(
            profile: AgentProfile, step_id: str, payload: Mapping[str, Any]
        ) -> str:
            tool_name = str(payload.get("tool") or "").strip()
            if not tool_name:
                raise DelegationError(f"Delegated step {step_id!r} must declare 'tool' in payload")
            ag = agent_service.get(profile.agent_id)
            if tool_name not in ag.allowed_tools:
                raise DelegationError(
                    f"Agent {profile.agent_id!r} is not authorized to execute tool {tool_name!r}"
                )
            session = session_service.create(
                agent_id=profile.agent_id,
                title=f"delegated:{step_id}",
                metadata={"supervisor_id": self.supervisor_id, "step_id": step_id},
            )
            arguments = dict(payload.get("arguments") or {})
            task = task_service.create(
                agent_id=profile.agent_id,
                session_id=session.id,
                title=f"Delegated step {step_id}",
                input={"steps": [{"id": step_id, "tool": tool_name, "arguments": arguments}]},
                metadata={"supervisor_id": self.supervisor_id, "delegated_step_id": step_id},
            )
            task_service.enqueue(task.id)
            executed = runtime.execute(task.id).task
            if executed.status != TaskStatus.SUCCEEDED:
                raise DelegationError(
                    f"Delegated task {task.id} failed with status {executed.status.value}"
                )
            return str(executed.result or "succeeded")

        return self.coordinate(steps, _runtime_executor, depth=depth)
