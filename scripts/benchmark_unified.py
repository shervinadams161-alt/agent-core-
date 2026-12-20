#!/usr/bin/env python3
"""Deterministic performance benchmarks for the unified Agent Core subsystems."""

from __future__ import annotations

import tempfile
import time
from pathlib import Path

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import build_container
from agent_core.config import Settings
from agent_core.memory.permissions import MemoryActor
from agent_core.models import MemoryScope
from agent_core.multi_agent import AgentProfile, AgentRole, DelegatedStep
from agent_core.permissions.identity import TokenAuthority
from agent_core.reasoning import DeterministicPlanningStrategy, PlanningContext
from agent_core.workflow import WorkflowSpec, WorkflowStep


def main() -> None:
    with tempfile.TemporaryDirectory() as td:
        settings = Settings(
            db_path=str(Path(td) / "bench.db"),
            api_host="127.0.0.1",
            api_port=0,
            api_token="bench-token-1234",
            operator_key="bench-op-1234",
            log_level="ERROR",
            model_provider="mock",
            model="mock-fast",
        )
        c = build_container(settings, env={})
        try:
            # 1. Reasoning plan generation (100 iterations)
            goal = c.goal_manager.create("Benchmark planning")
            t0 = time.perf_counter()
            for _ in range(100):
                c.planning_engine.plan(
                    goal,
                    DeterministicPlanningStrategy(),
                    PlanningContext(),
                )
            plan_ms = (time.perf_counter() - t0) * 1000

            # 2. Hybrid Memory (insert 100 + 20 hybrid queries)
            agent = c.agents.register(RegisterAgentRequest(name="bench-agent"))
            actor = MemoryActor.agent(agent.id)
            t0 = time.perf_counter()
            for i in range(100):
                c.memories.remember(
                    actor=actor,
                    agent_id=agent.id,
                    scope=MemoryScope.AGENT,
                    kind="fact",
                    content=f"Distributed orchestration checkpoint {i} with SQLite WAL",
                    importance=0.7,
                )
            mem_write_ms = (time.perf_counter() - t0) * 1000
            t0 = time.perf_counter()
            for _ in range(20):
                c.hybrid_memory.search(
                    actor=actor, agent_id=agent.id, query="SQLite WAL checkpoint", limit=10
                )
            mem_search_ms = (time.perf_counter() - t0) * 1000

            # 3. WorkflowEngine 10-step parallel DAG (20 runs)
            steps = [WorkflowStep(step_id="root", action=lambda _: "ok")]
            for i in range(8):
                steps.append(
                    WorkflowStep(
                        step_id=f"w{i}",
                        action=lambda out, i=i: f"{out['root']}:{i}",
                        depends_on=("root",),
                    )
                )
            steps.append(
                WorkflowStep(
                    step_id="join",
                    action=lambda out: len(out),
                    depends_on=tuple(f"w{i}" for i in range(8)),
                )
            )
            wf = WorkflowSpec(workflow_id="bench_wf", steps=tuple(steps))
            t0 = time.perf_counter()
            for _ in range(20):
                c.workflow_engine.run(wf)
            wf_ms = (time.perf_counter() - t0) * 1000

            # 4. Supervisor coordination (20 runs x 3 steps)
            c.capability_registry.register(
                AgentProfile(
                    agent_id="sup-w1", role=AgentRole.EXECUTOR, capabilities=frozenset({"compute"})
                )
            )
            dsteps = [
                DelegatedStep(step_id=f"d{i}", required_capability="compute") for i in range(3)
            ]
            t0 = time.perf_counter()
            for _ in range(20):
                c.supervisor.coordinate(dsteps, lambda p, sid, pl: f"{sid}:ok")
            sup_ms = (time.perf_counter() - t0) * 1000

            # 5. TokenAuthority (1000 issue + verify)
            auth = TokenAuthority("bench-signing-key-1234")
            t0 = time.perf_counter()
            for _ in range(1000):
                tok = auth.issue(agent.id, scopes=("agent:run",))
                auth.verify(tok, required_scope="agent:run")
            auth_ms = (time.perf_counter() - t0) * 1000

            print(f"BENCH_PLAN_100_MS={plan_ms:.2f}")
            print(f"BENCH_MEM_WRITE_100_MS={mem_write_ms:.2f}")
            print(f"BENCH_MEM_HYBRID_SEARCH_20_MS={mem_search_ms:.2f}")
            print(f"BENCH_WORKFLOW_20x10_MS={wf_ms:.2f}")
            print(f"BENCH_SUPERVISOR_20x3_MS={sup_ms:.2f}")
            print(f"BENCH_TOKEN_AUTH_1000_MS={auth_ms:.2f}")
        finally:
            c.close()


if __name__ == "__main__":
    main()
