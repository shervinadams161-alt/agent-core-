"""Scopes D and I: tool authorization, validation, redaction, boundaries."""
import threading
import unittest

from agent_core.errors import AuthorizationError, NotFoundError, ValidationError
from agent_core.security import SecretRedactor, keys_match, validate_identifier, validate_input
from agent_core.tools import Tool, ToolRegistry


class TestInputSecurity(unittest.TestCase):
    def test_valid_input_and_identifier(self):
        self.assertEqual(validate_input("line one\nline two\t"), "line one\nline two\t")
        self.assertEqual(validate_identifier("task_42"), "task_42")

    def test_invalid_input_types_length_and_control_chars(self):
        for value in (None, 42, b"bytes", "nul\x00here", "delete\x7f", "c1\x85"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                validate_input(value)
        with self.assertRaises(ValidationError):
            validate_input("too long", max_len=3)
        for value in ("", "has space", "tab\there"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                validate_identifier(value)

    def test_secret_redaction_and_sensitive_mapping_keys(self):
        examples = [
            "api_key=literal-secret-value",
            "Authorization: Bearer abcdef123456",
            "sk-test_123456789abcdef",
            "ghp_abcdefghijklmnopqrstuvwxyz",
            "xoxb-1234567890123456",
        ]
        for value in examples:
            with self.subTest(value=value):
                redacted = SecretRedactor.redact(value)
                self.assertIn("[REDACTED]", redacted)
                self.assertNotEqual(redacted, value)
        mapped = SecretRedactor.redact_mapping({
            "api_key": "unlabeled-secret",
            "nested": {"password": "plain-secret", "message": "token=abc123"},
            "items": ["Bearer abc123"],
        })
        self.assertEqual(mapped["api_key"], "[REDACTED]")
        self.assertEqual(mapped["nested"]["password"], "[REDACTED]")
        self.assertNotIn("abc123", str(mapped))

    def test_constant_time_key_comparison_contract(self):
        self.assertTrue(keys_match("same", "same"))
        self.assertFalse(keys_match("different", "same"))
        self.assertFalse(keys_match(None, "same"))
        self.assertFalse(keys_match("x" * 4097, "expected"))


class TestToolGovernance(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.registry = ToolRegistry(strict=True, max_audit_entries=5)
        self.registry.register(Tool(
            name="lookup",
            handler=lambda args: self.calls.append(args) or f"value:{args['key']}",
            arg_schema={"key": (str, True), "limit": (int, False)},
        ))

    def test_grant_required_and_revoke_applied(self):
        with self.assertRaises(AuthorizationError):
            self.registry.execute("lookup", {"key": "x"}, caller="worker")
        self.assertEqual(self.calls, [])
        self.registry.grant("worker", "lookup")
        self.assertEqual(self.registry.execute("lookup", {"key": "x"}, caller="worker"), "value:x")
        self.registry.revoke("worker", "lookup")
        with self.assertRaises(AuthorizationError):
            self.registry.execute("lookup", {"key": "y"}, caller="worker")
        self.assertEqual(len(self.calls), 1)

    def test_invalid_arguments_rejected_before_handler(self):
        self.registry.grant("worker", "lookup")
        cases = [
            {},
            {"key": 5},
            {"key": "ok", "extra": "ignored"},
            {"key": "ok", "limit": True},
        ]
        for args in cases:
            with self.subTest(args=args), self.assertRaises(ValidationError):
                self.registry.execute("lookup", args, caller="worker")
        with self.assertRaises(ValidationError):
            self.registry.execute("lookup", [], caller="worker")
        self.assertEqual(self.calls, [])

    def test_unknown_tool_and_duplicate_registration(self):
        with self.assertRaises(NotFoundError):
            self.registry.grant("worker", "missing")
        with self.assertRaises(NotFoundError):
            self.registry.execute("missing", {}, caller="worker")
        with self.assertRaises(ValidationError):
            self.registry.register(Tool("lookup", lambda args: "duplicate"))

    def test_schema_validation_at_registration(self):
        malformed = [
            Tool("bad-schema", lambda args: "", arg_schema={"x": int}),
            Tool("bad-schema", lambda args: "", arg_schema={"x": ("int", True)}),
            Tool("bad-schema", lambda args: "", arg_schema={"x": (int, "yes")}),
        ]
        for tool in malformed:
            with self.subTest(tool=tool), self.assertRaises(ValidationError):
                self.registry.register(tool)

    def test_registered_schema_is_immutable_and_arguments_are_snapshotted(self):
        tool = Tool("snapshot", lambda args: str(args["payload"]), arg_schema={"payload": (dict, True)})
        self.registry.register(tool)
        self.registry.grant("worker", "snapshot")
        tool.arg_schema.clear()  # must not weaken the registry's copied schema
        result = self.registry.execute("snapshot", {"payload": {"key": [1, "safe"]}}, caller="worker")
        self.assertEqual(result, "{'key': [1, 'safe']}")
        with self.assertRaises(ValidationError):
            self.registry.execute("snapshot", {"payload": {"key": object()}}, caller="worker")

    def test_audit_is_bounded_and_never_contains_arguments(self):
        self.registry.grant("worker", "lookup")
        for index in range(10):
            try:
                self.registry.execute("lookup", {"key": f"api_key=secret{index}"}, caller="worker")
            except ValidationError:
                pass
        log = self.registry.audit_log()
        self.assertEqual(len(log), 5)
        self.assertTrue(all("secret" not in entry.reason for entry in log))
        self.assertTrue(all("api_key=" not in entry.reason for entry in log))

    def test_concurrent_permission_churn_and_execution(self):
        self.registry.grant("racer", "lookup")
        failures = []

        def execute_many():
            for _ in range(100):
                try:
                    self.registry.execute("lookup", {"key": "safe"}, caller="racer")
                except AuthorizationError:
                    pass  # revoke may linearize before this check
                except BaseException as exc:
                    failures.append(exc)

        def toggle():
            for _ in range(100):
                self.registry.revoke("racer", "lookup")
                self.registry.grant("racer", "lookup")

        threads = [threading.Thread(target=execute_many), threading.Thread(target=toggle)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
