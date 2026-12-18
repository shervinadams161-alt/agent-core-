"""Output validation: a successful tool result must match its declared ``output_schema``.

A tool that returns the wrong shape is a contract violation, not a success:
the registry turns it into an ``invalid_output`` failure whose details name the
offending path and never echo the output itself.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import ValidationError
from agent_core.models import TaskStatus
from agent_core.tools.base import ToolContext, ToolError, ToolResult, ToolSpec
from agent_core.tools.builtin import make_default_registry
from agent_core.tools.memory import MemoryRecallTool, MemoryRememberTool
from agent_core.tools.registry import ToolRegistry
from agent_core.tools.validation import validate_arguments

_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "count": {"type": "integer", "minimum": 0},
        "label": {"type": ["string", "null"]},
        "items": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
    },
    "required": ["count"],
    "additionalProperties": False,
}


class ScriptedTool:
    """Returns whatever ``output`` says, or raises ``error``."""

    def __init__(
        self,
        name: str,
        output: Any,
        *,
        output_schema: dict[str, Any] | None = None,
        error: ToolError | None = None,
    ) -> None:
        self.calls = 0
        self._output = output
        self._error = error
        self.spec = ToolSpec(
            name=name,
            description="scripted output",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            output_schema=_OUTPUT_SCHEMA if output_schema is None else output_schema,
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return ToolResult.success(self._output)


def _ctx() -> ToolContext:
    return ToolContext(task_id="tsk_x", agent_id="agt_x", session_id="ses_x")


class TestUnionTypes:
    def test_value_matching_any_listed_type_is_accepted(self) -> None:
        validate_arguments({"type": ["string", "null"]}, "text")
        validate_arguments({"type": ["string", "null"]}, None)

    def test_value_matching_no_listed_type_is_rejected(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            validate_arguments({"type": ["string", "null"]}, 5)
        assert exc_info.value.details["path"] == "$"
        assert exc_info.value.details["expected"] == ["string", "null"]

    def test_union_inside_an_object_property(self) -> None:
        schema = {"type": "object", "properties": {"key": {"type": ["string", "null"]}}}
        validate_arguments(schema, {"key": None})
        with pytest.raises(ValidationError) as exc_info:
            validate_arguments(schema, {"key": 1})
        assert exc_info.value.details["path"] == "$.key"

    def test_booleans_are_not_integers_or_numbers(self) -> None:
        with pytest.raises(ValidationError):
            validate_arguments({"type": ["integer", "null"]}, True)


class TestRegistryOutputValidation:
    def test_conforming_output_passes_through(self) -> None:
        registry = ToolRegistry()
        registry.register(ScriptedTool("ok", {"count": 2, "label": None, "items": ["a"]}))
        result, _ = registry.execute("ok", {}, _ctx())
        assert result.ok is True
        assert result.output == {"count": 2, "label": None, "items": ["a"]}

    @pytest.mark.parametrize(
        ("output", "path"),
        [
            ({}, "$.count"),  # required property missing
            ({"count": "2"}, "$.count"),  # wrong type
            ({"count": -1}, "$.count"),  # below minimum
            ({"count": True}, "$.count"),  # bool is not an integer
            ({"count": 1, "label": 7}, "$.label"),  # wrong union member
            ({"count": 1, "items": ["a", "b", "c", "d"]}, "$.items"),  # maxItems
            ({"count": 1, "items": [1]}, "$.items[0]"),  # wrong item type
            ({"count": 1, "secret": "leak"}, "$.secret"),  # undeclared property
            (None, "$"),  # not an object at all
            ([], "$"),
            ("text", "$"),
        ],
    )
    def test_non_conforming_output_becomes_invalid_output(self, output: Any, path: str) -> None:
        registry = ToolRegistry()
        tool = ScriptedTool("bad", output)
        registry.register(tool)
        result, duration = registry.execute("bad", {}, _ctx())
        assert result.ok is False
        assert result.output is None
        assert result.error is not None
        assert result.error["code"] == "invalid_output"
        assert result.error["details"]["tool"] == "bad"
        assert result.error["details"]["path"] == path
        assert tool.calls == 1  # the tool did run; only its result is rejected
        assert duration >= 0

    def test_error_details_never_echo_the_output(self) -> None:
        registry = ToolRegistry()
        registry.register(ScriptedTool("bad", {"count": 1, "token": "super-secret-value"}))
        result, _ = registry.execute("bad", {}, _ctx())
        assert result.error is not None
        assert "super-secret-value" not in str(result.error)
        assert "token" in result.error["details"]["path"]  # the path is enough to debug

    def test_tools_without_an_output_schema_are_not_validated(self) -> None:
        registry = ToolRegistry()
        registry.register(ScriptedTool("free", {"anything": [1, 2, 3]}, output_schema={}))
        result, _ = registry.execute("free", {}, _ctx())
        assert result.ok is True
        assert result.output == {"anything": [1, 2, 3]}

    def test_failed_results_are_not_validated(self) -> None:
        registry = ToolRegistry()
        registry.register(
            ScriptedTool("failing", {"count": "not an integer"}, error=ToolError("boom", "failed"))
        )
        result, _ = registry.execute("failing", {}, _ctx())
        assert result.ok is False
        assert result.error is not None
        assert result.error["code"] == "boom"  # the tool's own failure survives

    def test_invalid_arguments_are_reported_before_the_tool_runs(self) -> None:
        registry = ToolRegistry()
        tool = ScriptedTool("bad", {"count": 1})
        registry.register(tool)
        result, _ = registry.execute("bad", {"unexpected": True}, _ctx())
        assert result.error is not None
        assert result.error["code"] == "invalid_arguments"
        assert tool.calls == 0

    def test_output_schema_is_declared_in_the_spec(self) -> None:
        assert ScriptedTool("bad", {}).spec.to_dict()["output_schema"] == _OUTPUT_SCHEMA


class TestShippedToolsMatchTheirSchemas:
    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            ("echo", {"message": "hello"}),
            ("time.now", {}),
            ("math.evaluate", {"expression": "6 * 7"}),
            ("text.summarize", {"text": "one two three", "max_words": 2}),
            ("mock.publish_report", {"title": "T", "body": "Body"}),
        ],
    )
    def test_builtin_outputs_validate(self, tool: str, arguments: dict[str, Any]) -> None:
        registry = make_default_registry()
        assert registry.spec(tool).output_schema  # every built-in declares one
        capability = (
            registry._grant_execution(tool) if registry.spec(tool).requires_approval else None
        )
        result, _ = registry.execute(tool, arguments, _ctx(), execution_capability=capability)
        assert result.ok is True, result.error

    def test_builtin_schemas_reject_extra_properties(self) -> None:
        registry = make_default_registry()
        for spec in registry.list_specs():
            assert spec.output_schema.get("additionalProperties") is False, spec.name

    def test_memory_tool_outputs_validate(self, container: Container) -> None:
        agent = container.agents.register(
            RegisterAgentRequest(
                name="memory-agent", allowed_tools=frozenset({"memory.remember", "memory.recall"})
            )
        )
        session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
        context = ToolContext(task_id="tsk_x", agent_id=agent.id, session_id=session.id)

        remembered, _ = container.registry.execute(
            "memory.remember",
            {"content": "deploys happen on fridays", "key": "deploy", "tags": ["ops"]},
            context,
        )
        assert remembered.ok is True, remembered.error
        assert remembered.output is not None
        assert remembered.output["superseded_id"] is None
        assert remembered.output["key"] == "deploy"

        # A keyed supersede and an expiring record exercise the nullable fields.
        again, _ = container.registry.execute(
            "memory.remember",
            {"content": "deploys happen on thursdays", "key": "deploy", "ttl_seconds": 60},
            context,
        )
        assert again.ok is True, again.error
        assert again.output is not None
        assert again.output["superseded_id"] is not None
        assert again.output["expires_at"] is not None

        recalled, _ = container.registry.execute(
            "memory.recall", {"query": "deploys", "limit": 5}, context
        )
        assert recalled.ok is True, recalled.error
        assert recalled.output is not None
        assert recalled.output["count"] == 1

    def test_memory_tool_specs_declare_risk(self) -> None:
        assert MemoryRememberTool.spec.output_schema["additionalProperties"] is False
        assert MemoryRecallTool.spec.output_schema["additionalProperties"] is False


class TestRuntimeSurfacesInvalidOutput:
    def test_task_fails_with_invalid_output(self, container: Container) -> None:
        container.registry.register(ScriptedTool("out.bad", {"count": "two"}))
        agent = container.agents.register(
            RegisterAgentRequest(name="out-agent", allowed_tools=frozenset({"out.bad"}))
        )
        session = container.sessions.activate(container.sessions.create(agent_id=agent.id).id)
        task = container.tasks.create(
            agent_id=agent.id,
            session_id=session.id,
            title="bad output",
            input={"tool": "out.bad", "arguments": {}},
        )
        container.tasks.enqueue(task.id)

        report = container.runtime.execute(task.id)
        assert report.task.status is TaskStatus.FAILED
        assert report.task.error is not None
        assert report.task.error["code"] == "invalid_output"
        # A contract violation is deterministic: it is never retried automatically.
        assert container.tasks.get(task.id).status is TaskStatus.FAILED
        history = container.tasks.history(task.id)
        assert history.tool_executions[0]["ok"] is False
        assert history.tool_executions[0]["error"]["code"] == "invalid_output"
