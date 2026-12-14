"""Phase 5 goal identity, hierarchy, priorities, cancellation and expiry."""
import unittest

from agent_core.errors import NotFoundError, ValidationError
from agent_core.reasoning import EvaluationCriteria, GoalManager, GoalStatus, ReasoningConfig, SelfEvaluator


class TestGoalManager(unittest.TestCase):
    def test_create_tracking_hierarchy_and_priority_order(self):
        manager = GoalManager()
        parent = manager.create("parent", priority=40, goal_id="parent")
        low = manager.create("low child", priority=10, parent_id=parent.id, goal_id="child-low")
        high = manager.create("high child", priority=90, parent_id=parent.id, goal_id="child-high")
        self.assertEqual([goal.id for goal in manager.children(parent.id)], ["child-high", "child-low"])
        self.assertEqual([goal.id for goal in manager.list_goals(active_only=True)], ["child-high", "parent", "child-low"])
        self.assertEqual(manager.get(low.id).parent_id, parent.id)
        self.assertEqual(manager.children(parent.id, active_only=True), [high, low])

    def test_criteria_and_completion_require_successful_children(self):
        manager = GoalManager()
        parent = manager.create("parent", criteria=EvaluationCriteria(required_terms=("complete",)))
        child = manager.create("child", parent_id=parent.id)
        evaluation = SelfEvaluator().evaluate("complete", parent.criteria)
        with self.assertRaises(ValidationError):
            manager.complete(parent.id, result="complete", evaluation=evaluation)
        child_eval = SelfEvaluator().evaluate("done", child.criteria)
        manager.complete(child.id, result="done", evaluation=child_eval)
        complete_parent = manager.complete(parent.id, result="complete", evaluation=evaluation)
        self.assertEqual(complete_parent.status, GoalStatus.COMPLETED)
        self.assertEqual(complete_parent.result, "complete")
        self.assertFalse(manager.cancel(parent.id))

    def test_cancel_cascades_and_sets_cancellation_events(self):
        manager = GoalManager()
        parent = manager.create("parent")
        child = manager.create("child", parent_id=parent.id)
        grandchild = manager.create("grandchild", parent_id=child.id)
        self.assertTrue(manager.cancel(parent.id))
        self.assertEqual(manager.get(parent.id).status, GoalStatus.CANCELLED)
        self.assertEqual(manager.get(child.id).status, GoalStatus.CANCELLED)
        self.assertEqual(manager.get(grandchild.id).status, GoalStatus.CANCELLED)
        self.assertTrue(manager.cancellation_event(grandchild.id).is_set())
        self.assertFalse(manager.cancel(parent.id))

    def test_expiration_with_deterministic_clock(self):
        now = [100.0]
        manager = GoalManager(clock=lambda: now[0])
        parent = manager.create("parent", ttl_seconds=5)
        child = manager.create("child", parent_id=parent.id)
        self.assertEqual(manager.expire_due(now=104), [])
        now[0] = 106
        expired = manager.expire_due()
        self.assertEqual([goal.id for goal in expired], [parent.id])
        self.assertEqual(manager.get(parent.id).status, GoalStatus.EXPIRED)
        self.assertEqual(manager.get(child.id).status, GoalStatus.EXPIRED)
        self.assertTrue(manager.cancellation_event(child.id).is_set())
        with self.assertRaises(ValidationError):
            manager.expire_due(now=float("nan"))

    def test_invalid_goals_and_capacity(self):
        manager = GoalManager(ReasoningConfig(max_goals=1))
        with self.assertRaises(ValidationError):
            manager.create("  ")
        with self.assertRaises(ValidationError):
            manager.create("bad priority", priority=True)
        with self.assertRaises(NotFoundError):
            manager.create("orphan", parent_id="missing")
        with self.assertRaises(ValidationError):
            manager.create("bad ttl", ttl_seconds=float("nan"))
        manager.create("only")
        with self.assertRaises(ValidationError):
            manager.create("over capacity")

    def test_cancel_can_be_non_cascading(self):
        manager = GoalManager()
        parent = manager.create("parent")
        child = manager.create("child", parent_id=parent.id)
        manager.cancel(parent.id, cascade=False)
        self.assertEqual(manager.get(child.id).status, GoalStatus.ACTIVE)


if __name__ == "__main__":
    unittest.main()
