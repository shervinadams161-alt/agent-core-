"""Scopes B, C and H: lifecycle, isolation, memory recovery, providers."""
import threading
import unittest

from agent_core.agent import Agent, AgentState
from agent_core.config import AgentConfig
from agent_core.errors import ProviderError, StateError, TimeoutError, ValidationError
from agent_core.memory import MemoryManager
from agent_core.providers import FakeTransport, MockProvider


class TestAgentLifecycle(unittest.TestCase):
    def setUp(self):
        self.provider = MockProvider(FakeTransport(["answer", "next"]))
        self.memory = MemoryManager(max_entries=20)
        self.agent = Agent("agent-1", self.provider, self.memory, system_prompt="system")

    def test_lifecycle_and_run(self):
        self.assertEqual(self.agent.state, AgentState.CREATED)
        with self.assertRaises(StateError):
            self.agent.run("before start")
        self.agent.start()
        self.assertEqual(self.agent.run("question"), "answer")
        self.assertEqual(self.memory.recall("agent-1", "turn-1"), "answer")
        self.agent.pause()
        with self.assertRaises(StateError):
            self.agent.run("paused")
        self.agent.resume()
        self.assertEqual(self.agent.run("second"), "next")
        self.assertEqual(self.memory.recall("agent-1", "turn-2"), "next")
        self.agent.stop()
        with self.assertRaises(StateError):
            self.agent.run("stopped")

    def test_invalid_transitions_raise_state_error(self):
        with self.assertRaises(StateError):
            self.agent.pause()
        with self.assertRaises(StateError):
            self.agent.transition("running")
        self.agent.stop()
        with self.assertRaises(StateError):
            self.agent.start()

    def test_invalid_inputs_and_timeout(self):
        self.agent.start()
        for prompt in ("", " \n ", "bad\x7fcontrol"):
            with self.subTest(prompt=repr(prompt)), self.assertRaises(ValidationError):
                self.agent.run(prompt)
        with self.assertRaises(ValidationError):
            self.agent.run("valid", timeout=float("nan"))
        with self.assertRaises(ValidationError):
            Agent("bad id", self.provider)

    def test_provider_error_is_sanitized_and_not_recorded_as_turn(self):
        class BrokenProvider:
            def complete(self, prompt, *, timeout=30.0):
                raise ProviderError("api_key=provider-secret")

        agent = Agent("broken", BrokenProvider())
        agent.start()
        with self.assertRaises(ProviderError) as caught:
            agent.run("test")
        self.assertNotIn("provider-secret", str(caught.exception))
        self.assertEqual(agent.history, [])
        self.assertEqual(agent.memory.count(), 0)

    def test_agent_config_bounds_default_memory(self):
        agent = Agent(
            "bounded",
            MockProvider(),
            config=AgentConfig(max_memory_entries=2, max_agent_history=2, max_agent_history_chars=12),
        )
        agent.start()
        for prompt in ("first", "second", "third"):
            agent.run(prompt)
        self.assertEqual(agent.memory.count(), 2)
        self.assertEqual(agent.history, ["second", "third"])

    def test_concurrent_runs_have_distinct_memory_turns(self):
        provider = MockProvider()
        agent = Agent("parallel", provider, MemoryManager(max_entries=200))
        agent.start()
        barrier = threading.Barrier(21)
        errors = []

        def run(index):
            try:
                barrier.wait(timeout=2)
                agent.run(f"prompt-{index}")
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(i,)) for i in range(20)]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=2)
        for thread in threads:
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(agent.history), 20)
        turns = agent.memory.recall_all("parallel")
        self.assertEqual(len(turns), 20)
        self.assertEqual(set(turns), {f"turn-{i}" for i in range(1, 21)})


class TestMemoryManager(unittest.TestCase):
    def test_namespace_isolation_and_capacity(self):
        memory = MemoryManager(max_entries=2)
        memory.store("agent-a", "shared", "a")
        memory.store("agent-b", "shared", "b")
        self.assertEqual(memory.recall("agent-a", "shared"), "a")
        self.assertEqual(memory.recall("agent-b", "shared"), "b")
        memory.store("agent-c", "extra", "c")
        self.assertEqual(memory.count(), 2)
        self.assertIsNone(memory.recall("agent-a", "shared"))
        self.assertEqual(memory.recall("agent-b", "shared"), "b")

    def test_global_lru_updates_on_read_across_agents(self):
        memory = MemoryManager(max_entries=2)
        memory.store("a", "a1", "A")
        memory.store("b", "b1", "B")
        memory.recall("a", "a1")  # refresh global recency
        memory.store("b", "b2", "B2")
        self.assertEqual(memory.recall("a", "a1"), "A")
        self.assertIsNone(memory.recall("b", "b1"))
        self.assertEqual(memory.recall("b", "b2"), "B2")

    def test_delete_clear_and_counts(self):
        memory = MemoryManager()
        memory.store("agent", "a", "1")
        memory.store("agent", "b", "2")
        self.assertEqual(memory.count("agent"), 2)
        self.assertTrue(memory.delete("agent", "a"))
        self.assertFalse(memory.delete("agent", "missing"))
        self.assertEqual(memory.clear("agent"), 1)
        self.assertEqual(memory.count(), 0)

    def test_restore_snapshot_preserves_lru_and_is_atomic_on_invalid_data(self):
        memory = MemoryManager(max_entries=3)
        memory.store("a", "a", "A")
        memory.store("b", "b", "B")
        memory.store("c", "c", "C")
        memory.recall("a", "a")
        snapshot = memory.snapshot()

        recovered = MemoryManager(max_entries=3)
        recovered.restore(snapshot)
        self.assertEqual(recovered.snapshot(), snapshot)
        with self.assertRaises(ValidationError):
            recovered.restore({"version": 1, "entries": [{"agent_id": "x", "key": "k", "value": 3}]})
        self.assertEqual(recovered.snapshot(), snapshot)

    def test_restore_capacity_retains_most_recent_and_legacy_format(self):
        memory = MemoryManager(max_entries=2)
        memory.restore({
            "version": 1,
            "entries": [
                {"agent_id": "a", "key": "one", "value": "1"},
                {"agent_id": "b", "key": "two", "value": "2"},
                {"agent_id": "a", "key": "three", "value": "3"},
            ],
        })
        self.assertEqual(memory.count(), 2)
        self.assertIsNone(memory.recall("a", "one"))
        self.assertEqual(memory.recall("b", "two"), "2")
        legacy = MemoryManager()
        legacy.restore({"a": {"k": "v"}})
        self.assertEqual(legacy.recall("a", "k"), "v")

    def test_invalid_inputs(self):
        memory = MemoryManager()
        for values in (("", "k", "v"), ("a", "", "v"), ("a", "k", "bad\x7f")):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                memory.store(*values)
        with self.assertRaises(ValidationError):
            memory.restore({"version": 1, "entries": [
                {"agent_id": "a", "key": "k", "value": "v"},
                {"agent_id": "a", "key": "k", "value": "duplicate"},
            ]})

    def test_concurrent_writes_are_not_lost(self):
        memory = MemoryManager(max_entries=2000)
        threads = []
        for agent in range(8):
            thread = threading.Thread(
                target=lambda a=agent: [memory.store(f"a{a}", f"k{i}", str(i)) for i in range(100)]
            )
            threads.append(thread)
            thread.start()
        for thread in threads:
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(memory.count(), 800)


class TestMockProvider(unittest.TestCase):
    def test_scripted_success_and_echo(self):
        transport = FakeTransport(["fixed"])
        provider = MockProvider(transport)
        self.assertEqual(provider.complete("hello").text, "fixed")
        self.assertEqual(provider.complete("again").text, "echo:again")
        self.assertEqual(transport.calls, ["hello", "again"])

    def test_scripted_provider_error_is_sanitized(self):
        provider = MockProvider(FakeTransport([RuntimeError("api_key=credential123")]))
        with self.assertRaises(ProviderError) as caught:
            provider.complete("x")
        self.assertNotIn("credential123", str(caught.exception))

    def test_scripted_timeout(self):
        provider = MockProvider(FakeTransport([("sleep", 0.2, "late")]))
        with self.assertRaises(TimeoutError):
            provider.complete("x", timeout=0.05)


if __name__ == "__main__":
    unittest.main()
