"""Scopes F and K: API contract, auth, configuration and error handling."""
import os
import unittest
from unittest.mock import patch

from agent_core.api import AgentAPI
from agent_core.config import AgentConfig
from agent_core.errors import ConfigurationError, ValidationError
from agent_core.orchestration import Orchestrator, TaskStatus
from agent_core.tools import Tool, ToolRegistry


class TestAgentAPI(unittest.TestCase):
    def setUp(self):
        self.config = AgentConfig(require_api_key=True, api_key="key-very-secret")
        self.orch = Orchestrator(self.config)
        self.tools = ToolRegistry()
        self.tools.register(Tool("echo", lambda args: args.get("value", "ok")))
        self.tools.grant("api-key", "echo")
        self.api = AgentAPI(self.orch, self.tools, self.config)

    def tearDown(self):
        self.orch.shutdown()

    def test_auth_required_for_task_and_tools(self):
        self.assertEqual(self.api.health(), (200, {"status": "ok", "version": "0.1.0"}))
        self.assertEqual(self.api.submit_task("x")[0], 401)
        self.assertEqual(self.api.submit_task("x", api_key="wrong")[0], 401)
        self.assertEqual(self.api.execute_tool("echo", {"value": "x"})[0], 401)
        self.assertEqual(self.api.execute_tool("echo", {"value": "x"}, api_key="wrong")[0], 401)

    def test_authenticated_echo_task_lifecycle(self):
        status, body = self.api.submit_task("hello", api_key="key-very-secret")
        self.assertEqual(status, 202)
        task = self.orch.wait(body["task_id"])
        self.assertEqual(task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(task.result, "echo:hello")
        self.assertEqual(self.api.get_task(task.id, api_key="key-very-secret")[1]["result"], "echo:hello")
        self.assertEqual(self.api.cancel_task(task.id, api_key="key-very-secret")[1]["cancelled"], False)

    def test_authenticated_tool_uses_server_principal_not_client_caller(self):
        status, body = self.api.execute_tool("echo", {"value": "yes"}, api_key="key-very-secret")
        self.assertEqual((status, body["result"]), (200, "yes"))
        # Client-controlled identity is not a supported method argument.
        with self.assertRaises(TypeError):
            self.api.execute_tool("echo", {}, caller="admin", api_key="key-very-secret")

    def test_invalid_and_missing_task_responses(self):
        self.assertEqual(self.api.submit_task(" \n ", api_key="key-very-secret")[0], 400)
        self.assertEqual(self.api.get_task("missing", api_key="key-very-secret")[0], 404)
        self.assertEqual(self.api.get_task("bad id", api_key="key-very-secret")[0], 400)

    def test_tool_failure_does_not_leak_handler_details(self):
        registry = ToolRegistry(strict=True)
        registry.register(Tool("explode", lambda args: (_ for _ in ()).throw(RuntimeError("api_key=leaked-secret"))))
        registry.grant("api-key", "explode")
        api = AgentAPI(self.orch, registry, self.config)
        status, body = api.execute_tool("explode", {}, api_key="key-very-secret")
        self.assertEqual(status, 500)
        self.assertEqual(body, {"error": "tool execution failed"})
        self.assertNotIn("leaked-secret", str(body))

    def test_api_task_error_payload_redacted(self):
        status, body = self.api.submit_fn(
            lambda: (_ for _ in ()).throw(RuntimeError("api_key=plain-secret")),
            api_key="key-very-secret",
        )
        self.assertEqual(status, 202)
        task = self.orch.wait(body["task_id"])
        result_status, result_body = self.api.get_task(task.id, api_key="key-very-secret")
        self.assertEqual(result_status, 200)
        self.assertNotIn("plain-secret", str(result_body))
        self.assertIn("[REDACTED]", result_body["error"])


class TestConfiguration(unittest.TestCase):
    def test_safe_defaults_and_secret_hidden_from_repr(self):
        config = AgentConfig()
        self.assertEqual(config.max_workers, 4)
        self.assertTrue(config.strict_tool_permissions)
        self.assertFalse(config.require_api_key)
        configured = AgentConfig(require_api_key=True, api_key="sensitive-value")
        self.assertNotIn("sensitive-value", repr(configured))

    def test_invalid_configuration_values_fail_fast(self):
        cases = [
            {"max_workers": 0},
            {"max_workers": True},
            {"max_workers": 1.5},
            {"max_queue_size": 10_001},
            {"max_task_history": 0},
            {"max_agent_history": 0},
            {"max_agent_history_chars": 0},
            {"default_timeout": float("nan")},
            {"default_timeout": float("inf")},
            {"default_timeout": False},
            {"default_timeout": 10**1000},
            {"max_memory_entries": -1},
            {"require_api_key": True},
            {"strict_tool_permissions": 1},
            {"api_key": "x" * 4097},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(ConfigurationError):
                AgentConfig(**kwargs)

    def test_environment_parsing_whitelist_and_validation(self):
        with patch.dict(os.environ, {
            "TEST_AGENT_MAX_WORKERS": "2",
            "TEST_AGENT_REQUIRE_API_KEY": "true",
            "TEST_AGENT_API_KEY": "env-secret",
            "TEST_AGENT_UNKNOWN": "ignored",
        }, clear=False):
            config = AgentConfig.from_env("TEST_AGENT_")
        self.assertEqual(config.max_workers, 2)
        self.assertTrue(config.require_api_key)
        self.assertEqual(config.api_key, "env-secret")
        with patch.dict(os.environ, {"TEST_AGENT_MAX_WORKERS": "not-an-int"}, clear=False):
            with self.assertRaises(ConfigurationError):
                AgentConfig.from_env("TEST_AGENT_")
        with patch.dict(os.environ, {"TEST_AGENT_STRICT_TOOL_PERMISSIONS": "maybe"}, clear=False):
            with self.assertRaises(ConfigurationError):
                AgentConfig.from_env("TEST_AGENT_")

    def test_local_api_uses_anonymous_principal_when_auth_disabled(self):
        config = AgentConfig()
        registry = ToolRegistry(strict=True)
        registry.register(Tool("read", lambda args: "ok"))
        registry.grant("anonymous", "read")
        api = AgentAPI(config=config, tools=registry)
        self.assertEqual(api.execute_tool("read", {})[0], 200)
        api.orchestrator.shutdown()


if __name__ == "__main__":
    unittest.main()
