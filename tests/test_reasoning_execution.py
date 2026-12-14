"""Phase 5 integration through Orchestrator, GoalManager and Agent lifecycle."""
import threading
import time
import unittest
from dataclasses import replace

from agent_core import Agent, AgentConfig, Orchestrator
from agent_core.errors import ValidationError
from agent_core.providers import MockProvider
from agent_core.reasoning import (
    DeterministicPlanningStrategy,
    EvaluationCriteria,
    GoalManager,
    GoalRunner,
    GoalStatus,
    PlanExecutor,
    PlanProposal,
    PlanningEngine,
    PlanningContext,
    ReasoningConfig,
    ScriptedPlanningStrategy,
    SelfEvaluator,
    TaskRunStatus,
    TaskSpec,
)


class TestGoalExecution(unittest.TestCase):
    def setUp(self):
        self.goals = GoalManager()
        self.orchestrator = Orchestrator(AgentConfig(max_workers=4, default_timeout=1.0))

    def tearDown(self):
        self.orchestrator.shutdown()

    def runner(self, config=None, agent=None):
        return GoalRunner(self.goals, self.orchestrator, config=config, agent=agent)

    def test_simple_goal_executes_and_evaluates(self):
        goal = self.goals.create("write a report", criteria=EvaluationCriteria(required_terms=("report",)))
        calls = []

        def handler(spec, context):
            calls.append((spec.id, spec.action, context.timeout))
            return "A concise report is ready."

        result = self.runner().run_goal(goal.id, handler=handler)
        self.assertEqual(result.status, GoalStatus.COMPLETED)
        self.assertEqual(result.output, "A concise report is ready.")
        self.assertEqual(self.goals.get(goal.id).result, result.output)
        self.assertEqual(len(result.plan_history), 1)
        self.assertTrue(result.evaluations[0].passed)
        self.assertEqual(calls[0][0], "step-1")
        self.assertTrue(result.decisions)

    def test_complex_goal_runs_sequential_steps_and_passes_dependency_results(self):
        goal = self.goals.create("research; draft; review", criteria=EvaluationCriteria(required_terms=("reviewed",)))
        seen_dependencies = []

        def handler(spec, context):
            seen_dependencies.append(dict(context.dependency_results))
            if spec.id == "step-1":
                return "research findings"
            if spec.id == "step-2":
                return "draft based on " + context.dependency_results["step-1"]
            return "reviewed"

        result = self.runner().run_goal(goal.id, handler=handler)
        self.assertEqual(result.status, GoalStatus.COMPLETED)
        self.assertEqual([len(plan.tasks) for plan in result.plan_history], [3])
        self.assertEqual(seen_dependencies, [{}, {"step-1": "research findings"}, {"step-2": "draft based on research findings"}])
        self.assertEqual(result.output, "reviewed")

    def test_executor_rejects_batch_larger_than_execution_limit(self):
        goal = self.goals.create("parallel work")
        proposal = PlanProposal("parallel", (
            TaskSpec("left", "left"),
            TaskSpec("right", "right"),
        ), "independent work")
        plan = PlanningEngine(ReasoningConfig(max_parallel_tasks=2)).plan(
            goal,
            ScriptedPlanningStrategy({0: (proposal,)}),
            PlanningContext(max_parallel_tasks=2),
        )
        calls = []
        executor = PlanExecutor(self.orchestrator, ReasoningConfig(max_parallel_tasks=1))
        with self.assertRaises(ValidationError):
            executor.execute(plan, lambda spec, context: calls.append(spec.id) or "done")
        self.assertEqual(calls, [])

    def test_executor_rechecks_declared_resource_capacity(self):
        goal = self.goals.create("use shared CPU capacity")
        proposal = PlanProposal("cpu", (
            TaskSpec("left", "left", resources={"cpu": 1}),
            TaskSpec("right", "right", resources={"cpu": 1}),
        ), "two independent CPU tasks")
        plan = PlanningEngine(ReasoningConfig(max_parallel_tasks=2)).plan(
            goal,
            ScriptedPlanningStrategy({0: (proposal,)}),
            PlanningContext(resource_capacities={"cpu": 2}, max_parallel_tasks=2),
        )
        invalid_plan = replace(plan, resource_capacities={"cpu": 1})
        calls = []
        executor = PlanExecutor(self.orchestrator, ReasoningConfig(max_parallel_tasks=2))
        with self.assertRaises(ValidationError):
            executor.execute(invalid_plan, lambda spec, context: calls.append(spec.id) or "done")
        self.assertEqual(calls, [])

    def test_incomplete_output_requests_bounded_additional_work(self):
        goal = self.goals.create("create a summary", criteria=EvaluationCriteria(required_terms=("complete",)))
        calls = []

        def handler(spec, context):
            calls.append((spec.action, dict(context.dependency_results)))
            return "partial" if spec.action == "complete" else "complete summary"

        result = self.runner().run_goal(goal.id, handler=handler)
        self.assertEqual(result.status, GoalStatus.COMPLETED)
        self.assertEqual(result.evaluation_rounds, 1)
        self.assertEqual(result.revisions, 1)
        self.assertEqual([call[0] for call in calls], ["complete", "improve"])
        self.assertEqual(calls[1][1], {"step-1": "partial"})
        self.assertEqual(len(result.evaluations), 2)

    def test_incomplete_result_stops_at_configured_evaluation_and_revision_limits(self):
        goal = self.goals.create("write something", criteria=EvaluationCriteria(required_terms=("must appear",)))
        result = self.runner(ReasoningConfig(max_evaluation_rounds=1, max_plan_revisions=1)).run_goal(
            goal.id,
            handler=lambda spec, context: "still incomplete",
        )
        self.assertEqual(result.status, GoalStatus.FAILED)
        self.assertEqual(result.revisions, 1)
        self.assertEqual(result.evaluation_rounds, 1)
        self.assertEqual(len(result.plan_history), 2)
        self.assertIn("required:must appear", result.error)

    def test_failure_replans_and_preserves_successful_work(self):
        goal = self.goals.create("complete all work", criteria=EvaluationCriteria(required_terms=("done",)))
        initial = PlanProposal("initial", (
            TaskSpec("prep", "prepare", strategy_id="initial"),
            TaskSpec("work", "perform work", strategy_id="failing-approach"),
            TaskSpec("finish", "finish", dependencies=("work",), strategy_id="initial"),
        ), "initial proposal")
        fallback = PlanProposal("fallback", (
            TaskSpec("prep", "must be preserved"),
            TaskSpec("work", "recover work", action="recover", strategy_id="fallback"),
            TaskSpec("finish", "finish", dependencies=("work",)),
        ), "recovery proposal")
        strategy = ScriptedPlanningStrategy({0: (initial,), 1: (fallback,)})
        calls = []

        def handler(spec, context):
            calls.append((spec.id, spec.action))
            if spec.id == "work" and spec.action != "recover":
                raise RuntimeError("simulated failure")
            if spec.id == "prep":
                return "prepared"
            if spec.id == "work":
                return "recovered work"
            return "done"

        result = self.runner().run_goal(goal.id, strategy=strategy, handler=handler)
        self.assertEqual(result.status, GoalStatus.COMPLETED)
        self.assertEqual(result.revisions, 1)
        self.assertEqual(calls.count(("prep", "complete")), 1)
        self.assertIn(("work", "recover"), calls)
        self.assertEqual(result.task_outcomes["work"].status, TaskRunStatus.SUCCEEDED)
        history = [item for item in result.task_history if item.task.id == "work"]
        self.assertEqual([item.status for item in history], [TaskRunStatus.FAILED, TaskRunStatus.SUCCEEDED])
        self.assertEqual(result.output, "prepared\ndone")

    def test_unrecoverable_failure_does_not_repeat_same_strategy(self):
        goal = self.goals.create("do a task")
        result = self.runner(ReasoningConfig(max_plan_revisions=5)).run_goal(
            goal.id,
            strategy=DeterministicPlanningStrategy(),
            handler=lambda spec, context: (_ for _ in ()).throw(RuntimeError("always fails")),
        )
        self.assertEqual(result.status, GoalStatus.FAILED)
        self.assertEqual(result.revisions, 1)
        self.assertEqual(len(result.plan_history), 2)
        self.assertEqual(result.task_outcomes["step-1"].status, TaskRunStatus.FAILED)

    def test_task_timeout_is_recorded_and_no_unbounded_retry(self):
        goal = self.goals.create("slow task")
        config = ReasoningConfig(task_timeout=0.05, max_task_attempts=2, max_plan_revisions=0)
        calls = []

        def handler(spec, context):
            calls.append(spec.id)
            time.sleep(0.15)
            return "too late"

        result = self.runner(config).run_goal(goal.id, handler=handler)
        self.assertEqual(result.status, GoalStatus.FAILED)
        self.assertEqual(result.task_outcomes["step-1"].status, TaskRunStatus.TIMED_OUT)
        self.assertEqual(result.task_outcomes["step-1"].attempts, 2)
        self.assertEqual(len(calls), 2)
        time.sleep(0.15)  # let bounded detached test calls return before teardown

    def test_goal_cancellation_interrupts_plan_wait(self):
        goal = self.goals.create("wait for cancel")
        started = threading.Event()
        release = threading.Event()
        result_holder = []
        errors = []

        def handler(spec, context):
            started.set()
            release.wait(2)
            return "late output"

        def run():
            try:
                result_holder.append(self.runner().run_goal(goal.id, handler=handler))
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=run)
        worker.start()
        self.assertTrue(started.wait(1))
        self.assertTrue(self.goals.cancel(goal.id))
        worker.join(1)
        release.set()
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        result = result_holder[0]
        self.assertEqual(result.status, GoalStatus.CANCELLED)
        self.assertEqual(result.task_outcomes["step-1"].status, TaskRunStatus.CANCELLED)
        self.assertEqual(self.goals.get(goal.id).status, GoalStatus.CANCELLED)

    def test_deadline_expiry_prevents_execution(self):
        now = [100.0]
        goals = GoalManager(clock=lambda: now[0])
        goal = goals.create("deadline goal", ttl_seconds=2)
        now[0] = 103.0
        calls = []
        runner = GoalRunner(goals, self.orchestrator, clock=lambda: now[0])
        result = runner.run_goal(goal.id, handler=lambda spec, context: calls.append(spec.id) or "ok")
        self.assertEqual(result.status, GoalStatus.EXPIRED)
        self.assertEqual(calls, [])

    def test_expiry_during_final_evaluation_prevents_completion(self):
        now = [100.0]
        goals = GoalManager(clock=lambda: now[0])
        goal = goals.create("complete before deadline", ttl_seconds=1)

        class AdvancingEvaluator:
            def evaluate(self, output, criteria):
                now[0] = 101.0
                return SelfEvaluator().evaluate(output, criteria)

        runner = GoalRunner(
            goals,
            self.orchestrator,
            evaluator=AdvancingEvaluator(),
            clock=lambda: now[0],
        )
        result = runner.run_goal(goal.id, handler=lambda spec, context: "done")
        self.assertEqual(result.status, GoalStatus.EXPIRED)
        self.assertEqual(goals.get(goal.id).status, GoalStatus.EXPIRED)
        self.assertEqual(result.output, "done")

    def test_deadline_expiring_during_execution_is_not_reported_as_cancellation(self):
        now = [100.0]
        goals = GoalManager(clock=lambda: now[0])
        goal = goals.create("expire while executing", ttl_seconds=1)
        proposal = PlanProposal("short", (
            TaskSpec("short-task", "short work", estimated_seconds=0.01),
        ), "short plan")
        strategy = ScriptedPlanningStrategy({0: (proposal,)})
        runner = GoalRunner(goals, self.orchestrator, clock=lambda: now[0])

        def handler(spec, context):
            now[0] = 101.0
            return "late"

        result = runner.run_goal(goal.id, strategy=strategy, handler=handler)
        self.assertEqual(result.status, GoalStatus.EXPIRED)
        self.assertEqual(goals.get(goal.id).status, GoalStatus.EXPIRED)

    def test_agent_lifecycle_is_used_by_default_handler(self):
        goal = self.goals.create("summarize with agent", criteria=EvaluationCriteria(required_terms=("echo",)))
        agent = Agent("reasoner", MockProvider())
        runner = self.runner(agent=agent)
        with self.assertRaises(ValidationError):
            runner.run_goal(goal.id)
        agent.start()
        result = runner.run_goal(goal.id)
        self.assertEqual(result.status, GoalStatus.COMPLETED)
        self.assertIn("echo:", result.output)
        self.assertGreater(agent.memory.count("reasoner"), 0)
        agent.stop()

    def test_parent_goal_waits_for_child_completion(self):
        parent = self.goals.create("parent")
        self.goals.create("child", parent_id=parent.id)
        with self.assertRaises(ValidationError):
            self.runner().run_goal(parent.id, handler=lambda spec, context: "parent")

    def test_infeasible_initial_resources_fail_closed(self):
        goal = self.goals.create("requires resources")
        contexts = [
            PlanningContext(resource_capacities={"gpu": 0}),
            PlanningContext(resource_capacities={"gpu": 1}),
        ]
        index = [0]

        def provide_context():
            value = contexts[min(index[0], 1)]
            index[0] += 1
            return value

        proposal = PlanProposal("gpu-plan", (
            TaskSpec("gpu-task", "gpu work", resources={"gpu": 1}, estimated_seconds=0.01),
        ), "requires GPU")
        strategy = ScriptedPlanningStrategy({0: (proposal,), 1: (proposal,)})
        # Initial invalid constraints fail before any task is dispatched.
        calls = []
        result = self.runner().run_goal(
            goal.id,
            strategy=strategy,
            handler=lambda spec, ctx: calls.append(spec.id) or "ok",
            context=provide_context,
        )
        self.assertEqual(result.status, GoalStatus.FAILED)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
