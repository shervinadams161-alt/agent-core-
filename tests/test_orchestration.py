"""Scopes A and J: scheduling, failure, timeout, cancellation and races."""
import builtins
import threading
import time
import unittest

from agent_core.config import AgentConfig
from agent_core.errors import NotFoundError, TimeoutError, ValidationError
from agent_core.orchestration import Orchestrator, TaskStatus
from agent_core.providers import FakeTransport, MockProvider


class TestOrchestration(unittest.TestCase):
    def setUp(self):
        self.orch = Orchestrator(AgentConfig(max_workers=4, default_timeout=2.0))

    def tearDown(self):
        self.orch.shutdown()

    def test_submit_and_succeed(self):
        task = self.orch.submit(lambda: "hello")
        done = self.orch.wait(task.id)
        self.assertEqual(done.status, TaskStatus.SUCCEEDED)
        self.assertEqual(done.result, "hello")
        self.assertEqual(done.attempts, 1)

    def test_submit_prompt_with_mock_provider(self):
        provider = MockProvider(FakeTransport(["world"]))
        task = self.orch.submit_prompt(provider, "hello")
        done = self.orch.wait(task.id)
        self.assertEqual(done.status, TaskStatus.SUCCEEDED)
        self.assertEqual(done.result, "world")

    def test_failure_isolation(self):
        bad = self.orch.submit(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        good = self.orch.submit(lambda: "fine")
        bad_done = self.orch.wait(bad.id)
        good_done = self.orch.wait(good.id)
        self.assertEqual(bad_done.status, TaskStatus.FAILED)
        self.assertIn("boom", bad_done.error)
        self.assertEqual(good_done.status, TaskStatus.SUCCEEDED)

    def test_error_text_is_secret_redacted(self):
        task = self.orch.submit(lambda: (_ for _ in ()).throw(RuntimeError("api_key=topsecret123")))
        done = self.orch.wait(task.id)
        self.assertEqual(done.status, TaskStatus.FAILED)
        self.assertNotIn("topsecret123", done.error)
        self.assertIn("[REDACTED]", done.error)

    def test_retry_then_succeed(self):
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise RuntimeError("flaky")
            return "recovered"

        task = self.orch.submit(flaky, max_retries=3)
        done = self.orch.wait(task.id)
        self.assertEqual(done.status, TaskStatus.SUCCEEDED)
        self.assertEqual(done.result, "recovered")
        self.assertEqual(done.attempts, 3)

    def test_retry_exhausted(self):
        task = self.orch.submit(lambda: (_ for _ in ()).throw(RuntimeError("always")), max_retries=2)
        done = self.orch.wait(task.id)
        self.assertEqual(done.status, TaskStatus.FAILED)
        self.assertEqual(done.attempts, 3)

    def test_timeout_is_timed_out_not_failed(self):
        started = threading.Event()
        release = threading.Event()

        def slow():
            started.set()
            release.wait(2)
            return "late"

        task = self.orch.submit(slow, timeout=0.1)
        self.assertTrue(started.wait(1))
        done = self.orch.wait(task.id)
        self.assertEqual(done.status, TaskStatus.TIMED_OUT)
        self.assertIsNone(done.result)
        release.set()

    def test_timeout_from_fake_transport(self):
        provider = MockProvider(FakeTransport([("sleep", 0.2, "late")]))
        task = self.orch.submit_prompt(provider, "x", timeout=0.05)
        self.assertEqual(self.orch.wait(task.id).status, TaskStatus.TIMED_OUT)

    def test_callable_timeout_exception_is_not_confused_with_future_poll_timeout(self):
        task = self.orch.submit(lambda: (_ for _ in ()).throw(builtins.TimeoutError("provider timeout")))
        self.assertEqual(self.orch.wait(task.id).status, TaskStatus.TIMED_OUT)

    def test_detached_timed_out_calls_are_bounded(self):
        orch = Orchestrator(AgentConfig(max_workers=1, default_timeout=0.2))
        release = threading.Event()
        started = threading.Event()

        def never_finishes_until_released():
            started.set()
            release.wait(2)
            return "eventual"

        try:
            first = orch.submit(never_finishes_until_released, timeout=0.05)
            self.assertTrue(started.wait(1))
            self.assertEqual(orch.wait(first.id).status, TaskStatus.TIMED_OUT)
            second = orch.submit(never_finishes_until_released, timeout=0.05)
            self.assertEqual(orch.wait(second.id).status, TaskStatus.TIMED_OUT)
            live_call_threads = [
                thread for thread in threading.enumerate()
                if thread.name.startswith("agent-call-") and thread.is_alive()
            ]
            self.assertLessEqual(len(live_call_threads), 1)
        finally:
            release.set()
            orch.shutdown()

    def test_cancel_pending(self):
        gate = threading.Event()
        started = threading.Event()

        def blocker():
            started.set()
            gate.wait(2)
            return "done"

        blockers = [self.orch.submit(blocker) for _ in range(4)]
        self.assertTrue(started.wait(1))
        queued = self.orch.submit(lambda: "never")
        # All worker slots are occupied; this one remains pending.
        self.assertTrue(self.orch.cancel(queued.id))
        self.assertEqual(self.orch.wait(queued.id).status, TaskStatus.CANCELLED)
        gate.set()
        for blocker_task in blockers:
            self.assertEqual(self.orch.wait(blocker_task.id).status, TaskStatus.SUCCEEDED)

    def test_cancel_running_is_terminal_and_late_result_discarded(self):
        started = threading.Event()
        release = threading.Event()

        def blocking_call():
            started.set()
            release.wait(2)
            return "must not be published"

        task = self.orch.submit(blocking_call)
        self.assertTrue(started.wait(1))
        self.assertTrue(self.orch.cancel(task.id))
        done = self.orch.wait(task.id, timeout=0.2)
        self.assertEqual(done.status, TaskStatus.CANCELLED)
        self.assertIsNone(done.result)
        self.assertFalse(self.orch.cancel(task.id))
        release.set()
        time.sleep(0.05)
        self.assertEqual(task.status, TaskStatus.CANCELLED)
        self.assertIsNone(task.result)

    def test_cancel_terminal_returns_false(self):
        task = self.orch.submit(lambda: "x")
        self.orch.wait(task.id)
        self.assertFalse(self.orch.cancel(task.id))

    def test_duplicate_and_invalid_ids(self):
        self.orch.submit(lambda: "a", task_id="dup")
        with self.assertRaises(ValidationError):
            self.orch.submit(lambda: "b", task_id="dup")
        with self.assertRaises(ValidationError):
            self.orch.submit(lambda: "x", task_id="two words")
        with self.assertRaises(ValidationError):
            self.orch.submit(lambda: "x", task_id="")

    def test_invalid_inputs(self):
        for kwargs in ({"timeout": 0}, {"timeout": float("nan")}, {"timeout": float("inf")}, {"max_retries": -1}, {"max_retries": 1.5}, {"max_retries": 101}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValidationError):
                self.orch.submit(lambda: "x", **kwargs)
        with self.assertRaises(ValidationError):
            self.orch.submit("not-callable")
        with self.assertRaises(ValidationError):
            self.orch.submit_prompt(MockProvider(), " \n ")

    def test_non_string_and_overlong_results_fail(self):
        task = self.orch.submit(lambda: 123)
        self.assertEqual(self.orch.wait(task.id).status, TaskStatus.FAILED)
        self.assertIn("must return a string", task.error)
        overlong = self.orch.submit(lambda: "x" * 100_001)
        self.assertEqual(self.orch.wait(overlong.id).status, TaskStatus.FAILED)

    def test_failure_text_is_bounded(self):
        task = self.orch.submit(lambda: (_ for _ in ()).throw(RuntimeError("x" * 10_000)))
        self.orch.wait(task.id)
        self.assertLessEqual(len(task.error), 4096 + len("...[truncated]"))

    def test_bounded_queue(self):
        orch = Orchestrator(AgentConfig(max_workers=1, max_queue_size=2, default_timeout=2.0))
        gate = threading.Event()
        started = threading.Event()

        def blocker():
            started.set()
            gate.wait(2)
            return "x"

        try:
            running = orch.submit(blocker)
            self.assertTrue(started.wait(1))
            queued1 = orch.submit(blocker)
            queued2 = orch.submit(blocker)
            with self.assertRaises(ValidationError):
                orch.submit(blocker)
            # Cancelled pending entries still occupy bounded queue slots until dequeued.
            orch.cancel(queued1.id)
            with self.assertRaises(ValidationError):
                orch.submit(blocker)
            gate.set()
            for task in (running, queued1, queued2):
                orch.wait(task.id)
            later = orch.submit(lambda: "after drain")
            self.assertEqual(orch.wait(later.id).result, "after drain")
        finally:
            gate.set()
            orch.shutdown()

    def test_task_history_is_bounded_and_old_terminal_records_evicted(self):
        orch = Orchestrator(AgentConfig(max_workers=1, max_task_history=2))
        try:
            first = orch.submit(lambda: "1")
            orch.wait(first.id)
            second = orch.submit(lambda: "2")
            orch.wait(second.id)
            third = orch.submit(lambda: "3")
            orch.wait(third.id)
            self.assertEqual(len(orch.list_tasks()), 2)
            with self.assertRaises(NotFoundError):
                orch.get(first.id)
        finally:
            orch.shutdown()

    def test_shutdown_rejects_new_work(self):
        orch = Orchestrator()
        orch.shutdown()
        with self.assertRaises(ValidationError):
            orch.submit(lambda: "no")

    def test_concurrent_submission_and_wait(self):
        count = 80
        submitted = []
        lock = threading.Lock()

        def producer(offset):
            local = [self.orch.submit(lambda n=n: str(n)) for n in range(offset, offset + count // 4)]
            with lock:
                submitted.extend(local)

        producers = [threading.Thread(target=producer, args=(i * count // 4,)) for i in range(4)]
        for thread in producers:
            thread.start()
        for thread in producers:
            thread.join(2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(submitted), count)
        finished = self.orch.wait_all(timeout=5)
        self.assertEqual(len(finished), count)
        self.assertTrue(all(task.status == TaskStatus.SUCCEEDED for task in finished))
        self.assertEqual(len({task.id for task in finished}), count)

    def test_wait_timeout_is_bounded(self):
        gate = threading.Event()
        task = self.orch.submit(lambda: gate.wait(2) and "done")
        with self.assertRaises(TimeoutError):
            self.orch.wait(task.id, timeout=0.05)
        with self.assertRaises(TimeoutError):
            self.orch.wait_all(timeout=0.05)
        self.orch.cancel(task.id)
        gate.set()


if __name__ == "__main__":
    unittest.main()
