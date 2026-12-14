"""Scope E: multi-agent routing, delegation, capacity, concurrency."""
import threading
import unittest

from agent_core.agent import Agent
from agent_core.config import AgentConfig
from agent_core.errors import NotFoundError, ValidationError
from agent_core.memory import MemoryManager
from agent_core.multi_agent import MultiAgentSystem
from agent_core.orchestration import Orchestrator, TaskStatus
from agent_core.providers import MockProvider


class TestMultiAgentSystem(unittest.TestCase):
    def setUp(self):
        self.orch = Orchestrator(AgentConfig(max_workers=4, default_timeout=2))
        self.system = MultiAgentSystem(self.orch)
        self.memory = MemoryManager()
        self.a = Agent("a", MockProvider(), self.memory)
        self.b = Agent("b", MockProvider(), self.memory)
        self.c = Agent("c", MockProvider(), self.memory)
        for agent in (self.a, self.b, self.c):
            self.system.register(agent)

    def tearDown(self):
        self.orch.shutdown()

    def test_registry_and_message_isolation(self):
        self.assertEqual(self.system.list_agents(), ["a", "b", "c"])
        message = self.system.send("a", "b", "private to b")
        self.assertEqual((message.sender, message.recipient), ("a", "b"))
        self.assertEqual([m.content for m in self.system.read_inbox("b")], ["private to b"])
        self.assertEqual(self.system.read_inbox("c"), [])
        with self.assertRaises(NotFoundError):
            self.system.send("unknown", "b", "no")
        with self.assertRaises(NotFoundError):
            self.system.read_inbox("unknown")

    def test_broadcast_is_atomic_when_an_inbox_is_full(self):
        system = MultiAgentSystem(self.orch, max_inbox_messages=1)
        for agent in (self.a, self.b, self.c):
            system.register(agent)
        system.send("a", "b", "occupy")
        with self.assertRaises(ValidationError):
            system.broadcast("a", "broadcast")
        self.assertEqual(len(system.read_inbox("b")), 1)
        self.assertEqual(system.read_inbox("c"), [])
        system.clear_inbox("b")
        sent = system.broadcast("a", "broadcast")
        self.assertEqual({m.recipient for m in sent}, {"b", "c"})
        self.assertEqual(system.clear_inbox("b"), 1)
        self.assertEqual(system.clear_inbox("c"), 1)

    def test_message_validation_and_capacity(self):
        system = MultiAgentSystem(self.orch, max_inbox_messages=1, max_total_messages=1)
        system.register(self.a)
        system.register(self.b)
        for args in (("a", "b", ""), ("a", "b", "bad\x00"), ("a", "bad id", "x")):
            with self.subTest(args=args), self.assertRaises(ValidationError):
                system.send(*args)
        system.send("a", "b", "one")
        with self.assertRaises(ValidationError):
            system.send("a", "b", "two")
        system.clear_inbox("b")
        system.send("a", "b", "three")

    def test_delegate_success_and_unstarted_agent_failure(self):
        task = self.system.delegate("a", "hello")
        failed = self.orch.wait(task.id)
        self.assertEqual(failed.status, TaskStatus.FAILED)
        self.assertIn("not running", failed.error)
        self.a.start()
        task2 = self.system.delegate("a", "hello")
        success = self.orch.wait(task2.id)
        self.assertEqual(success.status, TaskStatus.SUCCEEDED)
        self.assertEqual(success.result, "echo:hello")
        self.assertEqual(self.memory.recall("a", "turn-1"), "echo:hello")
        self.assertIsNone(self.memory.recall("b", "turn-1"))

    def test_concurrent_message_delivery(self):
        receiver = Agent("receiver", MockProvider())
        self.system.register(receiver)
        errors = []

        def send_from(agent_id):
            try:
                for index in range(50):
                    self.system.send(agent_id, "receiver", f"{agent_id}-{index}")
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=send_from, args=(agent_id,)) for agent_id in ("a", "b", "c")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(3)
            self.assertFalse(thread.is_alive())
        inbox = self.system.read_inbox("receiver")
        self.assertEqual(errors, [])
        self.assertEqual(len(inbox), 150)
        self.assertEqual(len({message.content for message in inbox}), 150)


if __name__ == "__main__":
    unittest.main()
