"""Tool registry, schema validation and execution contract tests."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from agent_core.errors import ConflictError, NotFoundError, ValidationError
from agent_core.tools.base import ToolContext, ToolError, ToolResult, ToolSpec
from agent_core.tools.builtin import (
    EchoTool,
    MockPublishReportTool,
    TextSummarizeTool,
    make_default_registry,
)
from agent_core.tools.registry import ToolRegistry
from agent_core.tools.validation import validate_arguments


def _ctx() -> ToolContext:
    return ToolContext(task_id="tsk_x", agent_id="agt_x", session_id="ses_x")


class TestToolRegistry:
    def test_builtin_tools_registered(self) -> None:
        registry = make_default_registry()
        names = {s.name for s in registry.list_specs()}
        assert names == {
            "echo",
            "time.now",
            "math.evaluate",
            "text.summarize",
            "mock.publish_report",
        }

    def test_duplicate_registration_rejected(self) -> None:
        registry = ToolRegistry()
        registry.register(EchoTool())
        with pytest.raises(ConflictError):
            registry.register(EchoTool())

    def test_unknown_tool_lookup_raises(self) -> None:
        registry = ToolRegistry()
        with pytest.raises(NotFoundError):
            registry.get("missing")

    def test_sensitive_flag_declared(self) -> None:
        registry = make_default_registry()
        assert registry.spec("echo").sensitive is False
        assert registry.spec("mock.publish_report").sensitive is True

    def test_tool_listing_is_sorted_by_name(self) -> None:
        names = [s.name for s in make_default_registry().list_specs()]
        assert names == sorted(names)


class TestSchemaValidation:
    def test_missing_required_rejected(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            validate_arguments(EchoTool.spec.input_schema, {})
        assert exc_info.value.details["reason"] == "required"

    def test_unknown_property_rejected(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            validate_arguments(EchoTool.spec.input_schema, {"message": "hi", "extra": 1})
        assert exc_info.value.details["reason"] == "additionalProperties"

    def test_wrong_type_rejected(self) -> None:
        with pytest.raises(ValidationError):
            validate_arguments(EchoTool.spec.input_schema, {"message": 42})

    def test_string_bounds_enforced(self) -> None:
        schema = EchoTool.spec.input_schema
        with pytest.raises(ValidationError):
            validate_arguments(schema, {"message": ""})
        with pytest.raises(ValidationError):
            validate_arguments(schema, {"message": "x" * 2001})

    def test_enum_enforced(self) -> None:
        schema = MockPublishReportTool.spec.input_schema
        with pytest.raises(ValidationError):
            validate_arguments(schema, {"title": "t", "body": "b", "channel": "real-world"})

    def test_numeric_bounds_enforced(self) -> None:
        schema = TextSummarizeTool.spec.input_schema
        with pytest.raises(ValidationError):
            validate_arguments(schema, {"text": "hi", "max_words": 0})
        with pytest.raises(ValidationError):
            validate_arguments(schema, {"text": "hi", "max_words": 101})

    def test_boolean_is_not_an_integer(self) -> None:
        schema = TextSummarizeTool.spec.input_schema
        with pytest.raises(ValidationError):
            validate_arguments(schema, {"text": "hi", "max_words": True})

    def test_nested_object_validated(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "nested": {
                    "type": "object",
                    "properties": {"a": {"type": "integer", "minimum": 1}},
                    "required": ["a"],
                    "additionalProperties": False,
                }
            },
            "required": ["nested"],
        }
        validate_arguments(schema, {"nested": {"a": 1}})
        with pytest.raises(ValidationError):
            validate_arguments(schema, {"nested": {"a": 0}})
        with pytest.raises(ValidationError):
            validate_arguments(schema, {"nested": {"a": 1, "b": 2}})


class TestToolExecution:
    def test_echo_executes(self) -> None:
        registry = make_default_registry()
        result, duration = registry.execute("echo", {"message": "hello"}, _ctx())
        assert result.ok is True
        assert result.output == {"message": "hello"}
        assert duration >= 0

    def test_math_evaluate(self) -> None:
        registry = make_default_registry()
        result, _ = registry.execute("math.evaluate", {"expression": "6 * 7"}, _ctx())
        assert result.ok and result.output == {"result": 42}

    def test_math_rejects_code_execution_attempt(self) -> None:
        registry = make_default_registry()
        result, _ = registry.execute(
            "math.evaluate", {"expression": "__import__('os').system('id')"}, _ctx()
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error["code"] == "unsupported_expression"

    def test_math_rejects_large_exponent(self) -> None:
        registry = make_default_registry()
        result, _ = registry.execute("math.evaluate", {"expression": "9 ** 99999"}, _ctx())
        assert result.ok is False
        assert result.error is not None
        assert result.error["code"] == "expression_too_large"

    def test_math_division_by_zero_is_structured_failure(self) -> None:
        registry = make_default_registry()
        result, _ = registry.execute("math.evaluate", {"expression": "1 / 0"}, _ctx())
        assert result.ok is False
        assert result.error is not None
        assert result.error["code"] == "division_by_zero"

    def test_invalid_arguments_return_failure_not_exception(self) -> None:
        registry = make_default_registry()
        result, _ = registry.execute("echo", {}, _ctx())
        assert result.ok is False
        assert result.error is not None
        assert result.error["code"] == "invalid_arguments"

    def test_tool_raising_unexpected_exception_is_contained(self) -> None:
        class ExplodingTool:
            spec = ToolSpec(
                name="explode",
                description="always raises",
                input_schema={"type": "object", "properties": {}},
            )

            def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
                raise RuntimeError("secret internal detail")

        registry = ToolRegistry()
        registry.register(ExplodingTool())
        result, _ = registry.execute("explode", {}, _ctx())
        assert result.ok is False
        assert result.error is not None
        assert result.error["code"] == "internal_tool_error"
        # The internal exception message must not leak to the caller.
        assert "secret internal detail" not in str(result.error)

    def test_tool_error_becomes_structured_failure(self) -> None:
        class FailingTool:
            spec = ToolSpec(
                name="failing",
                description="raises ToolError",
                input_schema={"type": "object", "properties": {}},
            )

            def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
                raise ToolError("quota_exceeded", "limit reached", limit=5)

        registry = ToolRegistry()
        registry.register(FailingTool())
        result, _ = registry.execute("failing", {}, _ctx())
        assert result.ok is False
        assert result.error == {
            "code": "quota_exceeded",
            "message": "limit reached",
            "details": {"limit": 5},
        }

    def test_time_now_returns_utc(self) -> None:
        result, _ = make_default_registry().execute("time.now", {}, _ctx())
        assert result.ok and result.output is not None
        assert result.output["utc"].endswith("Z")
