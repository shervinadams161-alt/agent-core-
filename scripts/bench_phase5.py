#!/usr/bin/env python3
"""Offline Phase 5 planning/execution microbenchmark (stdlib only).

Example: python3 scripts/bench_phase5.py --repetitions 3 --tasks 100
No provider, HTTP request, or external service is used.
"""
from __future__ import annotations

import argparse
import gc
import json
import os
import platform
import statistics
import sys
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core import AgentConfig, Orchestrator
from agent_core.reasoning import (
    EvaluationCriteria,
    GoalManager,
    GoalRunner,
    GoalStatus,
    PlanProposal,
    PlanningContext,
    PlanningEngine,
    ReasoningConfig,
    ScriptedPlanningStrategy,
    TaskSpec,
)


def one_sample(task_count: int) -> dict:
    reasoning = ReasoningConfig(
        max_tasks_per_plan=max(task_count, 1),
        max_parallel_tasks=4,
        max_plan_revisions=0,
        max_evaluation_rounds=0,
    )
    goals = GoalManager(reasoning)
    goal = goals.create("benchmark goal", criteria=EvaluationCriteria(min_chars=1))
    tasks = tuple(
        TaskSpec(
            id=f"bench-{index}",
            description=f"deterministic local task {index}",
            resources={"cpu": 1},
            estimated_seconds=0.001,
            strategy_id="benchmark",
        )
        for index in range(task_count)
    )
    proposal = PlanProposal("benchmark", tasks, "fixed offline benchmark plan")
    strategy = ScriptedPlanningStrategy({0: (proposal,)})
    context = PlanningContext(resource_capacities={"cpu": 4}, max_parallel_tasks=4)
    engine = PlanningEngine(reasoning)

    gc.collect()
    tracemalloc.start()
    base_current, _ = tracemalloc.get_traced_memory()
    plan_samples = []
    for _ in range(10):
        started = time.perf_counter()
        plan = engine.plan(goal, strategy, context)
        plan_samples.append(time.perf_counter() - started)
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    orchestrator = Orchestrator(AgentConfig(
        max_workers=4,
        max_queue_size=max(1000, task_count),
        max_task_history=max(10_000, task_count * 2),
        default_timeout=5.0,
    ))
    runner = GoalRunner(goals, orchestrator, config=reasoning)
    started = time.perf_counter()
    try:
        run_result = runner.run_goal(
            goal.id,
            strategy=strategy,
            handler=lambda spec, context: f"result-{spec.id}",
            context=context,
        )
        execution_seconds = time.perf_counter() - started
    finally:
        orchestrator.shutdown()
    if run_result.status != GoalStatus.COMPLETED:
        raise RuntimeError(f"benchmark goal did not complete: {run_result.status}: {run_result.error}")

    return {
        "task_count": task_count,
        "plan_median_ms": statistics.median(plan_samples) * 1000,
        "plan_median_us_per_task": statistics.median(plan_samples) * 1_000_000 / task_count,
        "batches": len(plan.batches),
        "execution_ms": execution_seconds * 1000,
        "execution_us_per_task": execution_seconds * 1_000_000 / task_count,
        "execution_tasks_per_s": task_count / execution_seconds,
        "observed_parallel_limit": max((len(batch) for batch in plan.batches), default=0),
        "tracemalloc_current_delta_bytes": current - base_current,
        "tracemalloc_peak_delta_bytes": peak - base_current,
        "decision_records": len(run_result.decisions),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--tasks", type=int, default=100)
    args = parser.parse_args()
    if args.repetitions < 1 or not 1 <= args.tasks <= 1000:
        parser.error("repetitions must be >=1 and tasks must be in [1, 1000]")
    samples = [one_sample(args.tasks) for _ in range(args.repetitions)]
    medians = {
        key: statistics.median(sample[key] for sample in samples)
        for key in samples[0]
    }
    print(json.dumps({
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "cpu_count_reported": os.cpu_count(),
        },
        "repetitions": args.repetitions,
        "samples": samples,
        "median": medians,
        "scope_note": "local planning and no-op handler only; no provider or network calls",
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
