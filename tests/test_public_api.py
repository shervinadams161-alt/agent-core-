"""Package-level import contract."""
import unittest

import agent_core


class TestPublicAPI(unittest.TestCase):
    def test_core_types_are_exported(self):
        for name in (
            "Agent", "AgentConfig", "AgentAPI", "AgentState", "AuditEntry",
            "FileStore", "MemoryManager", "Message", "MultiAgentSystem",
            "MockProvider", "Provider", "ProviderResponse", "Tool", "ToolRegistry",
            "Orchestrator", "Task", "TaskStatus", "PersistenceError", "PlanningError", "StateError",
            "GoalManager", "PlanningEngine", "GoalRunner", "PlanExecutor", "ReasoningConfig",
            "SecretRedactor", "validate_input", "validate_timeout",
            "MemoryLayer", "MemoryRecord", "MemoryQuery", "FileMemoryStorage",
            "HybridMemoryRetriever", "MemoryConflictError", "RetentionPolicy",
        ):
            with self.subTest(name=name):
                self.assertTrue(hasattr(agent_core, name))
                self.assertIn(name, agent_core.__all__)
        self.assertEqual(agent_core.__version__, "0.1.0")


if __name__ == "__main__":
    unittest.main()
