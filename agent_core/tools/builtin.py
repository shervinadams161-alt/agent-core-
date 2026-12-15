"""Built-in safe tools shipped with Phase 1.

Every tool here is deterministic, side-effect free and safe to run without an
external service:

* ``echo`` — returns its message; the vertical-slice default.
* ``time.now`` — returns the current UTC time.
* ``math.evaluate`` — evaluates a restricted arithmetic expression (no eval).
* ``text.summarize`` — deterministic word/character statistics.
* ``mock.publish_report`` — **sensitive**, risk ``high``: simulated external
  side effect that always requires operator approval (demonstrates the
  approval gate).
"""

from __future__ import annotations

import ast
import operator
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from .base import RiskLevel, ToolContext, ToolError, ToolResult, ToolSpec
from .registry import ToolRegistry


class EchoTool:
    spec = ToolSpec(
        name="echo",
        description="Return the given message unchanged.",
        input_schema={
            "type": "object",
            "properties": {
                "message": {"type": "string", "minLength": 1, "maxLength": 2000},
            },
            "required": ["message"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"],
            "additionalProperties": False,
        },
        tags=("mock", "safe"),
    )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        return ToolResult.success({"message": str(arguments["message"])})


class TimeNowTool:
    spec = ToolSpec(
        name="time.now",
        description="Return the current UTC time in ISO-8601 format.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        output_schema={
            "type": "object",
            "properties": {"utc": {"type": "string"}},
            "required": ["utc"],
            "additionalProperties": False,
        },
        tags=("mock", "safe"),
    )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        return ToolResult.success({"utc": datetime.now(UTC).isoformat().replace("+00:00", "Z")})


_BIN_OPS: dict[type[ast.operator], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type[ast.unaryop], Any] = {ast.UAdd: operator.pos, ast.USub: operator.neg}

_MAX_EXPRESSION_LENGTH = 256
_MAX_EXPONENT = 12
_MAX_ABS_RESULT = 1e18


def _safe_eval(node: ast.AST) -> float | int:
    if isinstance(node, ast.Expression):
        return _safe_eval(node.body)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, int | float):
            raise ToolError("unsupported_expression", "only numeric literals are allowed")
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        left = _safe_eval(node.left)
        right = _safe_eval(node.right)
        if isinstance(node.op, ast.Pow) and (
            abs(right) > _MAX_EXPONENT or abs(left) > _MAX_ABS_RESULT
        ):
            raise ToolError("expression_too_large", "exponent or base too large")
        if isinstance(node.op, ast.Div | ast.FloorDiv | ast.Mod) and right == 0:
            raise ToolError("division_by_zero", "division by zero is not allowed")
        result = _BIN_OPS[type(node.op)](left, right)
        if abs(result) > _MAX_ABS_RESULT:
            raise ToolError("result_too_large", "result exceeds the allowed magnitude")
        return result
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_safe_eval(node.operand))
    raise ToolError(
        "unsupported_expression",
        "expression contains an unsupported construct",
        node=type(node).__name__,
    )


class MathEvaluateTool:
    spec = ToolSpec(
        name="math.evaluate",
        description=(
            "Evaluate a basic arithmetic expression (+, -, *, /, //, %, **) "
            "using a safe AST evaluator."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "expression": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": _MAX_EXPRESSION_LENGTH,
                },
            },
            "required": ["expression"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {"result": {"type": "number"}},
            "required": ["result"],
            "additionalProperties": False,
        },
        tags=("mock", "safe"),
    )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        expression = str(arguments["expression"])
        try:
            tree = ast.parse(expression, mode="eval")
        except SyntaxError as exc:
            raise ToolError("invalid_expression", "expression is not valid arithmetic") from exc
        value = _safe_eval(tree)
        return ToolResult.success({"result": value})


class TextSummarizeTool:
    spec = ToolSpec(
        name="text.summarize",
        description="Return deterministic statistics (word count, character count) for a text.",
        input_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string", "minLength": 1, "maxLength": 10000},
                "max_words": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                "words": {"type": "integer"},
                "characters": {"type": "integer"},
                "preview": {"type": "string"},
            },
            "required": ["words", "characters", "preview"],
            "additionalProperties": False,
        },
        tags=("mock", "safe"),
    )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        text = str(arguments["text"])
        max_words = int(arguments.get("max_words", 20))
        words = re.findall(r"\S+", text)
        return ToolResult.success(
            {
                "words": len(words),
                "characters": len(text),
                "preview": " ".join(words[:max_words]),
            }
        )


class MockPublishReportTool:
    """Sensitive mock tool: simulates an external side effect (no real I/O)."""

    spec = ToolSpec(
        name="mock.publish_report",
        description=(
            "Simulate publishing a report to an external channel. Requires operator approval."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 200},
                "body": {"type": "string", "minLength": 1, "maxLength": 5000},
                "channel": {
                    "type": "string",
                    "enum": ["mock-email", "mock-slack", "mock-webhook"],
                },
            },
            "required": ["title", "body"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                "published": {"type": "boolean"},
                "channel": {"type": "string"},
                "title": {"type": "string"},
                "body_length": {"type": "integer"},
                "simulated": {"type": "boolean"},
                "task_id": {"type": "string"},
            },
            "required": ["published", "channel", "title"],
            "additionalProperties": False,
        },
        sensitive=True,
        risk=RiskLevel.HIGH,
        tags=("mock", "sensitive"),
    )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        channel = str(arguments.get("channel", "mock-email"))
        return ToolResult.success(
            {
                "published": True,
                "channel": channel,
                "title": str(arguments["title"]),
                "body_length": len(str(arguments["body"])),
                "simulated": True,
                "task_id": context.task_id,
            }
        )


def register_builtin_tools(registry: ToolRegistry) -> ToolRegistry:
    for tool in (
        EchoTool(),
        TimeNowTool(),
        MathEvaluateTool(),
        TextSummarizeTool(),
        MockPublishReportTool(),
    ):
        registry.register(tool)
    return registry


def make_default_registry() -> ToolRegistry:
    return register_builtin_tools(ToolRegistry())
