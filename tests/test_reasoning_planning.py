"""Phase 5 task graphs, validation, alternatives, decisions and revision policy."""
import unittest

from agent_core.errors import PlanningError, ValidationError
from agent_core.reasoning import (
    DecisionEngine,
    DependencyGraph,
    DeterministicPlanningStrategy,
    EvaluationCriteria,
    GoalManager,
    PlanProposal,
    PlanningContext,
    PlanningEngine,
    ReasoningConfig,
    ScriptedPlanningStrategy,
    TaskOutcome,
    TaskRunStatus,
    TaskSpec,
)


class TestDependencyGraph(unittest.TestCase):
    def test_dependency_order_and_parallelizable_ready_tasks(self):
        tasks = (
            TaskSpec("research", "research", resources={"cpu": 1}),
            TaskSpec("outline", "outline", resources={"cpu": 1}),
            TaskSpec("draft", "draft", dependencies=("research",)),
            TaskSpec("edit", "edit", dependencies=("draft", "outline")),
        )
        graph = DependencyGraph(tasks)
        self.assertTrue(graph.valid)
        self.assertEqual(set(graph.parallelizable()), {"research", "outline"})
        batches = graph.schedule(resource_capacities={"cpu": 2}, max_parallel_tasks=2)
        self.assertEqual(batches, (("research", "outline"), ("draft",), ("edit",)))
        self.assertEqual(set(graph.topological_order()), {"research", "outline", "draft", "edit"})

    def test_completed_dependencies_are_satisfied_external_nodes(self):
        graph = DependencyGraph(
            (TaskSpec("next", "continue", dependencies=("already-done",)),),
            completed_ids={"already-done"},
        )
        self.assertTrue(graph.valid)
        self.assertEqual(graph.schedule(), (("next",),))

    def test_missing_dependencies_and_cycles_are_detected(self):
        missing = DependencyGraph((TaskSpec("a", "needs missing", dependencies=("unknown",)),))
        self.assertFalse(missing.valid)
        self.assertEqual(missing.missing_dependencies["a"], ("unknown",))
        cyclic = DependencyGraph((
            TaskSpec("a", "A", dependencies=("b",)),
            TaskSpec("b", "B", dependencies=("a",)),
        ))
        self.assertFalse(cyclic.valid)
        self.assertEqual(set(cyclic.cycles), {"a", "b"})
        with self.assertRaises(PlanningError):
            cyclic.schedule()

    def test_resource_budget_partitions_or_rejects_tasks(self):
        graph = DependencyGraph((
            TaskSpec("one", "one", resources={"gpu": 1}),
            TaskSpec("two", "two", resources={"gpu": 1}),
        ))
        self.assertEqual(
            graph.schedule(resource_capacities={"gpu": 1}, max_parallel_tasks=2),
            (("one",), ("two",)),
        )
        with self.assertRaises(PlanningError):
            graph.schedule(resource_capacities={"gpu": 0}, max_parallel_tasks=2)

    def test_long_reverse_order_chain_is_iterative_and_schedulable(self):
        task_count = 1200
        tasks = tuple(
            TaskSpec(
                f"task-{index}",
                f"task {index}",
                dependencies=(f"task-{index + 1}",) if index + 1 < task_count else (),
            )
            for index in range(task_count)
        )
        graph = DependencyGraph(tasks)
        self.assertTrue(graph.valid)
        expected = tuple(f"task-{index}" for index in reversed(range(task_count)))
        self.assertEqual(graph.topological_order(), expected)
        self.assertEqual(graph.schedule(), tuple((task_id,) for task_id in expected))


class TestPlanningEngine(unittest.TestCase):
    def setUp(self):
        self.goals = GoalManager()
        self.goal = self.goals.create("write a report", criteria=EvaluationCriteria(required_terms=("report",)))
        self.engine = PlanningEngine(ReasoningConfig())

    def test_simple_and_complex_deterministic_decomposition(self):
        simple = self.engine.plan(self.goal, DeterministicPlanningStrategy())
        self.assertEqual(len(simple.tasks), 1)
        complex_goal = self.goals.create("research; draft; review")
        plan = self.engine.plan(complex_goal, DeterministicPlanningStrategy())
        self.assertEqual([task.id for task in plan.tasks], ["step-1", "step-2", "step-3"])
        self.assertEqual([task.dependencies for task in plan.tasks], [(), ("step-1",), ("step-2",)])

    def test_plan_size_and_initial_evidence_are_bounded(self):
        limited = PlanningEngine(ReasoningConfig(max_tasks_per_plan=1))
        oversized = PlanProposal("two", (
            TaskSpec("first", "first"),
            TaskSpec("second", "second"),
        ), "too many")
        validation = limited.validate(self.goal, oversized, PlanningContext())
        self.assertFalse(validation.valid)
        self.assertTrue(any("limit is 1" in issue for issue in validation.issues))
        with self.assertRaises(ValidationError):
            self.engine.plan(
                self.goal,
                DeterministicPlanningStrategy(),
                additional_evidence="not a sequence",
            )

    def test_missing_prerequisite_cycle_resource_and_deadline_validation(self):
        missing = PlanProposal("needs-data", (
            TaskSpec("a", "use external data", prerequisites=("dataset-ready",)),
        ), "prerequisite test")
        validation = self.engine.validate(self.goal, missing, PlanningContext(now=1))
        self.assertFalse(validation.valid)
        self.assertEqual(validation.missing_prerequisites["a"], ("dataset-ready",))

        cycle = PlanProposal("cycle-plan", (
            TaskSpec("a", "A", dependencies=("b",)),
            TaskSpec("b", "B", dependencies=("a",)),
        ), "cycle test")
        self.assertFalse(self.engine.validate(self.goal, cycle, PlanningContext()).valid)

        resource = PlanProposal("gpu-plan", (
            TaskSpec("gpu", "needs GPU", resources={"gpu": 2}),
        ), "resource test")
        self.assertFalse(self.engine.validate(
            self.goal, resource, PlanningContext(resource_capacities={"gpu": 1})
        ).valid)

        deadline = PlanProposal("slow-plan", (
            TaskSpec("slow", "too slow", estimated_seconds=2),
        ), "deadline test")
        deadline_validation = self.engine.validate(
            self.goal, deadline, PlanningContext(now=10, deadline_at=11)
        )
        self.assertFalse(deadline_validation.valid)
        self.assertTrue(any("deadline" in issue for issue in deadline_validation.issues))

    def test_constraint_aware_alternative_selection_and_decision_metadata(self):
        slow = PlanProposal("slow", (TaskSpec("slow", "slow", estimated_seconds=5),), "slow alternative")
        parallel = PlanProposal("parallel", (
            TaskSpec("p1", "independent one", resources={"cpu": 1}, estimated_seconds=1),
            TaskSpec("p2", "independent two", resources={"cpu": 1}, estimated_seconds=1),
        ), "parallel alternative")
        strategy = ScriptedPlanningStrategy({0: (slow, parallel)})
        plan = self.engine.plan(
            self.goal,
            strategy,
            PlanningContext(resource_capacities={"cpu": 2}, max_parallel_tasks=2),
        )
        self.assertEqual(plan.strategy_id, "parallel")
        self.assertEqual(plan.batches, (("p1", "p2"),))
        self.assertIsNotNone(plan.decision)
        self.assertEqual(plan.decision.decision_type, "plan_selection")
        self.assertIn("deadline", plan.decision.rationale)
        self.assertGreaterEqual(plan.decision.confidence, 0.5)
        self.assertEqual(len(self.engine.decisions.history(goal_id=self.goal.id)), 1)

    def test_invalid_alternative_is_ignored_if_valid_candidate_exists(self):
        invalid = PlanProposal("missing-prereq", (
            TaskSpec("bad", "bad", prerequisites=("credential",)),
        ), "not feasible")
        valid = PlanProposal("valid", (TaskSpec("good", "ready"),), "ready")
        plan = self.engine.plan(
            self.goal,
            ScriptedPlanningStrategy({0: (invalid, valid)}),
        )
        self.assertEqual(plan.strategy_id, "valid")

    def test_tied_plan_scores_produce_neutral_confidence(self):
        first = PlanProposal("first", (TaskSpec("first-task", "work"),), "first option")
        second = PlanProposal("second", (TaskSpec("second-task", "work"),), "second option")
        plan = self.engine.plan(
            self.goal,
            ScriptedPlanningStrategy({0: (first, second)}),
        )
        self.assertEqual(plan.strategy_id, "first")
        self.assertEqual(plan.decision.confidence, 0.5)

    def test_failed_strategy_is_excluded_and_successful_work_is_preserved(self):
        initial = PlanProposal("initial-plan", (
            TaskSpec("done", "already done", strategy_id="stable"),
            TaskSpec("bad", "failed task", strategy_id="bad-strategy"),
        ), "initial")
        rejected = PlanProposal("bad-strategy", (TaskSpec("bad", "repeat"),), "must not repeat")
        fallback = PlanProposal("fallback", (
            TaskSpec("done", "do not rerun"),
            TaskSpec("bad", "try a different approach", action="recover", strategy_id="fallback"),
        ), "fallback")
        strategy = ScriptedPlanningStrategy({0: (initial,), 1: (rejected, fallback)})
        plan = self.engine.plan(self.goal, strategy)
        failure = TaskOutcome(plan.tasks[1], TaskRunStatus.FAILED, error="simulated", attempts=1)
        revised = self.engine.revise(
            self.goal,
            plan,
            strategy,
            PlanningContext(),
            outcomes=(failure,),
            completed_results={"done": "preserved"},
        )
        self.assertEqual(revised.strategy_id, "fallback")
        self.assertEqual([task.id for task in revised.tasks], ["bad"])
        self.assertEqual(revised.completed_results["done"], "preserved")
        self.assertIn("bad-strategy", revised.excluded_strategies)
        self.assertEqual(revised.parent_plan_id, plan.id)

    def test_repeating_failed_strategy_requires_new_evidence_or_constraints(self):
        proposal = PlanProposal("same-strategy", (
            TaskSpec("retry", "attempt", strategy_id="same-strategy"),
        ), "same")
        strategy = ScriptedPlanningStrategy({0: (proposal,), 1: (proposal,)})
        plan = self.engine.plan(self.goal, strategy)
        failed = TaskOutcome(plan.tasks[0], TaskRunStatus.FAILED, error="no", attempts=1)
        with self.assertRaises(PlanningError):
            self.engine.revise(self.goal, plan, strategy, PlanningContext(), outcomes=(failed,))
        allowed = self.engine.revise(
            self.goal,
            plan,
            strategy,
            PlanningContext(),
            outcomes=(failed,),
            additional_evidence=("new diagnostic result",),
        )
        self.assertEqual(allowed.strategy_id, "same-strategy")
        changed_context = self.engine.revise(
            self.goal,
            plan,
            strategy,
            PlanningContext(resource_capacities={"cpu": 1}),
            outcomes=(failed,),
        )
        self.assertEqual(changed_context.strategy_id, "same-strategy")

    def test_plan_revision_limit(self):
        config = ReasoningConfig(max_plan_revisions=0)
        engine = PlanningEngine(config)
        proposal = PlanProposal("only", (TaskSpec("one", "one"),), "one")
        plan = engine.plan(self.goal, ScriptedPlanningStrategy({0: (proposal,)}))
        with self.assertRaises(PlanningError):
            engine.revise(self.goal, plan, ScriptedPlanningStrategy({}), PlanningContext())

    def test_decision_history_is_bounded(self):
        decisions = DecisionEngine(ReasoningConfig(max_decisions=2))
        for index in range(3):
            decisions.record(
                goal_id=self.goal.id,
                decision_type="test",
                chosen_option=f"option-{index}",
                rationale="deterministic",
                confidence=0.8,
            )
        self.assertEqual([item.chosen_option for item in decisions.history()], ["option-1", "option-2"])


if __name__ == "__main__":
    unittest.main()
