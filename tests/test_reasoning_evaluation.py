"""Phase 5 explicit self-evaluation and bounded reasoning configuration."""
import os
import unittest
from unittest.mock import patch

from agent_core.errors import ConfigurationError, ValidationError
from agent_core.reasoning import EvaluationCriteria, ReasoningConfig, SelfEvaluator


class TestSelfEvaluator(unittest.TestCase):
    def setUp(self):
        self.evaluator = SelfEvaluator()

    def test_required_any_of_forbidden_and_minimum_criteria(self):
        criteria = EvaluationCriteria(
            required_terms=("summary", "recommendation"),
            any_of=(("risk", "limitation"),),
            forbidden_terms=("secret-value",),
            min_chars=20,
        )
        passed = self.evaluator.evaluate(
            "Summary: risk considered; recommendation included.",
            criteria,
        )
        self.assertTrue(passed.passed)
        self.assertEqual(passed.confidence, 1.0)
        incomplete = self.evaluator.evaluate("summary only", criteria)
        self.assertFalse(incomplete.passed)
        self.assertTrue(incomplete.additional_work_justified)
        self.assertIn("required:recommendation", incomplete.missing)
        self.assertIn("any_of[0]:risk|limitation", incomplete.missing)

    def test_forbidden_output_is_incomplete(self):
        result = self.evaluator.evaluate(
            "contains secret-value", EvaluationCriteria(forbidden_terms=("secret-value",))
        )
        self.assertFalse(result.passed)
        self.assertEqual(result.forbidden_matches, ("secret-value",))
        self.assertTrue(result.additional_work_justified)

    def test_empty_criteria_requires_nonempty_output_by_default(self):
        criteria = EvaluationCriteria()
        self.assertFalse(self.evaluator.evaluate("", criteria).passed)
        self.assertTrue(self.evaluator.evaluate("done", criteria).passed)
        self.assertTrue(self.evaluator.evaluate("", EvaluationCriteria(min_chars=0)).passed)

    def test_invalid_criteria_and_output_rejected(self):
        with self.assertRaises(ValidationError):
            EvaluationCriteria(any_of=((),))
        with self.assertRaises(ValidationError):
            EvaluationCriteria(min_chars=True)
        with self.assertRaises(ValidationError):
            self.evaluator.evaluate("bad\x7f", EvaluationCriteria())

    def test_long_evaluation_labels_are_bounded(self):
        long_term = "x" * 4096
        criteria = EvaluationCriteria(
            required_terms=(long_term,),
            any_of=((long_term,) * 100,),
        )
        result = self.evaluator.evaluate("", criteria)
        self.assertFalse(result.passed)
        self.assertTrue(all(len(item) <= 4096 for item in result.missing))


class TestReasoningConfig(unittest.TestCase):
    def test_defaults_and_environment_overrides(self):
        defaults = ReasoningConfig()
        self.assertEqual(defaults.max_task_attempts, 1)
        self.assertEqual(defaults.max_plan_revisions, 2)
        with patch.dict(os.environ, {
            "TEST_REASONING_MAX_PLAN_REVISIONS": "1",
            "TEST_REASONING_MAX_TASK_ATTEMPTS": "2",
            "TEST_REASONING_TASK_TIMEOUT": "2.5",
            "TEST_REASONING_UNKNOWN": "ignored",
        }, clear=False):
            config = ReasoningConfig.from_env("TEST_REASONING_")
        self.assertEqual(config.max_plan_revisions, 1)
        self.assertEqual(config.max_task_attempts, 2)
        self.assertEqual(config.task_timeout, 2.5)

    def test_invalid_limits_fail_closed(self):
        for kwargs in (
            {"max_tasks_per_plan": 0},
            {"max_parallel_tasks": 33},
            {"max_plan_revisions": -1},
            {"max_evaluation_rounds": 11},
            {"max_task_attempts": 6},
            {"task_timeout": float("inf")},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ConfigurationError):
                ReasoningConfig(**kwargs)
        with patch.dict(os.environ, {"TEST_REASONING_MAX_GOALS": "many"}, clear=False):
            with self.assertRaises(ConfigurationError):
                ReasoningConfig.from_env("TEST_REASONING_")


if __name__ == "__main__":
    unittest.main()
