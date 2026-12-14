"""Run a deterministic multi-step goal using the Phase 5 reasoning API."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core import AgentConfig, Orchestrator
from agent_core.reasoning import EvaluationCriteria, GoalManager, GoalRunner, GoalStatus, ReasoningConfig


def main() -> None:
    reasoning = ReasoningConfig(max_parallel_tasks=4)
    goals = GoalManager(reasoning)
    goal = goals.create(
        "research; draft; review",
        priority=80,
        criteria=EvaluationCriteria(
            required_terms=("approved",),
            any_of=(("review", "audit"),),
            min_chars=5,
        ),
        ttl_seconds=60,
    )
    orchestrator = Orchestrator(AgentConfig(max_workers=4, default_timeout=5.0))

    def handle(task, context):
        if task.id == "step-1":
            return "Research findings"
        if task.id == "step-2":
            return f"Draft based on: {context.dependency_results['step-1']}"
        return "Review complete: approved."

    try:
        result = GoalRunner(goals, orchestrator, config=reasoning).run_goal(
            goal.id,
            handler=handle,
        )
        print(f"status: {result.status.value}")
        print(f"output: {result.output}")
        print(f"plans: {len(result.plan_history)}; decisions: {len(result.decisions)}")
        if result.status != GoalStatus.COMPLETED:
            raise SystemExit(result.error or "goal did not complete")
    finally:
        orchestrator.shutdown()


if __name__ == "__main__":
    main()
