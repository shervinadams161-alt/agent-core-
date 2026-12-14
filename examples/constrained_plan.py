"""Compare valid candidate plans under a CPU budget without provider calls."""

import sys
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
    PlanningRequest,
    ReasoningConfig,
    TaskSpec,
)


class Alternatives:
    def propose(self, request: PlanningRequest) -> tuple[PlanProposal, ...]:
        return (
            PlanProposal(
                "parallel-sources",
                (
                    TaskSpec("source-a", "collect source A", resources={"cpu": 1}, estimated_seconds=0.1),
                    TaskSpec("source-b", "collect source B", resources={"cpu": 1}, estimated_seconds=0.1),
                    TaskSpec(
                        "synthesize",
                        "synthesize a verified result",
                        dependencies=("source-a", "source-b"),
                        resources={"cpu": 1},
                        estimated_seconds=0.1,
                    ),
                ),
                "Collect independent sources in parallel, then synthesize.",
            ),
            PlanProposal(
                "single-step",
                (
                    TaskSpec(
                        "single-report",
                        "produce a verified report in one step",
                        resources={"cpu": 1},
                        estimated_seconds=0.5,
                    ),
                ),
                "Use one slower, self-contained task.",
            ),
        )


def main() -> None:
    reasoning = ReasoningConfig(max_parallel_tasks=2)
    goals = GoalManager(reasoning)
    goal = goals.create(
        "produce a verified report",
        criteria=EvaluationCriteria(required_terms=("verified",)),
    )
    orchestrator = Orchestrator(AgentConfig(max_workers=2, default_timeout=5.0))

    def handle(task, context):
        if task.id == "source-a":
            return "source A findings"
        if task.id == "source-b":
            return "source B findings"
        if task.id == "synthesize":
            return (
                "Verified report using "
                f"{context.dependency_results['source-a']} and "
                f"{context.dependency_results['source-b']}"
            )
        return "Verified report from one bounded task"

    try:
        result = GoalRunner(goals, orchestrator, config=reasoning).run_goal(
            goal.id,
            strategy=Alternatives(),
            handler=handle,
            context=PlanningContext(
                resource_capacities={"cpu": 2},
                max_parallel_tasks=2,
            ),
        )
        print(f"status: {result.status.value}")
        if result.plan_history:
            plan = result.plan_history[0]
            print(f"selected: {plan.strategy_id}")
            print(f"batches: {plan.batches}")
            print(f"decision: {plan.decision.rationale}")
        if result.status != GoalStatus.COMPLETED:
            raise SystemExit(result.error or "goal did not complete")
    finally:
        orchestrator.shutdown()


if __name__ == "__main__":
    main()
